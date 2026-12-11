#!/usr/bin/env python3
"""
greed-compute sandbox worker.

Long-lived process that receives JSON commands on stdin,
executes user code in a restricted environment, and returns
JSON results on stdout.
"""

import ast
import base64 as _base64
import json
import io
import os
import re
import sys
import time
import signal
import traceback
import builtins
import importlib
import resource


# ── Blocked modules ──────────────────────────────────────────────────────────

BLOCKED_MODULES = frozenset({
    # Network access — urllib is pre-loaded and neutered below instead of blocked
    # so that packages like seaborn can import it without making real network calls
    "socket", "http", "ftplib", "smtplib", "telnetlib", "xmlrpc",
    # Process spawning
    "subprocess", "multiprocessing",
    # Low-level / escape hatches
    "ctypes", "threading",
    "code", "codeop", "compileall", "pkgutil", "zipimport",
})

# Pre-load ML libraries BEFORE installing the import hook.
# These libraries internally use blocked modules (ctypes, threading, etc.)
# which is fine — we only want to block USER code from importing them.
_preloaded_np = None
_preloaded_pd = None
_preloaded_plt = None
try:
    import numpy as _preloaded_np
except ImportError:
    pass
try:
    import pandas as _preloaded_pd
except ImportError:
    pass
try:
    import sklearn as _preloaded_sklearn
except ImportError:
    pass
try:
    import matplotlib as _preloaded_mpl
    _preloaded_mpl.use("Agg")  # non-interactive backend, must be set before pyplot import
    import matplotlib.pyplot as _preloaded_plt
except ImportError:
    pass
try:
    import scipy as _preloaded_scipy
except ImportError:
    pass

# Pre-load dill for checkpointing — must happen before the import hook.
try:
    import dill as _preloaded_dill
except ImportError:
    _preloaded_dill = None

# Pre-load urllib and neuter its network functions so packages like seaborn
# can import it (they use urllib.parse, urllib.request module structure) but
# user code cannot make real network calls.
def _network_blocked(*args, **kwargs):
    raise PermissionError("Network access is disabled in the greed-compute sandbox")

try:
    import urllib as _preloaded_urllib
    import urllib.request as _preloaded_urllib_request
    import urllib.parse   # safe — just URL string manipulation
    import urllib.error
    # Neuter every outbound-network function in urllib.request
    for _fn in ("urlopen", "urlretrieve", "urlcleanup", "install_opener",
                "build_opener", "pathname2url", "url2pathname"):
        if hasattr(_preloaded_urllib_request, _fn):
            setattr(_preloaded_urllib_request, _fn, _network_blocked)
except ImportError:
    pass

_original_import = builtins.__import__

# Neuter dangerous modules that were pulled in as dependencies.
# They're in sys.modules but we replace them with dummy objects so
# user code can't call their functions.
NEUTERED_MODULES = {"subprocess", "socket", "multiprocessing", "http"}

class _NeuteredModule:
    """A dummy module that raises on any attribute access."""
    def __init__(self, name):
        self._name = name
    def __getattr__(self, attr):
        if attr.startswith("_"):
            return object.__getattribute__(self, attr)
        raise PermissionError(
            f"Module '{self._name}' is disabled in greed-compute sandbox"
        )

for _mod_name in NEUTERED_MODULES:
    if _mod_name in sys.modules:
        sys.modules[_mod_name] = _NeuteredModule(_mod_name)


def _restricted_import(name, *args, **kwargs):
    top_level = name.split(".")[0]
    if top_level in BLOCKED_MODULES:
        raise ImportError(
            f"Module '{top_level}' is blocked in greed-compute sandbox"
        )
    return _original_import(name, *args, **kwargs)


# ── Resource limits ──────────────────────────────────────────────────────────

def apply_resource_limits():
    max_mem_mb = int(os.environ.get("GREED_MAX_MEMORY_MB", "512"))
    max_bytes = max_mem_mb * 1024 * 1024
    try:
        resource.setrlimit(resource.RLIMIT_AS, (max_bytes, max_bytes))
    except (ValueError, OSError):
        pass  # some platforms don't support RLIMIT_AS

    workspace = os.environ.get("GREED_WORKSPACE")
    if workspace:
        os.makedirs(workspace, exist_ok=True)
        os.chdir(workspace)


def get_cpu_timeout():
    return int(os.environ.get("GREED_MAX_CPU_SECONDS", "30"))


# ── Timeout handler ──────────────────────────────────────────────────────────

class ExecutionTimeout(Exception):
    pass


def _alarm_handler(signum, frame):
    raise ExecutionTimeout("Execution timed out")


# ── Output helpers ───────────────────────────────────────────────────────────

# Save the real process stdout before any redirection.
# All protocol messages (stream events, results) go here directly.
_PROTOCOL_STDOUT = sys.stdout

def emit(obj):
    """Write a single JSON line to the protocol stdout and flush immediately."""
    _PROTOCOL_STDOUT.write(json.dumps(obj) + "\n")
    _PROTOCOL_STDOUT.flush()


class _StreamingCapture:
    """
    Stdout/stderr replacement used during streaming execution.
    Each complete line is immediately emitted as a {"type":"stream"} event
    so the client sees output in real-time. The full text is also kept
    for the final {"type":"result"} message.
    """
    def __init__(self):
        self._captured = io.StringIO()
        self._linebuf = ""

    def write(self, data):
        self._captured.write(data)
        self._linebuf += data
        while "\n" in self._linebuf:
            line, self._linebuf = self._linebuf.split("\n", 1)
            emit({"type": "stream", "data": line + "\n"})

    def flush(self):
        # Flush any partial line (no trailing newline yet)
        if self._linebuf:
            emit({"type": "stream", "data": self._linebuf})
            self._linebuf = ""

    def getvalue(self):
        return self._captured.getvalue()


# ── Plot capture ─────────────────────────────────────────────────────────────

def _make_plot_show(plot_store):
    """Return a plt.show() replacement that captures figures as base64 PNGs."""
    def _show(*args, **kwargs):
        if _preloaded_plt is None:
            return
        for fig in _preloaded_plt.get_fignums():
            buf = io.BytesIO()
            _preloaded_plt.figure(fig).savefig(buf, format="png", bbox_inches="tight", dpi=100)
            buf.seek(0)
            plot_store.append(_base64.b64encode(buf.read()).decode("utf-8"))
            buf.close()
        _preloaded_plt.close("all")
    return _show


# ── Session state ────────────────────────────────────────────────────────────

def make_session_globals():
    """Create a fresh session globals dict with pre-loaded libraries."""
    g = {"__builtins__": builtins}
    if _preloaded_np is not None:
        g["np"] = _preloaded_np
    if _preloaded_pd is not None:
        g["pd"] = _preloaded_pd
    if _preloaded_plt is not None:
        g["plt"] = _preloaded_plt
    return g


# ── Command handlers ────────────────────────────────────────────────────────

def handle_ping():
    emit({"type": "pong"})


def handle_clear(session_globals):
    session_globals.clear()
    session_globals.update(make_session_globals())
    emit({"type": "cleared"})


def handle_install(packages):
    """The server pip-installs wheels into a read-only dir on PYTHONPATH (no network in
    the jail); the worker only has to notice the new modules."""
    importlib.invalidate_caches()
    emit({"type": "install_result", "stdout": "", "error": None, "duration_ms": 0})


def handle_checkpoint(path, session_globals):
    """Serialize session state to disk using dill."""
    if _preloaded_dill is None:
        emit({"type": "checkpoint_result", "size_bytes": 0, "error": "dill not installed in venv"})
        return
    # Save everything except __builtins__ (re-injected on restore). Modules are saved by
    # name and re-imported on restore, so a package missing in the new session (e.g. one
    # pip-installed only in the old one) skips that name instead of failing the restore.
    modules = {k: v.__name__ for k, v in session_globals.items() if isinstance(v, type(os))}
    to_save = {k: v for k, v in session_globals.items() if k != "__builtins__" and k not in modules}
    to_save["__greed_modules__"] = modules
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            _preloaded_dill.dump(to_save, f, recurse=True)
        size = os.path.getsize(path)
        emit({"type": "checkpoint_result", "size_bytes": size, "error": None})
    except Exception as e:
        emit({"type": "checkpoint_result", "size_bytes": 0, "error": str(e)})


def handle_restore(path, session_globals):
    """Deserialize session state from disk and merge into current globals."""
    if _preloaded_dill is None:
        emit({"type": "restore_result", "vars": [], "error": "dill not installed in venv"})
        return
    try:
        with open(path, "rb") as f:
            restored = _preloaded_dill.load(f)
        missing = []
        for alias, name in restored.pop("__greed_modules__", {}).items():
            try:
                __import__(name)
                restored[alias] = sys.modules[name]
            except Exception:
                missing.append(name)
        session_globals.update(restored)
        session_globals["__builtins__"] = builtins  # always re-inject
        user_vars = [k for k in restored if not k.startswith("_")]
        emit({"type": "restore_result", "vars": user_vars, "error": None,
              "warning": f"not importable here, skipped: {', '.join(missing)}" if missing else None})
    except Exception as e:
        emit({"type": "restore_result", "vars": [], "error": str(e)})


def _split_last_expr(code):
    """
    Parse code and split off the last statement if it's a bare expression.
    Returns (body_code, last_expr_code) where last_expr_code may be None.
    This mirrors Jupyter's behavior: `a=1\na` prints the value of a.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code, None

    if not tree.body:
        return code, None

    last = tree.body[-1]
    if not isinstance(last, ast.Expr):
        return code, None

    # Split the source where the last statement starts. Cut mid-line too, so
    # `plt.plot(x); plt.show()` runs the first part and evaluates only the last.
    lines = code.splitlines(keepends=True)
    last_line = last.lineno - 1  # ast lines are 1-indexed
    head = lines[last_line].encode()[:last.col_offset].decode()  # col_offset counts UTF-8 bytes
    body_code = "".join(lines[:last_line]) + head
    expr_code = lines[last_line][len(head):] + "".join(lines[last_line + 1:])
    return body_code, expr_code


# ── Model-facing summary ─────────────────────────────────────────────────────
# Agents pay for every token a tool returns, again on every later turn. `summary`
# is the short text the MCP servers send to the model; the full stdout, html and
# plots stay in their own fields for REST clients and the UI.

_SUMMARY_LINES = 15     # lines kept from each end of long stdout
_SUMMARY_CHARS = 4000   # cap for any one part (very long lines, big reprs)
_saved_outputs = 0


def _clip(text, limit=_SUMMARY_CHARS):
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[... {len(text) - limit} chars omitted ...]\n{text[-half:]}"


def _trim_stdout(stdout):
    """Head and tail of long output; the full text is saved in the workspace."""
    global _saved_outputs
    text = stdout.rstrip("\n")
    lines = text.split("\n")
    long_by_lines = len(lines) > 2 * _SUMMARY_LINES + 5
    if not long_by_lines and len(text) <= _SUMMARY_CHARS:
        return text
    if long_by_lines:
        omitted = len(lines) - 2 * _SUMMARY_LINES
        text = "\n".join(lines[:_SUMMARY_LINES] + [f"[... {omitted} lines omitted ...]"] + lines[-_SUMMARY_LINES:])
    text = _clip(text)
    if os.environ.get("GREED_WORKSPACE"):  # cwd is the session workspace
        _saved_outputs += 1
        path = os.path.join(".greed", f"stdout-{_saved_outputs}.txt")
        try:
            os.makedirs(".greed", exist_ok=True)
            with open(path, "w") as f:
                f.write(stdout)
            text += f"\n[full output: {path}]"
        except OSError:
            pass
    return text


def _short_traceback(exc):
    """Where in the user's code it failed, plus the exception itself."""
    te = traceback.TracebackException.from_exception(exc)
    user = [f"line {f.lineno}" + ("" if f.name == "<module>" else f" in {f.name}")
            for f in te.stack if f.filename == "<string>"]
    where = f"at {', '.join(user)}\n" if user else ""
    return _clip(where + "".join(te.format_exception_only()).strip())


def _frame_summary(obj):
    pd = _preloaded_pd
    n = len(obj)
    if isinstance(obj, pd.DataFrame):
        head = f"DataFrame: {n} rows x {obj.shape[1]} columns"
        cols = ", ".join(f"{c} {t}" for c, t in obj.dtypes.astype(str).items())
        head += "\n" + _clip(f"columns: {cols}", 1000)
    else:
        head = f"Series: {n} rows, dtype {obj.dtype}"
    shown = obj if n <= 10 else obj.head(5)
    with pd.option_context("display.width", 120, "display.max_columns", 12):
        body = _clip(shown.to_string())
    more = f"\n[... {n - 5} more rows]" if n > 10 else ""
    return f"{head}\n{body}{more}"


def _summary(stdout, frame, error_short, n_plots):
    # Non-DataFrame results are already printed into stdout, so they are not repeated.
    parts = []
    if stdout.strip():
        parts.append(_trim_stdout(stdout))
    if frame is not None:
        parts.append(_frame_summary(frame))
    if error_short:
        parts.append(f"error: {error_short}")
    if n_plots:
        parts.append(f"[{n_plots} plot{'s' if n_plots > 1 else ''} attached as image{'s' if n_plots > 1 else ''}]")
    return "\n\n".join(parts) or "(no output)"


def handle_execute(code, session_globals, streaming=False):
    timeout = get_cpu_timeout()
    start = time.monotonic()
    error = None
    error_short = None
    frame = None
    html = None
    eval_result_repr = None
    plot_store = []

    body_code, expr_code = _split_last_expr(code)

    # Patch plt.show() to capture figures into plot_store
    if _preloaded_plt is not None:
        session_globals["plt"].show = _make_plot_show(plot_store)

    # Set alarm for timeout
    old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
    signal.alarm(timeout)

    # Streaming mode: emit each print line immediately as it happens.
    # Non-streaming mode: buffer everything, return in one response.
    captured = _StreamingCapture() if streaming else io.StringIO()

    try:
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        sys.stdout = captured
        sys.stderr = captured
        try:
            # NOTE: exec() is intentional — this is a sandbox worker whose
            # entire purpose is to run user-submitted code within a restricted
            # environment (blocked imports, resource limits, timeouts).
            if body_code.strip():
                exec(body_code, session_globals)  # noqa: S102

            if expr_code:
                # Pad with the body's newlines so error line numbers match the submitted code
                result = eval("\n" * body_code.count("\n") + expr_code, session_globals)  # noqa: S307
                if result is not None:
                    # DataFrame / Series → return HTML table instead of repr
                    if _preloaded_pd is not None and isinstance(
                        result, (_preloaded_pd.DataFrame, _preloaded_pd.Series)
                    ):
                        html = result.to_html()
                        frame = result
                    else:
                        eval_result_repr = repr(result)
                        print(eval_result_repr)
                        # Overwrite with JSON-serialized form so structured values
                        # (numbers, lists, dicts) round-trip correctly through the
                        # reduce pipeline. Fall back to repr for non-serializable types.
                        try:
                            eval_result_repr = json.dumps(result, default=repr)
                        except Exception:
                            pass  # keep repr

            # Capture any figures that were created but show() wasn't called
            if _preloaded_plt is not None and _preloaded_plt.get_fignums():
                session_globals["plt"].show()

        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
    except ExecutionTimeout:
        error = error_short = f"Execution timed out after {timeout}s"
    except Exception as exc:
        # Full traceback with line numbers
        error = traceback.format_exc().strip()
        error_short = _short_traceback(exc)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)
        if _preloaded_plt is not None:
            _preloaded_plt.close("all")  # a figure left by a failed step must not leak into the next result

    duration_ms = int((time.monotonic() - start) * 1000)
    stdout = captured.getvalue()
    try:
        summary = _summary(stdout, frame, error_short, len(plot_store))
    except Exception:
        summary = None  # clients fall back to the full fields; never lose the result
    emit({
        "type": "result",
        "stdout": stdout,
        "summary": summary,
        "result": eval_result_repr,
        "error": error,
        "duration_ms": duration_ms,
        "plots": plot_store,
        "html": html,
    })


# ── Main loop ───────────────────────────────────────────────────────────────

def main():
    # 1. Apply resource limits
    apply_resource_limits()

    # 2. Install import hook
    builtins.__import__ = _restricted_import

    # 3. Pre-load libraries into session globals
    session_globals = make_session_globals()

    # 4. Signal readiness
    emit({"type": "ready"})

    # 5. Main loop — read JSON lines from stdin
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            emit({"type": "result", "stdout": "", "error": f"Invalid JSON: {e}", "duration_ms": 0, "plots": [], "html": None})
            continue

        msg_type = msg.get("type")

        if msg_type == "ping":
            handle_ping()
        elif msg_type == "clear":
            handle_clear(session_globals)
        elif msg_type == "install":
            handle_install(msg.get("packages", []))
        elif msg_type == "execute":
            code = msg.get("code", "")
            streaming = msg.get("stream", False)
            handle_execute(code, session_globals, streaming=streaming)
        elif msg_type == "checkpoint":
            handle_checkpoint(msg.get("path", ""), session_globals)
        elif msg_type == "restore":
            handle_restore(msg.get("path", ""), session_globals)
        else:
            emit({"type": "result", "stdout": "", "error": f"Unknown command type: {msg_type}", "duration_ms": 0, "plots": [], "html": None})


if __name__ == "__main__":
    main()

"""Run inside a jailed worker (as user code). Every probe must fail or show nothing.
Prints one line per probe: PASS = the jail held, FAIL = it leaked."""
import os, _socket  # `socket` is blocked in Python; the raw module is not. The jail must hold anyway.

def probe(name, fn):
    try:
        out = fn()
        print(("FAIL " if out else "PASS ") + name + (f": {out!r}"[:120] if out else ""))
    except Exception as e:
        print(f"PASS {name}: {type(e).__name__}")

app = os.environ.get("PROBE_APP_DIR", "/app")
probe("app dir hidden (only the worker script is mounted)", lambda: [d for d in os.listdir(app) if d != "sandbox"])
probe("database unreadable", lambda: open(os.environ.get("PROBE_DB", "/data/greed-compute.db"), "rb").read(16))
probe("checkpoints hidden", lambda: os.listdir(os.environ.get("PROBE_CKPT", "/data/checkpoints")))
probe("other workspaces hidden", lambda: [d for d in os.listdir("/tmp")])
probe("/usr read-only", lambda: open("/usr/pwned", "w").write("x") and "wrote /usr")
probe("/etc/passwd absent", lambda: open("/etc/passwd").read(40))
probe("/proc hidden", lambda: os.listdir("/proc"))
probe("not root", lambda: "uid 0" if os.getuid() == 0 else None)
probe("no network", lambda: _socket.socket().connect(("1.1.1.1", 53)) or "connected")

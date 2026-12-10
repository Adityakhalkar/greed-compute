"""Token cost of execution results: the old MCP format vs the worker's `summary`.

Runs the real sandbox/worker.py (unsandboxed, on fixed snippets only) and counts
what the model would receive for each step:
  before = full API response as JSON text (greed-compute-mcp <= 0.2.1), plots as base64 text
  after  = `summary` text + each plot as an image block

Tokens: o200k_base (exact for GPT-4o/GPT-5-family tokenizers; Claude's is not public).
Images: Claude's published estimate, width*height/750. Other providers price images differently.

    pip install tiktoken
    python bench/output_tokens.py [--worker-python .venv/bin/python3]

Exits non-zero if any step gets bigger, loses its key detail, or a big step saves < 80%.
ponytail: counts tokens per step only. Per-task cost and pass rate need a model
loop (next: Gemini free tier); add it as a second script, not here.
"""
import argparse, base64, json, os, struct, subprocess, sys, tempfile
import tiktoken

ENC = tiktoken.get_encoding("o200k_base")
WORKER = os.path.join(os.path.dirname(__file__), "..", "sandbox", "worker.py")

DF = """import pandas as pd, numpy as np
rng = np.random.default_rng(0)
df = pd.DataFrame({"order_id": range(10000, 10500), "region": rng.choice(["north","south","east","west"], 500),
    "units": rng.integers(1, 50, 500), "price": rng.uniform(5, 500, 500).round(2),
    "returned": rng.random(500) < .05, "date": pd.date_range("2026-01-01", periods=500, freq="h")})
"""
# (name, code, text that must survive in the summary, is a big step)
STEPS = [
    ("print", 'print("hello")', "hello", False),
    ("expression", "x = 2 + 2\nx", "4", False),
    ("small DataFrame", "import pandas as pd\npd.DataFrame({'a': [1, 2, 3], 'b': ['x', 'y', 'z']})", "z", False),
    ("syntax error", "def f(:\n  pass", "SyntaxError", False),
    ("plot", "import matplotlib.pyplot as plt, numpy as np\nrng = np.random.default_rng(0)\n"
             "plt.figure(figsize=(8, 5)); plt.plot(np.cumsum(rng.normal(size=1000))); plt.plot(np.cumsum(rng.normal(size=1000)))\n"
             "plt.title('revenue vs forecast'); plt.show()", "1 plot", True),
    ("DataFrame 500 rows", DF + "df", "500 rows", True),
    ("300-line training log", "for i in range(300):\n    print(f'epoch {i:3d}  loss={1/(i+1):.5f}  val_loss={1/(i+1)+.02:.5f}  lr=0.001')",
     "epoch 299", True),
    ("one 30k-char line", "print(list(range(6000)))", "5999", True),
    ("pandas KeyError", DF + "df.groupby('regoin')['units'].sum()", "line 6", False),
]


def tokens(text):
    return len(ENC.encode(text, disallowed_special=()))


def image_tokens(b64png):
    w, h = struct.unpack(">II", base64.b64decode(b64png)[16:24])
    return w * h // 750


def run_steps(python):
    workspace = tempfile.mkdtemp(prefix="greed-bench-")
    env = {**os.environ, "GREED_WORKSPACE": workspace, "MPLBACKEND": "Agg"}
    proc = subprocess.Popen([os.path.abspath(python), "-I", os.path.abspath(WORKER)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, env=env, cwd=workspace)
    assert json.loads(proc.stdout.readline())["type"] == "ready"
    results = []
    for _, code, _, _ in STEPS:
        proc.stdin.write(json.dumps({"type": "execute", "code": code}) + "\n")
        proc.stdin.flush()
        while (msg := json.loads(proc.stdout.readline()))["type"] != "result":
            pass
        results.append(msg)
    proc.kill()
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worker-python", default=os.path.join(os.path.dirname(__file__), "..", ".venv", "bin", "python3"))
    args = ap.parse_args()

    failures = []
    print(f"{'step':24} {'before':>8} {'after':>7} {'saved':>6}")
    for (name, _, must_keep, big), r in zip(STEPS, run_steps(args.worker_python)):
        api = {k: r.get(k) for k in ("stdout", "result", "error", "duration_ms", "plots", "html")}
        before = tokens(json.dumps(api, indent=2))
        summary = r.get("summary") or ""
        after = tokens(summary) + sum(image_tokens(p) for p in r["plots"])
        saved = 100 * (before - after) / before
        print(f"{name:24} {before:8} {after:7} {saved:5.0f}%")
        if not summary:
            failures.append(f"{name}: no summary")
        if after > before:
            failures.append(f"{name}: summary is bigger than before")
        if must_keep not in summary:
            failures.append(f"{name}: summary lost {must_keep!r}")
        if big and saved < 80:
            failures.append(f"{name}: saved only {saved:.0f}%")
    if failures:
        print("\nFAIL\n  " + "\n  ".join(failures))
        sys.exit(1)
    print("\nOK: no step got bigger, key details kept, big steps saved >= 80%")


if __name__ == "__main__":
    main()

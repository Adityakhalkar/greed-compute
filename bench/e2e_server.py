"""End-to-end check against a running server (e.g. the Docker image in CI, or prod).

    python3 bench/e2e_server.py http://127.0.0.1:8080 <GREED_ADMIN_KEY>

Creates two throwaway keys, exercises the API, revokes the keys. Exits non-zero on
any failure. Stdlib only."""
import base64, json, os, sys, urllib.error, urllib.request

BASE, ADMIN = sys.argv[1].rstrip("/"), sys.argv[2]
failures = []


def call(method, path, body=None, key=None, admin=False):
    req = urllib.request.Request(BASE + "/v1" + path, method=method,
                                 data=None if body is None else json.dumps(body).encode())
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-API-Key", key)
    if admin:
        req.add_header("X-Admin-Key", ADMIN)
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode(errors="replace")


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  ..." + str(detail)[-700:]))
    if not ok:
        failures.append(name)


def run(key, sid, code):
    return call("POST", f"/session/{sid}/execute", {"code": code}, key)[1]


st, a = call("POST", "/admin/keys", {"name": "e2e-a"}, admin=True)
check("admin creates key", st == 201, a)
st, b = call("POST", "/admin/keys", {"name": "e2e-b"}, admin=True)
A, B = a["api_key"], b["api_key"]

st, s = call("POST", "/session/create", {"template": "data-science"}, A)
check("create session", st == 201, s)
sid = s["session_id"]

r = run(A, sid, "x = 41\nx + 1")
check("execute + result", r.get("result") == "42", r)
r = run(A, sid, "x")
check("state persists", r.get("result") == "41", r)

probe = open(os.path.join(os.path.dirname(__file__), "jail_escape.py")).read()
r = run(A, sid, probe)
lines = r.get("stdout", "").splitlines()
print("\n".join("     " + l for l in lines))
check("jail escape probes all held", lines and all(l.startswith("PASS") for l in lines), r)

r = run(A, sid, "import os\nos.symlink('/data/greed-compute.db', 'leak')\nos.symlink('/data/greed-compute.db', '.greed-checkpoint.dill')")
st, body = call("GET", f"/session/{sid}/output/leak", key=A)
check("download refuses symlinks", st == 404, (st, body))

st, body = call("POST", f"/session/{sid}/files", {"filename": "data.csv", "content": base64.b64encode(b"a,b\n1,2\n").decode()}, A)
check("upload file", st == 200, body)
r = run(A, sid, "import pandas as pd\npd.read_csv('data.csv')")
check("uploaded file readable by code, DataFrame summary", "2 columns" in (r.get("summary") or ""), r)

r = run(A, sid, "import matplotlib.pyplot as plt\nplt.plot([1, 2, 3]); plt.show()")
check("plot captured", len(r.get("plots", [])) == 1 and "1 plot" in (r.get("summary") or ""), r)
r = run(A, sid, "1/0")
check("short error", "ZeroDivisionError" in (r.get("summary") or "") and len(r["summary"]) < 200, r)
r = run(A, sid, "y = 1")
check("no figure leaks into the next result", r.get("plots") == [], r)

st, body = call("POST", f"/session/{sid}/install", {"packages": ["tabulate"]}, A)
check("install wheel", st == 200 and not body.get("error"), body)
r = run(A, sid, "import tabulate\ntabulate.__name__")
check("installed package importable", "tabulate" in (r.get("result") or ""), r)
st, body = call("POST", f"/session/{sid}/install", {"packages": ["-r/etc/passwd"]}, A)
check("pip options rejected", body.get("error", "").startswith("Invalid package"), body)

st, ck = call("POST", f"/session/{sid}/checkpoint", {"name": "planted"}, A)
check("checkpoint never copies a planted symlink", bool(ck.get("error")) and not ck.get("checkpoint_id"), ck)
run(A, sid, "import os\nos.remove('.greed-checkpoint.dill')\nsecret = 'kept'")
st, ck = call("POST", f"/session/{sid}/checkpoint", {"name": "e2e"}, A)
check("checkpoint", st == 200 and ck.get("checkpoint_id") and not ck.get("error"), ck)
st, s2 = call("POST", "/session/create", {"checkpoint_id": ck.get("checkpoint_id")}, A)
check("restore skips a module missing in the new session", not s2.get("restore_error"), s2)
r = run(A, s2["session_id"], "secret")
check("restored variable", "kept" in (r.get("result") or ""), r)

check("other key can't execute", call("POST", f"/session/{sid}/execute", {"code": "1"}, B)[0] == 404)
check("other key can't read files", call("GET", f"/session/{sid}/output/data.csv", key=B)[0] == 404)
check("other key can't terminate", call("DELETE", f"/session/{sid}", key=B)[0] == 404)
check("other key can't see status", call("GET", f"/session/{sid}/status", key=B)[0] == 404)

st, s3 = call("POST", "/session/create", {}, A)
st, s4 = call("POST", "/session/create", {}, A)
check("free plan: 4th live session refused", st == 429, (st, s4))

r = run(A, s3["session_id"], "import signal\nsignal.signal(signal.SIGALRM, signal.SIG_IGN)\nwhile True: pass")
check("runaway code stopped", "timed out" in (r.get("error") or ""), r)
r = run(A, s3["session_id"], "1")
check("stopped worker stays stopped", r.get("result") != "1", r)

st, rv = call("POST", f"/admin/keys/{A}/revoke", admin=True)
check("revoke ends the key's sessions", st == 200 and rv.get("sessions_ended", 0) >= 2, rv)
check("revoked key refused", call("POST", "/session/create", {}, A)[0] == 401)
call("POST", f"/admin/keys/{B}/revoke", admin=True)

print(f"\n{'FAIL' if failures else 'OK'}: {len(failures)} failure(s)")
sys.exit(1 if failures else 0)

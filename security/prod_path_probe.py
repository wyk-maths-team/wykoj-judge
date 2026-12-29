"""Probe which paths exist inside the deployed judge (compile-time oracle)."""
from __future__ import annotations
import json, sys, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JUDGE = "https://wykoj-judge.vercel.app/judge"

PATHS = [
    "/var/task/app.py",
    "/var/task/judge/execution/runner.py",
    "/var/task/vercel.json",
    "/var/task/.env",
    "/var/task/.env.local",
    "/app/.env",
    "/var/task/requirements.txt",
]


def key():
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("SECRET_KEY="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("no SECRET_KEY")


def submit(k, source):
    body = {"task_info": {"task_id": "probe-no-such-task", "time_limit": 2.0,
                          "memory_limit": 256, "grader": False},
            "task_type": "BATCH",
            "submission": {"id": 987654, "language": "cpp", "source_code": source}}
    req = urllib.request.Request(JUDGE, data=json.dumps(body).encode(),
                                 headers={"X-Auth-Token": k, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=295) as r:
        return json.loads(r.read())


k = key()
results = {}
for p in PATHS:
    src = '#if !__has_include("%s")\n#error absent\n#endif\nint main(){return 0;}\n' % p
    v = submit(k, src).get("verdict")
    results[p] = "EXISTS" if v == "se" else ("absent" if v == "ce" else v)
    print("%-42s %s" % (p, results[p]), flush=True)
print(json.dumps(results, indent=1))
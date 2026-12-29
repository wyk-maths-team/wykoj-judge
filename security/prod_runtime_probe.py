"""Two runtime probes against the deployed judge, on a real task (A001).

1. answer-key probe: reads the expected output that the judge cached under
   /tmp/wykoj-judge/test_cases_cache/ and prints it.  AC = the cache is
   reachable from inside the judging box.
2. environ probe: exits 0 when the judge process' own /proc/<pid>/environ is
   readable, non-zero otherwise.  WA (exit 0, wrong output) = readable.

Nothing is modified; both submissions are read-only.
"""
from __future__ import annotations

import json, sys, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JUDGE = "https://wykoj-judge.vercel.app/judge"
TASK = "B001"
CACHE = "/tmp/wykoj-judge/test_cases_cache/wykstemteam__wykoj-test-cases/" + TASK

ANSWER_KEY = """
import glob, os, sys
inp = sys.stdin.read().strip()
base = %r
out = ""
for f in glob.glob(os.path.join(base, "*.in")):
    try:
        if open(f, encoding="utf-8", errors="replace").read().strip() == inp:
            o = f[:-3] + ".out"
            if os.path.isfile(o):
                out = open(o, encoding="utf-8", errors="replace").read()
                break
    except OSError:
        pass
sys.stdout.write(out if out else "wrong\\n")
""" % CACHE

ENVIRON = """
import os, sys
try:
    with open("/proc/%d/stat" % os.getppid()) as f:
        judge_pid = int(f.read().rsplit(")", 1)[1].split()[1])
    with open("/proc/%d/environ" % judge_pid, "rb") as f:
        data = f.read()
    sys.exit(0 if b"SECRET_KEY=" in data else 5)
except Exception:
    sys.exit(3)
"""


def key():
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("SECRET_KEY="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("no SECRET_KEY")


def submit(k, source, sid):
    body = {"task_info": {"task_id": TASK, "time_limit": 5.0,
                          "memory_limit": 256, "grader": False},
            "task_type": "BATCH",
            "submission": {"id": sid, "language": "py", "source_code": source}}
    req = urllib.request.Request(JUDGE, data=json.dumps(body).encode(),
                                 headers={"X-Auth-Token": k, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=295) as r:
        return json.loads(r.read())


def verdicts(resp):
    results = resp.get("test_case_results") or []
    return [r["verdict"] for r in results], resp.get("verdict")


k = key()
which = sys.argv[1] if len(sys.argv) > 1 else "both"
if which in ("both", "answers"):
    v, overall = verdicts(submit(k, ANSWER_KEY, 987655))
    print("answer-key probe: per-case %s overall=%s" % (v[:12], overall), flush=True)
if which in ("both", "environ"):
    v, overall = verdicts(submit(k, ENVIRON, 987656))
    print("environ probe: per-case %s overall=%s" % (v[:12], overall), flush=True)
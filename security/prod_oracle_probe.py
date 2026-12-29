"""Existence oracle against the deployed judge (no data is read or leaked).

A C++ submission that uses ``__has_include`` only compiles when the probed
path exists, and the verdict distinguishes the two cases:

* compile fails  -> verdict ``ce``  -> the file is absent
* compile passes -> the bogus task id is not found -> verdict ``se``

Uses the SECRET_KEY from the local .env, i.e. the owner's own credentials.
Run:  python security/prod_oracle_probe.py
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JUDGE = "https://wykoj-judge.vercel.app/judge"

CONTROL = "int main(){return 0;}"
ORACLE = (
    '#if !__has_include("/var/task/.env")\n'
    '#error no-env-file-in-deployment\n'
    '#endif\n'
    'int main(){return 0;}\n'
)


def secret_key() -> str:
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("SECRET_KEY="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("no SECRET_KEY in .env")


def submit(key: str, source: str) -> dict:
    body = {
        "task_info": {"task_id": "probe-no-such-task", "time_limit": 2.0,
                      "memory_limit": 256, "grader": False},
        "task_type": "BATCH",
        "submission": {"id": 987654, "language": "cpp", "source_code": source},
    }
    request = urllib.request.Request(
        JUDGE,
        data=json.dumps(body).encode(),
        headers={"X-Auth-Token": key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=295) as response:
        return json.loads(response.read())


def main() -> int:
    key = secret_key()
    control = submit(key, CONTROL)
    print("control (always compiles):", control.get("verdict"))
    oracle = submit(key, ORACLE)
    print("oracle (compiles only if /var/task/.env exists):", oracle.get("verdict"))
    if control.get("verdict") != "se":
        print("INCONCLUSIVE: the compiler is not behaving as expected")
        return 2
    print("RESULT:", "/var/task/.env EXISTS in the deployment" if oracle.get("verdict") == "se"
          else "/var/task/.env is not present (compile failed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
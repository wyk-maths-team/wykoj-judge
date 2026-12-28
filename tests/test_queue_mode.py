"""Smoke test for the native queue mode (python -m judge + worker processes).

Starts the real server, submits a Python solution, and checks that a worker
judges it and reports the verdict back to a mock frontend.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORT = 18097


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wykoj-queue-"))
    task = tmp / "test_cases" / "Q1"
    task.mkdir(parents=True)
    (task / "1.1.in").write_text("2 3\n", encoding="utf-8")
    (task / "1.1.out").write_text("5\n", encoding="utf-8")

    reports = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            reports.append((self.path, self.headers.get("X-Auth-Token"), json.loads(body)))
            payload = b'{"success": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    frontend_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env.update(
        {
            "SECRET_KEY": "queue-secret",
            "FRONTEND_URL": f"http://127.0.0.1:{frontend_port}",
            "PORT": str(PORT),
            "JUDGE_MODE": "queue",
            "JUDGE_BACKEND": "direct",
            "TEST_CASES_DIR": str(tmp / "test_cases"),
            "JUDGE_WORK_DIR": str(tmp / "work"),
            "JUDGE_MAX_PROCESSES": "2",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "judge"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 45
        online = False
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/ping", timeout=2) as resp:
                    if json.loads(resp.read())["success"]:
                        online = True
                        break
            except Exception:
                time.sleep(0.5)
        assert online, "server did not start"

        body = {
            "task_info": {"task_id": "Q1", "time_limit": 3.0, "memory_limit": 256, "grader": False},
            "task_type": "BATCH",
            "submission": {
                "id": 77,
                "language": "py",
                "source_code": "a,b=map(int,input().split())\nprint(a+b)\n",
            },
        }
        request = urllib.request.Request(
            f"http://127.0.0.1:{PORT}/judge",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Auth-Token": "queue-secret"},
        )
        with urllib.request.urlopen(request, timeout=20) as resp:
            print("queue/dispatch response:", resp.read().decode("utf-8"))

        deadline = time.time() + 40
        while time.time() < deadline and not reports:
            time.sleep(0.3)
        assert reports, "no report received from worker"
        path, token, payload = reports[0]
        assert path == "/submission/77/report", path
        assert token == "queue-secret", token
        result = payload["test_case_results"][0]
        assert result["verdict"] == "ac" and result["score"] == 100.0, payload
        print("queue mode OK:", path, result)
    finally:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True
            )
        else:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()

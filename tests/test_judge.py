"""End-to-end tests for the judging engine and HTTP API.

Run with:  python tests/test_judge.py     (stdlib only, no pytest needed)
The tests use the direct backend; C++ tests need g++ or ziglang.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from judge.execution import commands, make_backend  # noqa: E402
from judge.execution.direct import DirectBackend  # noqa: E402
from judge.judge import run_submission  # noqa: E402
from judge.language import Language  # noqa: E402
from judge.models import JudgeRequest, SourceFile  # noqa: E402
from judge.settings import Settings  # noqa: E402
from judge.test_cases import TestCaseStore, _parse_github_repo  # noqa: E402
from judge.verdict import Verdict  # noqa: E402

PASSED = []


def check(name, condition, detail=""):
    if condition:
        PASSED.append(name)
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  {detail}")
        raise AssertionError(f"{name}: {detail}")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

class FrontendMock:
    def __init__(self):
        reports = self.reports = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                reports.append(
                    {
                        "path": self.path,
                        "token": self.headers.get("X-Auth-Token"),
                        "body": json.loads(body.decode("utf-8")),
                    }
                )
                payload = b'{"success": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def write_task(base: Path, task_id: str, files: dict, config=None):
    d = base / task_id
    d.mkdir(parents=True, exist_ok=True)
    cfg = config or {"grader": False, "batched": False}
    (d / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    for name, content in files.items():
        (d / name).write_text(content, encoding="utf-8")
    return d


def make_settings(tmp: Path, cases: Path, frontend_url: str, **overrides) -> Settings:
    s = Settings(
        secret_key="s3cret",
        frontend_url=frontend_url,
        mode="inline",
        backend="direct",
        work_dir=os.environ.get("WYKOJ_TEST_WORK") or str(tmp / "work"),
        test_cases_dir=str(cases),
        max_job_seconds=120.0,
        test_cases_refresh_seconds=0,
    )
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


def make_request(
    submission_id,
    language,
    source,
    task_id,
    # Generous default: on Windows the runner uses wall-clock time as a proxy
    # for CPU time, and process startup there is noisy.  Linux measures CPU.
    time_limit=5.0,
    memory_limit=256,
    grader=False,
    task_type="BATCH",
    grader_source=None,
    grader_language=None,
    dependencies=None,
):
    info = {
        "task_id": task_id,
        "time_limit": time_limit,
        "memory_limit": memory_limit,
        "grader": grader,
    }
    if grader_source is not None:
        info["grader_source_code"] = grader_source
    if grader_language is not None:
        info["grader_language"] = grader_language
    if dependencies is not None:
        info["dependencies"] = dependencies
    return JudgeRequest.model_validate(
        {
            "task_info": info,
            "task_type": task_type,
            "submission": {
                "id": submission_id,
                "language": language,
                "source_code": source,
            },
        }
    )


def verdicts(outcome):
    if isinstance(outcome, Verdict):
        return outcome
    return [r.verdict for r in outcome]


# --------------------------------------------------------------------------
# tasks
# --------------------------------------------------------------------------

def build_tasks(cases: Path):
    write_task(cases, "PYAPB", {"1.1.in": "2 3\n", "1.1.out": "5\n"})
    write_task(cases, "PYTWO", {"1.1.in": "2 3\n", "1.1.out": "5\n", "1.2.in": "10 1\n", "1.2.out": "11\n"})
    write_task(
        cases,
        "DEP",
        {"1.1.in": "1\n", "1.1.out": "1\n", "2.1.in": "2\n", "2.1.out": "2\n"},
        config={"grader": False, "batched": True, "points": [50, 50], "dependencies": {"2": ["1"]}},
    )
    grader_py = (
        "import sys\n"
        "lines = sys.stdin.read().splitlines()\n"
        "it = iter(lines)\n"
        "i = int(next(it))\n"
        "test_input = [next(it) for _ in range(i)]\n"
        "o = int(next(it))\n"
        "output = [next(it) for _ in range(o)]\n"
        "expected = 0\n"
        "for tok in test_input[0].split():\n"
        "    expected += int(tok)\n"
        "got = None\n"
        "try:\n"
        "    got = int(output[0])\n"
        "except Exception:\n"
        "    pass\n"
        "if got == expected:\n"
        "    print('AC')\n"
        "elif got is not None and got == expected + 1:\n"
        "    print('PS 50')\n"
        "else:\n"
        "    print('WA')\n"
    )
    write_task(
        cases,
        "GRADER",
        {"1.1.in": "2 3\n"},
        config={"grader": True, "batched": True, "points": [100], "grader_file": "grader.py", "grader_language": "Python"},
    )
    interactive_grader = (
        "#include <bits/stdc++.h>\n"
        "using namespace std;\n"
        "int contestant(int n);\n"
        "string grader() {\n"
        "    int n;\n"
        "    if (!(cin >> n)) return \"WA\";\n"
        "    return contestant(n) == 2 * n ? \"AC\" : \"WA\";\n"
        "}\n"
    )
    write_task(
        cases,
        "INTERACTIVE",
        {"1.1.in": "5\n"},
        config={"grader": True, "batched": False, "grader_file": "grader.cpp", "grader_language": "C++"},
    )
    return grader_py, interactive_grader


# --------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------

def test_basics(tmp: Path, cases: Path, frontend: FrontendMock):
    settings = make_settings(tmp, cases, frontend.url)
    store = TestCaseStore(settings)

    source = "a, b = map(int, input().split())\nprint(a + b)\n"
    outcome = run_submission(make_request(1, "py", source, "PYAPB"), settings, store=store)
    check("python AC", verdicts(outcome) == [Verdict.AC], repr(outcome))

    outcome = run_submission(
        make_request(2, "py", "a, b = map(int, input().split())\nprint(a - b)\n", "PYAPB"),
        settings,
        store=store,
    )
    check("python WA", verdicts(outcome) == [Verdict.WA], repr(outcome))

    # Python is interpreted, so a syntax error surfaces at run time (RE), just
    # like in the original judge implementation.
    outcome = run_submission(
        make_request(3, "py", "def broken(:\n    pass\n", "PYAPB"), settings, store=store
    )
    check("python syntax error -> RE", verdicts(outcome) == [Verdict.RE], repr(outcome))

    outcome = run_submission(
        make_request(4, "py", "raise SystemExit(3)\n", "PYAPB"), settings, store=store
    )
    check("python RE", verdicts(outcome) == [Verdict.RE], repr(outcome))

    outcome = run_submission(
        make_request(5, "py", "while True:\n    pass\n", "PYAPB", time_limit=0.3),
        settings,
        store=store,
    )
    check("python TLE", verdicts(outcome) == [Verdict.TLE], repr(outcome))

    outcome = run_submission(
        make_request(6, "py", "print(999)\n", "MISSING_TASK"), settings, store=store
    )
    check("missing test cases -> SE", outcome == Verdict.SE, repr(outcome))

    tiny = make_settings(tmp, cases, frontend.url, max_job_seconds=0.01)
    outcome = run_submission(
        make_request(7, "py", "print(5)\n", "PYAPB"), tiny, store=store
    )
    check("budget exhausted -> SE", outcome == Verdict.SE, repr(outcome))


def test_cpp(tmp: Path, cases: Path, frontend: FrontendMock):
    settings = make_settings(tmp, cases, frontend.url)
    store = TestCaseStore(settings)

    cpp = (
        "#include <bits/stdc++.h>\n"
        "using namespace std;\n"
        "int main(){ int a,b; cin>>a>>b; cout<<a+b<<'\\n'; }\n"
    )
    # A generous limit keeps the Windows wall-clock proxy stable on first launch
    # (antivirus scanning a freshly built executable); Linux measures CPU time.
    outcome = run_submission(
        make_request(10, "cpp", cpp, "PYAPB", time_limit=8.0), settings, store=store
    )
    check("c++ AC (g++/clang)", verdicts(outcome) == [Verdict.AC], repr(outcome))
    if not isinstance(outcome, Verdict):
        # Peak RSS is only reported by the POSIX helper (wait4 rusage).
        check(
            "c++ time recorded",
            outcome[0].time_used > 0 and (os.name == "nt" or outcome[0].memory_used > 0),
            repr(outcome[0]),
        )

    bad_cpp = "int main() { this is not c++; }\n"
    outcome = run_submission(
        make_request(12, "cpp", bad_cpp, "PYAPB", time_limit=8.0), settings, store=store
    )
    check("c++ CE", outcome == Verdict.CE, repr(outcome))

    if commands.has_ziglang():
        # Force the zig toolchain to exercise the bundled libc++ + shim path.
        original = commands.find_compiler
        commands.find_compiler = lambda language, **kwargs: (
            commands.zig_compiler("cpp") if language == "cpp" else original(language, **kwargs)
        )
        try:
            zig_prefix = commands.zig_compiler("cpp")
            check(
                "zig compiler uses the bundled binary",
                zig_prefix is not None
                and zig_prefix[0] != sys.executable
                and os.path.basename(zig_prefix[0]).lower() in ("zig", "zig.exe"),
                repr(zig_prefix),
            )
            outcome = run_submission(
                make_request(11, "cpp", cpp, "PYAPB", time_limit=8.0), settings, store=store
            )
            check("c++ AC (zig)", verdicts(outcome) == [Verdict.AC], repr(outcome))
        finally:
            commands.find_compiler = original


def test_grader(tmp: Path, cases: Path, frontend: FrontendMock, grader_py: str, interactive_grader: str):
    settings = make_settings(tmp, cases, frontend.url)
    store = TestCaseStore(settings)

    good = "a, b = map(int, input().split())\nprint(a + b)\n"
    outcome = run_submission(
        make_request(
            20, "py", good, "GRADER", time_limit=8.0, grader=True,
            grader_source=grader_py, grader_language="py"
        ),
        settings,
        store=store,
    )
    check("batch grader AC", verdicts(outcome) == [Verdict.AC] and outcome[0].score == 100.0, repr(outcome))

    partial = "a, b = map(int, input().split())\nprint(a + b + 1)\n"
    outcome = run_submission(
        make_request(
            21, "py", partial, "GRADER", time_limit=8.0, grader=True,
            grader_source=grader_py, grader_language="py"
        ),
        settings,
        store=store,
    )
    check(
        "batch grader PS 50",
        verdicts(outcome) == [Verdict.PS] and outcome[0].score == 50.0,
        repr(outcome),
    )

    bad = "print('nope')\n"
    outcome = run_submission(
        make_request(
            22, "py", bad, "GRADER", time_limit=8.0, grader=True,
            grader_source=grader_py, grader_language="py"
        ),
        settings,
        store=store,
    )
    check("batch grader WA", verdicts(outcome) == [Verdict.WA], repr(outcome))


def test_interactive(tmp: Path, cases: Path, frontend: FrontendMock, interactive_grader: str):
    settings = make_settings(tmp, cases, frontend.url)
    store = TestCaseStore(settings)

    submission = "int contestant(int n) { return 2 * n; }\n"
    outcome = run_submission(
        make_request(
            30,
            "cpp",
            submission,
            "INTERACTIVE",
            time_limit=8.0,
            grader=True,
            grader_source=interactive_grader,
            grader_language="cpp",
            task_type="INTERACTIVE",
        ),
        settings,
        store=store,
    )
    check("interactive AC", verdicts(outcome) == [Verdict.AC], repr(outcome))

    wrong = "int contestant(int n) { return n; }\n"
    outcome = run_submission(
        make_request(
            31,
            "cpp",
            wrong,
            "INTERACTIVE",
            time_limit=8.0,
            grader=True,
            grader_source=interactive_grader,
            grader_language="cpp",
            task_type="INTERACTIVE",
        ),
        settings,
        store=store,
    )
    check("interactive WA", verdicts(outcome) == [Verdict.WA], repr(outcome))


def test_dependencies(tmp: Path, cases: Path, frontend: FrontendMock):
    settings = make_settings(tmp, cases, frontend.url)
    store = TestCaseStore(settings)
    deps = {"2": ["1"]}

    # Correct on subtask 1, wrong on subtask 2 -> both are judged.
    source = "x = int(input())\nprint(x if x == 1 else 9)\n"
    outcome = run_submission(make_request(40, "py", source, "DEP", dependencies=deps), settings, store=store)
    check("dependency satisfied", verdicts(outcome) == [Verdict.AC, Verdict.WA], repr(outcome))

    # Wrong on subtask 1 -> subtask 2 is skipped.
    outcome = run_submission(make_request(41, "py", "print(9)\n", "DEP", dependencies=deps), settings, store=store)
    check("dependency skip", verdicts(outcome) == [Verdict.WA, Verdict.SK], repr(outcome))


def test_server(tmp: Path, cases: Path, frontend: FrontendMock):
    from fastapi.testclient import TestClient

    from judge.server import create_app

    settings = make_settings(tmp, cases, frontend.url)
    app = create_app(settings)
    client = TestClient(app)

    check("GET /ping", client.get("/ping").json() == {"success": True})

    body = {
        "task_info": {
            "task_id": "PYAPB",
            "time_limit": 5.0,
            "memory_limit": 256,
            "grader": False,
        },
        "task_type": "BATCH",
        "submission": {
            "id": 50,
            "language": "py",
            "source_code": "a,b=map(int,input().split())\nprint(a+b)\n",
        },
    }
    r = client.post("/judge", json=body)
    check("POST /judge rejects bad token", r.json() == {"success": False})

    frontend.reports.clear()
    r = client.post("/judge", json=body, headers={"X-Auth-Token": "s3cret"})
    payload = r.json()
    check("POST /judge inline reports", payload.get("success") is True and payload.get("verdict") == "ac", repr(payload))
    check("report reached frontend", len(frontend.reports) == 1, repr(frontend.reports))
    report = frontend.reports[0]
    check("report path", report["path"] == "/submission/50/report", report["path"])
    check("report token", report["token"] == "s3cret", repr(report["token"]))
    check(
        "report payload",
        report["body"]["test_case_results"][0]["verdict"] == "ac"
        and report["body"]["test_case_results"][0]["score"] == 100.0,
        repr(report["body"]),
    )

    r = client.post("/pull_test_cases", headers={"X-Auth-Token": "s3cret"})
    check("POST /pull_test_cases", r.json() == {"success": True}, r.text)


def test_github_sync(tmp: Path):
    # Fake the GitHub contents API (listing) and raw download URLs.
    listing = [
        {"name": "1.1.in", "type": "file", "sha": "sha-in", "size": 4, "download_url": "https://raw.example/1.1.in"},
        {"name": "1.1.out", "type": "file", "sha": "sha-out", "size": 2, "download_url": "https://raw.example/1.1.out"},
        {"name": "config.json", "type": "file", "sha": "sha-cfg", "size": 34, "download_url": "https://raw.example/config.json"},
    ]
    raw_files = {
        "https://raw.example/1.1.in": b"1 2\n",
        "https://raw.example/1.1.out": b"3\n",
        "https://raw.example/config.json": b'{"grader": false, "batched": false}',
    }

    class FakeResponse:
        def __init__(self, status_code=200, json_data=None, content=b""):
            self.status_code = status_code
            self._json = json_data
            self.content = content

        def json(self):
            if self._json is None:
                raise ValueError("no json")
            return self._json

    def fake_get(url, headers=None, params=None, timeout=None, **kwargs):
        if "/contents/" in url:
            return FakeResponse(200, json_data=listing)
        if url in raw_files:
            return FakeResponse(200, content=raw_files[url])
        return FakeResponse(404)

    import judge.test_cases as tc

    original_get = tc.requests.get
    tc.requests.get = fake_get
    try:
        empty_cases = tmp / "empty_cases"
        empty_cases.mkdir(exist_ok=True)
        settings = make_settings(tmp, empty_cases, "http://127.0.0.1:1")
        settings.test_cases_github = "https://github.com/example/wykoj-test-cases"
        store = TestCaseStore(settings)
        files = store.list_files("SYNC")
        check("github listing", {"1.1.in", "1.1.out"} <= files, repr(files))
        check("github reads file lazily", store.read_file("SYNC", "1.1.out") == "3\n")
        check("github pull works", store.pull() is True)
        check("github url parse", _parse_github_repo("git@github.com:a/b.git") == ("a", "b"))
    finally:
        tc.requests.get = original_get


def test_backend_selection():
    from judge.execution import detect_backend

    s = Settings(backend="direct")
    check("explicit backend", detect_backend(s) == "direct")
    s = Settings(backend="auto")
    got = detect_backend(s)
    check("auto backend resolves", got in ("isolate", "direct", "vercel-sandbox"), got)


def test_vercel_environment_defaults():
    from judge.execution import detect_backend
    from judge.execution.base import CompilerUnavailableError

    os.environ["VERCEL"] = "1"
    try:
        s = Settings(secret_key="k", mode="auto", backend="auto")
        check("Vercel defaults to inline mode", s.effective_mode() == "inline")
        try:
            got = detect_backend(s)
            refused = False
        except CompilerUnavailableError:
            got = None
            refused = True
        check(
            "Vercel refuses the unsandboxed direct fallback",
            refused,
            got,
        )
        os.environ["JUDGE_ALLOW_UNSAFE_DIRECT"] = "1"
        try:
            check(
                "Vercel selects direct only on explicit opt-in",
                detect_backend(s) == "direct",
            )
        finally:
            os.environ.pop("JUDGE_ALLOW_UNSAFE_DIRECT", None)
        s.vercel_sandbox_snapshot_id = "snap_x"
        import shutil

        if not (shutil.which("isolate") and os.path.isdir("/var/local/lib/isolate")):
            check(
                "Vercel auto backend uses the sandbox when configured",
                detect_backend(s) == "vercel-sandbox",
            )
    finally:
        os.environ.pop("VERCEL", None)


def test_sandbox_backend_flow(tmp: Path, cases: Path):
    """Exercise the Vercel Sandbox backend against a fake SDK box."""
    try:
        import vercel.sandbox.sync as sandbox_sync
    except Exception:
        print("SKIP  vercel-sandbox SDK is not installed")
        return

    from judge.execution.vercel_sandbox import VercelSandboxBackend

    state = {"files": {}, "commands": [], "closed": False}

    class FakeFS:
        def mkdir(self, path, recursive=True):
            state.setdefault("dirs", []).append(path)

        def write_text(self, path, text):
            state["files"][path] = text

        def write_bytes(self, path, data):
            state["files"][path] = data

        def batch(self, **kwargs):
            outer = self

            class _Batch:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def write_text(self, path, text):
                    outer.write_text(path, text)

            return _Batch()

    class FakeCompleted:
        def __init__(self, returncode=0, stdout=b"", stderr=b""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    class FakeBox:
        def __init__(self):
            self.fs = FakeFS()

        def destroy(self, **kwargs):
            state["closed"] = True
            return self

        def run_command(self, command, args=None, *, cwd=None, env=None, input=None,
                        capture_output=True, kill_after=None, check=False, **kwargs):
            args = list(args or [])
            state["commands"].append((command, args, env, input))
            if command == "sh":
                return FakeCompleted(stdout=b"python3=/usr/bin/python3\ng++=/usr/bin/g++\n")
            if args and args[-1].endswith("runner.py"):
                spec = json.loads(env["WYKOJ_RUN_SPEC"])
                out = __import__("base64").b64encode(b"5\n").decode()
                payload = {
                    "status": "OK", "time": 0.01, "max_rss_kb": 1024, "exit_code": 0,
                    "stdout": out, "stderr": "", "truncated": False, "message": "",
                }
                return FakeCompleted(stdout=json.dumps(payload).encode())
            return FakeCompleted()

    class FakeCtx:
        def __init__(self):
            self.box = FakeBox()

        def __enter__(self):
            return self.box

        def __exit__(self, *exc):
            state["closed"] = True
            return False

    original = sandbox_sync.create_sandbox
    sandbox_sync.create_sandbox = lambda **kwargs: FakeCtx()
    # The fake sandbox cannot be parked: keep destroy-on-close for this test.
    previous_reuse = os.environ.get("VERCEL_SANDBOX_REUSE")
    os.environ["VERCEL_SANDBOX_REUSE"] = "0"
    try:
        settings = make_settings(tmp, cases, "http://127.0.0.1:1")
        settings.vercel_sandbox_snapshot_id = "snap_test"
        cpp = "int main(){return 0;}\n"
        with VercelSandboxBackend(settings) as backend:
            box = backend.create_box()
            argv = backend.prepare(box, Language.cpp, "code", [SourceFile("submission", cpp)])
            result = backend.run(box, argv, "2 3\n", 1.0, 256)
        check(
            "sandbox backend flow",
            result.status == "OK" and result.stdout.strip() == "5" and state["closed"],
            repr(result),
        )
        # The source is written by the same shell command that compiles it,
        # not by a separate fs upload.
        compile_scripts = [
            args[1]
            for command, args, _env, _input in state["commands"]
            if command == "sh" and len(args) >= 2 and args[0] == "-c"
            and "code_submission.cpp" in args[1]
        ]
        check(
            "sandbox shipped runner and sources",
            any(path.endswith("runner.py") for path in state["files"])
            and any(
                "code_submission.cpp" in script and "g++" in script
                for script in compile_scripts
            ),
            repr(list(state["files"])) + repr(compile_scripts)[:200],
        )
    finally:
        sandbox_sync.create_sandbox = original
        if previous_reuse is None:
            os.environ.pop("VERCEL_SANDBOX_REUSE", None)
        else:
            os.environ["VERCEL_SANDBOX_REUSE"] = previous_reuse


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wykoj-tests-"))
    print(f"working in {tmp}")
    frontend = FrontendMock()
    try:
        cases = tmp / "test_cases"
        cases.mkdir()
        grader_py, interactive_grader = build_tasks(cases)
        test_basics(tmp, cases, frontend)
        test_cpp(tmp, cases, frontend)
        test_grader(tmp, cases, frontend, grader_py, interactive_grader)
        test_interactive(tmp, cases, frontend, interactive_grader)
        test_dependencies(tmp, cases, frontend)
        test_server(tmp, cases, frontend)
        test_github_sync(tmp)
        test_backend_selection()
        test_vercel_environment_defaults()
        test_sandbox_backend_flow(tmp, cases)
    finally:
        frontend.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nALL {len(PASSED)} CHECKS PASSED")


if __name__ == "__main__":
    main()

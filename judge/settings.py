"""Runtime settings for the judging backend.

Everything is driven by environment variables so the same code can run:

* natively (``python -m judge``) with or without isolate,
* in Docker,
* as a Vercel Function (serverless / inline mode).

For backwards compatibility a ``config.json`` is still read when present
(see the original README).  Environment variables always win.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_FRONTEND_URL = "http://wykoj:3000"


def on_vercel() -> bool:
    """True when running inside a Vercel Function (or ``vercel dev``)."""
    return bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def _env_number(name: str, default: float, cast=float):
    value = os.environ.get(name)
    if value is None or value == "":
        return cast(default)
    try:
        return cast(float(value))
    except (TypeError, ValueError):
        return cast(default)


def _read_config_json() -> dict:
    candidates = []
    explicit = os.environ.get("WYKOJ_CONFIG")
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(Path.cwd() / "config.json")
    candidates.append(REPO_ROOT / "config.json")
    for path in candidates:
        try:
            if path.is_file():
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError):
            continue
    return {}


@dataclass
class Settings:
    # Shared secret between the frontend and the judge (X-Auth-Token).
    secret_key: str | None = None
    # Where the frontend lives; judge POSTs results to <url>/submission/<id>/report
    frontend_url: str = DEFAULT_FRONTEND_URL

    # "auto" | "queue" | "inline"
    mode: str = "auto"
    # "auto" | "isolate" | "direct" | "vercel-sandbox"
    backend: str = "auto"

    port: int = 8080
    max_processes: int = 4

    # Overall budget for one submission. Kept well below the Vercel function
    # limit (300 s on Hobby) so a verdict can still be reported in time.
    max_job_seconds: float = 210.0
    # Captured stdout per test case. Some tasks legitimately print ~10 MB
    # (e.g. C2635); the old 4 MB cap truncated those and turned correct
    # solutions into WA.
    max_output_bytes: int = 32 * 1024 * 1024
    # Generous: the first Zig (libc++/zig cc) compile in a fresh environment can
    # take well over a minute while its standard library cache is built.
    compile_timeout: float = 180.0

    # Limits used when running a task's grader (not the submission itself).
    grader_time_limit: float = 10.0
    grader_memory_limit: int = 1024
    # Wall clock ceiling for runs that have no CPU time limit.
    default_wall_limit: float = 30.0

    # Scratch space (writable on Vercel only under /tmp).
    work_dir: str = ""

    # Test cases: either a local directory, or a GitHub repository that is
    # downloaded at runtime (needed on serverless where `git pull` is not
    # available and the filesystem is read-only).
    test_cases_dir: str | None = None
    test_cases_github: str | None = None
    test_cases_ref: str | None = None
    github_token: str | None = None
    test_cases_refresh_seconds: int = 300
    # Per-file downloads are latency-bound: one thread per file up to this cap.
    test_cases_prefetch_workers: int = 64
    # Above this total size the prefetch is skipped (files are then loaded
    # lazily, one at a time, inside the judging loop).
    test_cases_prefetch_max_bytes: int = 512 * 1024 * 1024

    # Optional prepared image/snapshot for the Vercel Sandbox backend.  Compiled
    # languages need one that ships gcc/g++/ocamlopt.
    vercel_sandbox_snapshot_id: str | None = None
    vercel_sandbox_image: str | None = None
    vercel_sandbox_timeout: float = 0.0

    # Compiler overrides (path or command name).
    cc: str | None = None
    cxx: str | None = None
    ocamlopt: str | None = None

    def effective_mode(self) -> str:
        if self.mode in ("queue", "inline"):
            return self.mode
        return "inline" if on_vercel() else "queue"

    def work_directory(self) -> str:
        if self.work_dir:
            return self.work_dir
        return os.path.join(tempfile.gettempdir(), "wykoj-judge")

    def frontend_base_url(self) -> str:
        return (self.frontend_url or DEFAULT_FRONTEND_URL).rstrip("/")


def load_settings() -> Settings:
    cfg = _read_config_json()
    s = Settings()

    s.secret_key = _env("SECRET_KEY") or (_env("WYKOJ_SECRET_KEY")) or cfg.get("SECRET_KEY")
    s.frontend_url = (
        _env("FRONTEND_URL") or cfg.get("FRONTEND_URL") or DEFAULT_FRONTEND_URL
    )
    s.mode = (_env("JUDGE_MODE") or "auto").lower()
    s.backend = (_env("JUDGE_BACKEND") or "auto").lower()

    s.port = _env_number("PORT", 8080, int)
    s.max_processes = _env_number("JUDGE_MAX_PROCESSES", 4, int)
    s.max_job_seconds = _env_number("JUDGE_MAX_SECONDS", 210.0, float)
    s.max_output_bytes = _env_number("JUDGE_MAX_OUTPUT_BYTES", 32 * 1024 * 1024, int)
    s.compile_timeout = _env_number("JUDGE_COMPILE_TIMEOUT", 180.0, float)
    s.grader_time_limit = _env_number("JUDGE_GRADER_TIME_LIMIT", 10.0, float)
    s.grader_memory_limit = _env_number("JUDGE_GRADER_MEMORY_LIMIT", 1024, int)
    s.default_wall_limit = _env_number("JUDGE_DEFAULT_WALL_LIMIT", 30.0, float)

    s.work_dir = _env("JUDGE_WORK_DIR") or cfg.get("JUDGE_WORK_DIR") or ""

    s.test_cases_dir = _env("TEST_CASES_DIR") or cfg.get("TEST_CASES_DIR")
    s.test_cases_github = _env("TEST_CASES_GITHUB") or cfg.get("TEST_CASES_GITHUB")
    s.test_cases_ref = _env("TEST_CASES_REF") or cfg.get("TEST_CASES_REF")
    s.github_token = _env("GITHUB_TOKEN") or cfg.get("GITHUB_TOKEN")
    s.test_cases_refresh_seconds = _env_number(
        "TEST_CASES_REFRESH_SECONDS", 300, int
    )
    s.test_cases_prefetch_workers = _env_number(
        "TEST_CASES_PREFETCH_WORKERS", 64, int
    )
    s.test_cases_prefetch_max_bytes = _env_number(
        "TEST_CASES_PREFETCH_MAX_MB", 512, int
    ) * 1024 * 1024

    s.vercel_sandbox_snapshot_id = _env("VERCEL_SANDBOX_SNAPSHOT_ID")
    s.vercel_sandbox_image = _env("VERCEL_SANDBOX_IMAGE")
    s.vercel_sandbox_timeout = _env_number("VERCEL_SANDBOX_TIMEOUT", 0.0, float)

    s.cc = _env("CC")
    s.cxx = _env("CXX")
    s.ocamlopt = _env("OCAMLOPT")
    return s


_current: Settings | None = None


def get_settings() -> Settings:
    global _current
    if _current is None:
        _current = load_settings()
    return _current


def set_settings(settings: Settings | None) -> None:
    global _current
    _current = settings

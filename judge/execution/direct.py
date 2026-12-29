"""Run submissions directly as child processes of the judge.

This backend needs no special privileges, so it works on Vercel and on any
development machine.  Resource limits are enforced with ``setrlimit`` on
POSIX (CPU, address space, file size), and with a wall-clock kill on Windows.
It does *not* provide filesystem/network isolation; see the README for when to
use isolate or Vercel Sandbox instead.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import List, Optional

from .. import extensions
from ..language import Language
from ..models import SourceFile
from ..settings import REPO_ROOT, Settings
from . import commands
from .base import (
    Backend,
    BoxHandle,
    CompilationError,
    CompilerUnavailableError,
    ExecutionResult,
)
from .common import parse_runner_result, wall_limit_for

logger = logging.getLogger(__name__)

RUNNER_PATH = str(Path(__file__).resolve().parent / "runner.py")

_zig_cache_lock = threading.Lock()


def _zig_global_cache(settings: Settings) -> str:
    """Writable Zig global cache for this instance.

    When the deployment ships a prewarmed cache (scripts/prewarm_zig.py runs at
    build time), copy it into the work directory once so cold instances do not
    have to build libc++ from source on the first C++ submission.
    """
    work = os.path.abspath(settings.work_directory())
    target = os.path.join(work, "zig-global-cache")
    marker = os.path.join(target, ".prewarm-done")
    bundled = os.path.join(str(REPO_ROOT), "zig-cache-prewarm")
    with _zig_cache_lock:
        if os.path.isfile(marker):
            return target
        os.makedirs(work, exist_ok=True)
        if os.path.isdir(bundled):
            try:
                shutil.copytree(bundled, target, dirs_exist_ok=True)
                logger.info("seeded zig cache from prewarmed build cache")
            except OSError as exc:
                logger.warning("could not copy prewarmed zig cache: %s", exc)
        os.makedirs(target, exist_ok=True)
        try:
            with open(marker, "w", encoding="utf-8") as f:
                f.write("1")
        except OSError:
            pass
        return target

# A small, predictable environment for compiling; Zig needs writable cache dirs.
_COMPILE_ENV_KEYS = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "LOCALAPPDATA",
    "PYTHONPATH",
)


def _compile_env(workdir: str, zig_global_cache: str, zig_local_cache: str) -> dict:
    env = {k: os.environ[k] for k in _COMPILE_ENV_KEYS if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = workdir
    env["TMPDIR"] = workdir
    env["TMP"] = workdir
    env["TEMP"] = workdir
    env["ZIG_GLOBAL_CACHE_DIR"] = zig_global_cache
    env["ZIG_LOCAL_CACHE_DIR"] = zig_local_cache
    env["PYTHONUTF8"] = "1"
    return env


class DirectBackend(Backend):
    name = "direct"

    def __init__(self, settings: Settings):
        self.settings = settings
        base = os.path.abspath(settings.work_directory())
        os.makedirs(base, exist_ok=True)
        self.root = tempfile.mkdtemp(prefix="job-", dir=base)
        self._counter = 0
        self._boxes: List[BoxHandle] = []

    # -- boxes -------------------------------------------------------------

    def create_box(self) -> BoxHandle:
        box = BoxHandle(
            id=self._counter,
            workdir=os.path.join(self.root, f"box{self._counter}"),
        )
        os.makedirs(box.workdir, exist_ok=True)
        self._counter += 1
        self._boxes.append(box)
        return box

    # -- compilation -------------------------------------------------------

    def prepare(
        self,
        box: BoxHandle,
        language: Language,
        base_name: str,
        source_files: List[SourceFile],
    ) -> List[str]:
        ext = extensions.file_extensions.get(language)
        if ext is None:
            raise NotImplementedError(f"unsupported language: {language}")

        written: List[str] = []
        for src in source_files:
            path = os.path.join(box.workdir, f"{base_name}_{src.filename}.{ext}")
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(src.code)
            written.append(path)

        if language == Language.py:
            if len(written) > 1:
                raise NotImplementedError("Python does not support non-batch tasks")
            return [os.path.abspath(sys.executable), written[0]]

        compiler = commands.find_compiler(
            language.value,
            cc=self.settings.cc,
            cxx=self.settings.cxx,
            ocamlopt=self.settings.ocamlopt,
        )
        if compiler is None:
            raise CompilerUnavailableError(
                f"no compiler available for language {language.value!r}"
            )

        exe = os.path.join(box.workdir, "program.exe" if os.name == "nt" else "program")
        shim_dir = None
        if language in (Language.c, Language.cpp) and commands.is_zig(compiler):
            shim_dir = commands.write_cpp_shim(os.path.join(box.workdir, "include"))

        argv = commands.compile_argv(language.value, compiler, written, exe, shim_dir)
        # Share the Zig cache between submissions on the same instance (and
        # seed it from the build-time cache when one was shipped).
        if commands.is_zig(compiler):
            global_cache = _zig_global_cache(self.settings)
            # The local cache is per compilation, so stale entries can never
            # make Zig rebuild its standard library.
            local_cache = os.path.join(box.workdir, ".zig-local-cache")
        else:
            shared = os.path.join(self.settings.work_directory(), "zig-cache")
            global_cache = local_cache = shared
        env = _compile_env(box.workdir, global_cache, local_cache)
        compile_started = time.perf_counter()
        try:
            proc = subprocess.run(
                argv,
                cwd=box.workdir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.settings.compile_timeout,
            )
        except subprocess.TimeoutExpired:
            raise CompilationError("compilation timed out")
        except OSError as exc:
            raise CompilerUnavailableError(f"could not run compiler: {exc}")

        if proc.returncode != 0:
            logger.error(
                "compilation failed (%s):\n%s",
                " ".join(argv),
                (proc.stderr or "")[-4000:],
            )
            raise CompilationError((proc.stderr or "compilation failed")[-4000:])
        if not os.path.isfile(exe):
            raise CompilerUnavailableError(
                f"compiler did not produce an executable: {' '.join(argv)}"
            )
        logger.info(
            "compiled %s in %.2fs using %s",
            language.value,
            time.perf_counter() - compile_started,
            os.path.basename(compiler[0]),
        )
        return [exe]

    # -- execution ---------------------------------------------------------

    def run(
        self,
        box: BoxHandle,
        argv: List[str],
        stdin_text: str,
        time_limit: Optional[float] = None,
        memory_limit: Optional[int] = None,
    ) -> ExecutionResult:
        wall_limit = wall_limit_for(time_limit, self.settings)
        spec = json.dumps(
            {
                "argv": list(argv),
                "cwd": box.workdir,
                "time_limit": time_limit,
                "memory_limit_mb": memory_limit,
                "wall_limit": wall_limit,
                "max_output": self.settings.max_output_bytes,
            }
        )
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "WYKOJ_RUN_SPEC": spec,
            "PYTHONUTF8": "1",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATHEXT", "COMSPEC"):
            if key in os.environ:
                env[key] = os.environ[key]

        try:
            proc = subprocess.run(
                [sys.executable, RUNNER_PATH],
                input=stdin_text.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=wall_limit + 30.0,
            )
        except subprocess.TimeoutExpired:
            return ExecutionResult(status="XX", message="execution helper timed out")
        except OSError as exc:
            return ExecutionResult(status="XX", message=f"could not start helper: {exc}")
        return parse_runner_result(proc.stdout, proc.stderr)

    # -- cleanup -----------------------------------------------------------

    def cleanup(self, box: BoxHandle) -> None:
        if box.workdir:
            shutil.rmtree(box.workdir, ignore_errors=True)

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

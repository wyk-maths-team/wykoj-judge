"""The original isolate-based backend (Linux, self-hosted / Docker).

``isolate`` is the only backend that gives real kernel-level sandboxing
(namespaces, cgroups).  It is used automatically when the binary is available
and falls back to the other backends elsewhere (for example on Vercel).
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
from typing import List, Optional

from .. import extensions
from ..language import Language
from ..models import SourceFile
from ..settings import Settings
from .base import (
    Backend,
    BoxHandle,
    CompilationError,
    CompilerUnavailableError,
    ExecutionResult,
    JudgeCleanupError,
)

logger = logging.getLogger(__name__)

SANDBOX_ROOT = "/var/local/lib/isolate"

# Box ids used by queue workers are slot*2 and slot*2+1.  Inline jobs allocate
# from this separate pool so they never collide with the workers.
_POOL_LOCK = threading.Lock()
_POOL_COND = threading.Condition(_POOL_LOCK)
_POOL_IDS = list(range(64, 160))


def _acquire_dynamic_id() -> int:
    with _POOL_COND:
        if not _POOL_IDS:
            _POOL_COND.wait(timeout=60)
        if not _POOL_IDS:
            raise CompilerUnavailableError("no free isolate box available")
        return _POOL_IDS.pop()


def _release_dynamic_id(box_id: int) -> None:
    with _POOL_COND:
        if 64 <= box_id < 160 and box_id not in _POOL_IDS:
            _POOL_IDS.append(box_id)
            _POOL_COND.notify()


class IsolateBackend(Backend):
    name = "isolate"

    def __init__(self, settings: Settings, slot: Optional[int] = None):
        if shutil.which("isolate") is None:
            raise CompilerUnavailableError("the isolate binary is not installed")
        if not os.path.isdir(SANDBOX_ROOT):
            raise CompilerUnavailableError(
                f"{SANDBOX_ROOT} is missing; isolate is not usable in this environment"
            )
        self.settings = settings
        self.slot = slot
        self._slot_used = 0
        self._boxes: List[BoxHandle] = []
        base = os.path.abspath(settings.work_directory())
        os.makedirs(base, exist_ok=True)
        self._staging = tempfile.mkdtemp(prefix="isolate-", dir=base)

    # -- boxes -------------------------------------------------------------

    def create_box(self) -> BoxHandle:
        if self.slot is not None:
            if self._slot_used >= 2:
                raise RuntimeError("an isolate slot provides at most two boxes")
            box_id = self.slot * 2 + self._slot_used
            self._slot_used += 1
            dynamic = False
        else:
            box_id = _acquire_dynamic_id()
            dynamic = True
        box = BoxHandle(
            id=box_id,
            workdir=os.path.join(SANDBOX_ROOT, str(box_id), "box"),
            meta={"initialized": False, "dynamic": dynamic},
        )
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
        box_id = box.id
        subprocess.run(
            ["isolate", "-b", str(box_id), "--cleanup"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        init = subprocess.run(
            ["isolate", "-b", str(box_id), "--init"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if init.returncode != 0:
            raise CompilerUnavailableError(
                f"isolate --init failed for box {box_id}: {init.stderr.strip()}"
            )
        box.meta["initialized"] = True
        box.meta["needs_cleanup"] = True

        ext = extensions.file_extensions.get(language)
        if ext is None:
            raise NotImplementedError(f"unsupported language: {language}")

        sandbox_path = f"{SANDBOX_ROOT}/{box_id}/box"
        names = [f"{base_name}_{src.filename}.{ext}" for src in source_files]
        for name, src in zip(names, source_files):
            staged = os.path.join(self._staging, name)
            with open(staged, "w", encoding="utf-8", newline="\n") as f:
                f.write(src.code)
            shutil.copy(staged, sandbox_path)

        compile_args: Optional[List[str]] = None
        run_args: Optional[List[str]] = None
        if language == Language.cpp:
            compile_args = ["/usr/bin/g++", "-O2", "-o", base_name, *names, "--std=c++20"]
        elif language == Language.c:
            compile_args = ["/usr/bin/gcc", "-O2", "-o", base_name, *names, "-lm"]
        elif language == Language.ocaml:
            compile_args = ["/usr/bin/ocamlopt", "-S", "-o", base_name, *names]
        elif language == Language.py:
            if len(names) > 1:
                raise NotImplementedError("Python does not support non-batch tasks")
            run_args = ["/usr/bin/python3", names[0]]
        else:
            raise NotImplementedError(f"unsupported language: {language}")

        if compile_args:
            try:
                proc = subprocess.run(
                    [
                        "isolate",
                        "-b",
                        str(box_id),
                        "--processes",
                        "--env=PATH=/usr/bin:/bin",
                        "-w",
                        "60",
                        "--run",
                        "--",
                        *compile_args,
                    ],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=self.settings.compile_timeout + 10,
                )
            except subprocess.TimeoutExpired:
                raise CompilationError("compilation timed out")
            if proc.returncode != 0:
                logger.error(
                    "isolate compilation failed:\nSTDOUT:\n%s\nSTDERR:\n%s",
                    proc.stdout,
                    proc.stderr,
                )
                raise CompilationError((proc.stderr or "compilation failed")[-4000:])
            run_args = [base_name]

        assert run_args is not None
        return run_args

    # -- execution ---------------------------------------------------------

    def run(
        self,
        box: BoxHandle,
        argv: List[str],
        stdin_text: str,
        time_limit: Optional[float] = None,
        memory_limit: Optional[int] = None,
    ) -> ExecutionResult:
        metadata_path = os.path.join(self._staging, f"metadata-{box.id}.txt")
        try:
            os.remove(metadata_path)
        except OSError:
            pass

        args = ["isolate", "-M", metadata_path, "-b", str(box.id)]
        if time_limit:
            args += ["-t", str(time_limit), "-w", "20"]
        if memory_limit:
            args += ["-m", str(int(memory_limit) * 1024)]
        args += ["--stderr-to-stdout", "--silent", "--run", "--", *argv]

        try:
            proc = subprocess.run(
                args,
                input=stdin_text,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            return ExecutionResult(status="XX", message=f"isolate failed to start: {exc}")

        meta: dict = {}
        try:
            with open(metadata_path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line and ":" in line:
                        key, value = line.split(":", 1)
                        meta[key] = value
        except OSError:
            pass

        status = meta.get("status", "XX")
        try:
            exit_code = int(meta.get("exitcode", proc.returncode if proc.returncode is not None else 0))
        except ValueError:
            exit_code = 0
        try:
            used_time = float(meta.get("time", 0.0) or 0.0)
        except ValueError:
            used_time = 0.0
        try:
            max_rss = int(float(meta.get("max-rss", 0) or 0))
        except ValueError:
            max_rss = 0

        return ExecutionResult(
            status=status,
            time=used_time,
            max_rss_kb=max_rss,
            stdout=proc.stdout or "",
            stderr="",
            exit_code=exit_code,
            message=meta.get("message", ""),
        )

    # -- cleanup -----------------------------------------------------------

    def cleanup(self, box: BoxHandle) -> None:
        if not box.meta.get("initialized"):
            return
        proc = subprocess.run(
            ["isolate", "-b", str(box.id), "--cleanup"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if proc.returncode != 0:
            raise JudgeCleanupError(
                f"failed to clean up isolate box {box.id}: {proc.stderr.strip()}"
            )
        box.meta["initialized"] = False

    def close(self) -> None:
        errors = []
        for box in self._boxes:
            try:
                self.cleanup(box)
            except JudgeCleanupError as exc:
                errors.append(str(exc))
            finally:
                if box.meta.get("dynamic"):
                    _release_dynamic_id(box.id)
        shutil.rmtree(self._staging, ignore_errors=True)
        if errors:
            raise JudgeCleanupError("; ".join(errors))

"""Vercel Sandbox backend: real isolation for untrusted code on Vercel.

Each submission gets its own Firecracker microVM created through the Vercel
Sandbox SDK.  The submission and grader are compiled *inside* the sandbox and
run there with resource limits; only test inputs are shipped in, expected
outputs never leave the judge process.

Requires the ``vercel-sandbox`` package and Vercel credentials (the Python
runtime on Vercel supplies request-scoped OIDC credentials automatically).
Compiled languages need an image/snapshot that contains the compilers; set
``VERCEL_SANDBOX_SNAPSHOT_ID`` or ``VERCEL_SANDBOX_IMAGE``.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import logging
import os
import posixpath
import shlex
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from .. import extensions
from ..language import Language
from ..models import SourceFile
from ..settings import Settings
from . import commands
from .base import (
    Backend,
    BoxHandle,
    CompilationError,
    CompilerUnavailableError,
    ExecutionResult,
    JudgeCleanupError,
)
from .common import parse_runner_result, parse_runner_results, wall_limit_for

logger = logging.getLogger(__name__)

RUNNER_PATH = str(Path(__file__).resolve().parent / "runner.py")
BATCH_RUNNER_PATH = str(Path(__file__).resolve().parent / "batch_runner.py")
ROOT = "/tmp/wykoj-judge"
COMPILE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Which toolchain the last sandbox built from a given snapshot/image had.
# The probe costs a round trip on every submission; the answer only depends
# on the snapshot, which never changes.
_TOOLCHAIN_CACHE: Dict[str, Dict[str, str]] = {}
# Warm sandboxes kept per function instance: creating one costs ~1 s, so the
# next submission on the same instance reuses it instead of a new one.
_IDLE_POOL: List["VercelSandboxBackend"] = []
_IDLE_LOCK = threading.Lock()
_IDLE_MAX = 1
# Payload bytes per batch command (the case count is derived from the time
# limit in _chunk_inputs).  Big test inputs are a single case of many
# megabytes, so chunking by count alone can build one ~200 MB manifest.
BATCH_CHUNK_BYTES = 64 * 1024 * 1024


class _ProgressStream:
    """Binary stderr sink for batch_runner: parses ``P <done> <total>`` lines.

    Written to by the SDK while the sandbox command is still running, so the
    per-case progress reaches the judge before the batch finishes.
    """

    def __init__(self, on_progress):
        self._on_progress = on_progress
        self._buf = b""
        self._tail = b""

    def write(self, data):
        if not data:
            return
        self._tail = (self._tail + data)[-2000:]
        if self._on_progress is None:
            return
        self._buf += data
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if line.startswith(b"P "):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    self._on_progress(int(parts[1]))

    def flush(self):
        pass

    def data(self):
        return self._tail

def _shell_write_b64(path: str, text: str) -> str:
    """A POSIX shell snippet that writes ``text`` to ``path``."""
    data = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return "printf %s " + data + " | base64 -d > " + shlex.quote(path)


def _runner_digest(runner_src: str, batch_src: str) -> str:
    """Content stamp of the runner scripts, baked into the snapshot env."""
    return hashlib.sha256(
        (runner_src + "\0" + batch_src).encode("utf-8")
    ).hexdigest()[:12]


class VercelSandboxBackend(Backend):
    name = "vercel-sandbox"
    supports_batch = True

    def __init__(self, settings: Settings):
        try:
            from vercel.sandbox import NetworkPolicy, SnapshotSource
            from vercel.sandbox import sync as sandbox_sync
        except Exception as exc:  # pragma: no cover - depends on deployment
            raise CompilerUnavailableError(
                f"the vercel-sandbox SDK is not installed: {exc}"
            )
        try:
            from vercel.sandbox import SandboxResources
        except Exception:  # pragma: no cover - older SDK
            SandboxResources = None  # type: ignore[assignment]
        self.settings = settings
        self._sandbox_sync = sandbox_sync
        self._NetworkPolicy = NetworkPolicy
        self._SnapshotSource = SnapshotSource
        self._SandboxResources = SandboxResources
        self._ctx = None
        self._box = None
        self._boxes: List[BoxHandle] = []
        self._counter = 0
        self._python: Optional[str] = None
        self._found: Dict[str, str] = {}
        self._start()

    # -- sandbox lifecycle -------------------------------------------------

    def _start(self) -> None:
        started = time.perf_counter()
        created_at = started
        setup_done = started
        probe_done = started
        kwargs = {"network_policy": self._NetworkPolicy.deny_all()}
        # The default sandbox has 2 vCPUs; double it when the SDK allows so
        # compilation and running have more headroom (override with the env).
        try:
            vcpus = int(os.environ.get("VERCEL_SANDBOX_VCPUS", "4"))
        except ValueError:
            vcpus = 4
        if self._SandboxResources is not None and vcpus > 0:
            kwargs["resources"] = self._SandboxResources(vcpus=vcpus)
        if self.settings.vercel_sandbox_snapshot_id:
            kwargs["source"] = self._SnapshotSource(
                snapshot_id=self.settings.vercel_sandbox_snapshot_id
            )
        elif self.settings.vercel_sandbox_image:
            kwargs["image"] = self.settings.vercel_sandbox_image
        timeout = self.settings.vercel_sandbox_timeout or (
            self.settings.max_job_seconds + 90.0
        )
        kwargs["execution_time_limit"] = float(timeout)
        region = os.environ.get("VERCEL_SANDBOX_REGION")
        if region:
            # Keep the sandbox in the function's region: every API round trip
            # (create, fs batch, command, destroy) is one network hop.
            kwargs["region"] = region

        self._ctx = self._sandbox_sync.create_sandbox(**kwargs)
        self._box = self._ctx.__enter__()
        created_at = time.perf_counter()
        runner_src = Path(RUNNER_PATH).read_text(encoding="utf-8")
        batch_src = Path(BATCH_RUNNER_PATH).read_text(encoding="utf-8")
        digest = _runner_digest(runner_src, batch_src)
        if os.environ.get("VERCEL_SANDBOX_PREBUILT_RUNNERS") == digest:
            # The snapshot already carries ROOT and both runner scripts.
            setup_done = time.perf_counter()
        else:
            self._box.fs.mkdir(ROOT, recursive=True)
            # One archive upload instead of a round trip per file.
            with self._box.fs.batch() as files:
                files.write_text(posixpath.join(ROOT, "runner.py"), runner_src)
                files.write_text(posixpath.join(ROOT, "batch_runner.py"), batch_src)
            setup_done = time.perf_counter()

        cache_key = (
            self.settings.vercel_sandbox_snapshot_id
            or self.settings.vercel_sandbox_image
            or ""
        )
        cached = _TOOLCHAIN_CACHE.get(cache_key)
        preset = (os.environ.get("VERCEL_SANDBOX_TOOLCHAIN") or "").strip()
        if preset:
            # Baked into the snapshot: skip the probe round trip entirely.
            # Accepts JSON or the quote-free "name=/path;name=/path" form
            # (shell quoting of JSON values is easy to mangle).
            parsed = None
            if preset.startswith("{"):
                try:
                    parsed = json.loads(preset)
                except ValueError:
                    parsed = None
            if not isinstance(parsed, dict) or not parsed:
                pairs = {}
                for item in preset.replace(",", ";").split(";"):
                    if "=" in item:
                        key, value = item.split("=", 1)
                        if key.strip() and value.strip():
                            pairs[key.strip()] = value.strip()
                parsed = pairs
            if parsed:
                self._found = {str(k): str(v) for k, v in parsed.items()}
                _TOOLCHAIN_CACHE[cache_key] = dict(self._found)
            else:
                logger.warning("VERCEL_SANDBOX_TOOLCHAIN is not a usable tool list")
        if self._found:
            pass
        elif cached is not None:
            self._found = dict(cached)
        else:
            probe = (
                "for c in python3 python gcc g++ clang cc c++ ocamlopt zig; do "
                "p=$(command -v $c 2>/dev/null) || continue; echo \"$c=$p\"; done"
            )
            try:
                res = self._box.run_command(
                    "sh", ["-c", probe], capture_output=True, kill_after=30
                )
                output = (res.stdout or b"").decode("utf-8", "replace")
                for line in output.splitlines():
                    if "=" in line:
                        key, value = line.split("=", 1)
                        self._found[key.strip()] = value.strip()
                if self._found:
                    _TOOLCHAIN_CACHE[cache_key] = dict(self._found)
            except Exception as exc:  # pragma: no cover - network/SDK dependent
                logger.warning("sandbox toolchain probe failed: %s", exc)
        self._python = self._found.get("python3") or self._found.get("python")
        probe_done = time.perf_counter()
        logger.info(
            "sandbox start took %.2fs (create %.2fs, files %.2fs, probe %.2fs)",
            probe_done - started,
            created_at - started,
            setup_done - created_at,
            probe_done - setup_done,
        )

    @staticmethod
    def _epoch_seconds(value) -> Optional[float]:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            number = float(value)
            return number / 1000.0 if number > 1e11 else number
        if hasattr(value, "timestamp"):
            return float(value.timestamp())
        return None

    @classmethod
    def acquire(cls, settings: Settings) -> "VercelSandboxBackend":
        """Return an idle sandbox of this instance, or create a new one."""
        while True:
            with _IDLE_LOCK:
                backend = _IDLE_POOL.pop() if _IDLE_POOL else None
            if backend is None:
                break
            if backend._revive():
                return backend
            try:
                backend._destroy()
            except Exception as exc:  # pragma: no cover - already expired
                logger.info("could not destroy an expired sandbox: %s", exc)
        return cls(settings)

    def _revive(self) -> bool:
        """Reuse check without extending the lease.

        A parked sandbox is reused only while enough of its creation-time
        budget is left, so a sandbox never outlives its original time limit
        and no lease accumulates across submissions.
        """
        if self._box is None:
            return False
        started = time.perf_counter()
        try:
            created = float(self._box.created_at or 0)
            limit = self._box.execution_time_limit
            limit_s = (
                limit.total_seconds()
                if hasattr(limit, "total_seconds")
                else float(limit or 0)
            )
            if created and limit_s:
                created_s = created / 1000.0 if created > 1e11 else created
                remaining = created_s + limit_s - time.time()
                if remaining < 90.0:
                    logger.info(
                        "idle sandbox has %.0fs left; creating a fresh one",
                        remaining,
                    )
                    return False
        except Exception:  # pragma: no cover - attribute shape may vary
            pass
        try:
            self._box.run_command(
                "sh", ["-c", "true"], capture_output=True, kill_after=10
            )
        except Exception as exc:  # pragma: no cover - lifecycle dependent
            logger.info("idle sandbox is gone: %s", exc)
            return False
        logger.info("sandbox reopen took %.2fs", time.perf_counter() - started)
        return True

    def _clean_workdirs(self) -> None:
        """Drop this submission's working directories before parking."""
        dirs = [box.workdir for box in self._boxes]
        self._boxes = []
        if not dirs or self._box is None:
            return
        try:
            self._box.run_command(
                "sh",
                ["-c", "rm -rf " + " ".join(shlex.quote(d) for d in dirs)],
                capture_output=True,
                kill_after=30,
            )
        except Exception as exc:  # pragma: no cover - best effort
            logger.warning("sandbox workdir cleanup failed: %s", exc)

    def _destroy(self) -> None:
        ctx, self._ctx = self._ctx, None
        box, self._box = self._box, None
        if ctx is None:
            return
        try:
            if box is not None and hasattr(box, "destroy"):
                # destroy() stops the sandbox and deletes it in one request;
                # the managed context's __exit__ would stop first (a second
                # round trip that doubles the teardown time).
                box.destroy(delete_orphan_snapshots=True)
            else:
                ctx.__exit__(None, None, None)
        except Exception as exc:  # pragma: no cover - network/SDK dependent
            raise JudgeCleanupError(f"failed to clean up sandbox: {exc}")

    def close(self) -> None:
        if self._ctx is None:
            return
        if self._box is not None and os.environ.get("VERCEL_SANDBOX_REUSE", "1") != "0":
            self._clean_workdirs()
            with _IDLE_LOCK:
                if len(_IDLE_POOL) < _IDLE_MAX and self._box is not None:
                    _IDLE_POOL.append(self)
                    return
        started = time.perf_counter()
        self._destroy()
        logger.info("sandbox close took %.2fs", time.perf_counter() - started)

    # -- boxes -------------------------------------------------------------

    def create_box(self) -> BoxHandle:
        box = BoxHandle(
            id=self._counter,
            workdir=posixpath.join(ROOT, f"box{self._counter}"),
            meta={"created": False},
        )
        self._counter += 1
        self._boxes.append(box)
        return box

    # -- compilation -------------------------------------------------------

    def _sandbox_compiler(self, language: Language) -> Optional[List[str]]:
        if language == Language.cpp:
            order = (("g++", []), ("clang++", []), ("c++", []), ("zig", ["c++"]))
        elif language == Language.c:
            order = (("gcc", []), ("clang", []), ("cc", []), ("zig", ["cc"]))
        elif language == Language.ocaml:
            order = (("ocamlopt", []),)
        else:
            return None
        for name, extra in order:
            path = self._found.get(name)
            if path:
                return [path, *extra]
        return None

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
        if self._box is None:
            raise CompilerUnavailableError("the sandbox is not running")

        box.workdir = box.workdir or posixpath.join(ROOT, f"box{box.id}")
        names: List[str] = []
        pending: Dict[str, str] = {}
        for src in source_files:
            path = posixpath.join(box.workdir, f"{base_name}_{src.filename}.{ext}")
            names.append(path)
            pending[path] = src.code

        if language == Language.py:
            if len(names) > 1:
                raise NotImplementedError("Python does not support non-batch tasks")
            if not self._python:
                raise CompilerUnavailableError("no Python interpreter in the sandbox")
            # Python has no compile step, so the source can travel with the
            # first run's manifest: one upload less per submission.
            box.meta["pending_files"] = pending
            box.meta["created"] = True
            return [self._python, names[0]]

        # Compiled languages: the sources, an optional header shim and the
        # compiler command travel in ONE sandbox command.  Previously this was
        # three round trips (mkdir, upload, compile) whose API latency alone
        # exceeded the time it takes g++ to compile a small program.
        compiler = self._sandbox_compiler(language)
        if compiler is None:
            raise CompilerUnavailableError(
                f"no compiler for {language.value!r} inside the sandbox; set "
                "VERCEL_SANDBOX_SNAPSHOT_ID or VERCEL_SANDBOX_IMAGE to an image "
                "that ships gcc/g++/ocamlopt"
            )

        executable = posixpath.join(box.workdir, "program")
        shim_dir = None
        shim: Optional[tuple] = None
        if language in (Language.c, Language.cpp) and commands.is_zig(compiler):
            shim = (
                posixpath.join(box.workdir, "include", "bits", "stdc++.h"),
                commands.BITS_STDCPP_SHIM,
            )
            shim_dir = posixpath.join(box.workdir, "include")

        argv = commands.compile_argv(language.value, compiler, names, executable, shim_dir)
        cache = posixpath.join(ROOT, "zig-cache")

        parts = ["set -e", "mkdir -p " + shlex.quote(box.workdir)]
        if shim is not None:
            parts.append("mkdir -p " + shlex.quote(posixpath.dirname(shim[0])))
            parts.append(_shell_write_b64(shim[0], shim[1]))
        for path, code in pending.items():
            parts.append(_shell_write_b64(path, code))
        parts.append("exec " + " ".join(shlex.quote(a) for a in argv))

        compile_started = time.perf_counter()
        try:
            proc = self._box.run_command(
                "sh",
                ["-c", "\n".join(parts)],
                env={
                    "HOME": box.workdir,
                    "TMPDIR": box.workdir,
                    "PATH": COMPILE_PATH,
                    "ZIG_GLOBAL_CACHE_DIR": cache,
                    "ZIG_LOCAL_CACHE_DIR": cache,
                },
                capture_output=True,
                kill_after=self.settings.compile_timeout,
            )
        except Exception as exc:
            raise CompilerUnavailableError(f"compiler could not run: {exc}")
        box.meta["created"] = True
        compile_done = time.perf_counter()
        logger.info(
            "sandbox compile took %.2fs (one command: write sources + compile)",
            compile_done - compile_started,
        )

        if proc.returncode != 0:
            stderr = (proc.stderr or b"").decode("utf-8", "replace")
            logger.error(
                "sandbox compilation failed (%s):\n%s", " ".join(argv), stderr[-4000:]
            )
            raise CompilationError(stderr[-4000:] or "compilation failed")
        return [executable]

    # -- execution ---------------------------------------------------------

    def run(
        self,
        box: BoxHandle,
        argv: List[str],
        stdin_text: str,
        time_limit: Optional[float] = None,
        memory_limit: Optional[int] = None,
    ) -> ExecutionResult:
        if self._box is None:
            return ExecutionResult(status="XX", message="the sandbox is not running")
        if not self._python:
            return ExecutionResult(status="XX", message="no Python interpreter in the sandbox")

        wall_limit = wall_limit_for(time_limit, self.settings)
        # The SDK's run_command(input=...) is unreliable here: the stdin write
        # can 404 after the process has started and is silently treated as
        # "process ended", so submissions saw an empty stdin.  Put the input
        # in a file inside the sandbox and let runner.py redirect from it.
        stdin_path = posixpath.join(box.workdir, "stdin.txt")
        pending = box.meta.pop("pending_files", None)
        if pending:
            self._box.fs.mkdir(box.workdir, recursive=True)
        with self._box.fs.batch() as files:
            for path, code in (pending or {}).items():
                files.write_text(path, code)
            files.write_text(stdin_path, stdin_text)
        spec = json.dumps(
            {
                "argv": list(argv),
                "cwd": box.workdir,
                "time_limit": time_limit,
                "memory_limit_mb": memory_limit,
                "wall_limit": wall_limit,
                "max_output": self.settings.max_output_bytes,
                "stdin_path": stdin_path,
            }
        )
        try:
            proc = self._box.run_command(
                self._python,
                [posixpath.join(ROOT, "runner.py")],
                cwd=box.workdir,
                env={"WYKOJ_RUN_SPEC": spec, "PATH": COMPILE_PATH},
                capture_output=True,
                kill_after=wall_limit + 15.0,
            )
        except Exception as exc:
            logger.error("sandbox execution failed: %s", exc)
            return ExecutionResult(status="XX", message=f"sandbox execution failed: {exc}")
        return parse_runner_result(proc.stdout or b"", proc.stderr or b"")

    def run_batch(
        self,
        box: BoxHandle,
        argv: List[str],
        inputs: List[str],
        time_limit: Optional[float] = None,
        memory_limit: Optional[int] = None,
        on_progress=None,
    ) -> List[ExecutionResult]:
        """Run the program for many inputs with one round trip per chunk.

        Each case still gets its own ``runner`` run inside the sandbox (same
        fork/exec and the same rlimits); only the per-case API round trip is
        removed, which is what dominates on small O(1) solutions.
        """
        wall_limit = wall_limit_for(time_limit, self.settings)
        chunks = list(self._chunk_inputs(inputs, wall_limit))
        if not chunks:
            return []
        if self._box is None:
            return [
                ExecutionResult(status="XX", message="the sandbox is not running")
                for _ in inputs
            ]
        if not self._python:
            return [
                ExecutionResult(status="XX", message="no Python interpreter in the sandbox")
                for _ in inputs
            ]

        pending = box.meta.pop("pending_files", None) or {}
        paths = [
            posixpath.join(box.workdir, f"batch-manifest-{i}.json")
            for i in range(len(chunks))
        ]
        errors: List[BaseException] = []

        def prepare(index: int) -> None:
            try:
                self._prepare_manifest(
                    box, argv, chunks[index], paths[index],
                    time_limit, memory_limit, wall_limit,
                    pending if index == 0 else {},
                )
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                errors.append(exc)

        prepare(0)
        results: List[ExecutionResult] = []
        offset = 0
        for index, chunk in enumerate(chunks):
            current = offset
            offset += len(chunk)

            def chunk_progress(done, _offset=current):
                if on_progress is not None:
                    on_progress(_offset + done)

            # The next manifest's JSON+gzip and upload run while this chunk's
            # command executes in the sandbox (a different machine).
            worker = None
            if index + 1 < len(chunks):
                worker = threading.Thread(
                    target=prepare, args=(index + 1,), name="batch-manifest", daemon=True
                )
                worker.start()

            results.extend(
                self._execute_chunk(
                    box, paths[index], chunk, wall_limit,
                    on_progress=chunk_progress if on_progress is not None else None,
                )
            )

            if worker is not None:
                worker.join()
                if errors:
                    raise errors.pop(0)
        return results

    @staticmethod
    def _chunk_inputs(inputs: List[str], wall_limit: float = 0.0):
        """Split inputs by payload bytes and by wall time per command.

        A chunk's kill_after is wall_limit per case, so the case count is
        capped by a ~210 s worst-case budget instead of a flat 64 (which
        split a 65-case wave into 64 + 1 commands).
        """
        per_case = max(1.0, float(wall_limit or 0.0))
        count_cap = min(256, max(8, int(210.0 / per_case)))
        chunk: List[str] = []
        size = 0
        for text in inputs:
            n = len(text)
            if chunk and (
                len(chunk) >= count_cap or size + n > BATCH_CHUNK_BYTES
            ):
                yield chunk
                chunk = []
                size = 0
            chunk.append(text)
            size += n
        if chunk:
            yield chunk

    def _prepare_manifest(
        self,
        box: BoxHandle,
        argv: List[str],
        inputs: List[str],
        path: str,
        time_limit: Optional[float],
        memory_limit: Optional[int],
        wall_limit: float,
        pending: Dict[str, str],
    ) -> None:
        """Build and upload one chunk's manifest (JSON header + gzip body)."""
        prep_started = time.perf_counter()
        encoded = [text.encode("utf-8") for text in inputs]
        body = b"".join(encoded)
        header = json.dumps(
            {
                "argv": list(argv),
                "cwd": box.workdir,
                "time_limit": time_limit,
                "memory_limit_mb": memory_limit,
                "wall_limit": wall_limit,
                "max_output": self.settings.max_output_bytes,
                "sizes": [len(part) for part in encoded],
                # Deferred Python source, written by batch_runner.
                "files": pending,
            }
        ).encode("utf-8")
        payload = header + b"\n" + body
        blob = gzip.compress(payload, compresslevel=1)
        prep_done = time.perf_counter()
        self._box.fs.write_bytes(path, blob)
        logger.info(
            "batch manifest: %d cases, %.1f MB -> %.1f MB compressed, "
            "prep %.2fs, upload %.2fs",
            len(inputs),
            len(payload) / 1048576,
            len(blob) / 1048576,
            prep_done - prep_started,
            time.perf_counter() - prep_done,
        )

    def _execute_chunk(
        self,
        box: BoxHandle,
        path: str,
        inputs: List[str],
        wall_limit: float,
        on_progress=None,
    ) -> List[ExecutionResult]:
        stdout_buf = io.BytesIO()
        stderr_sink = _ProgressStream(on_progress)
        command_started = time.perf_counter()
        try:
            self._box.run_command(
                self._python,
                [posixpath.join(ROOT, "batch_runner.py"), path],
                cwd=ROOT,
                env={"PATH": COMPILE_PATH},
                stdout=stdout_buf,
                stderr=stderr_sink,
                kill_after=wall_limit * len(inputs) + 30.0,
            )
        except Exception as exc:
            logger.error("sandbox batch execution failed: %s", exc)
            return [
                ExecutionResult(
                    status="XX", message=f"sandbox batch execution failed: {exc}"
                )
                for _ in inputs
            ]
        command_done = time.perf_counter()
        tail = stderr_sink.data()[-600:].decode("utf-8", "replace").strip()
        if "T " in tail:
            logger.info("batch sandbox marks: %s", tail.replace("\n", " | "))
        results = parse_runner_results(
            stdout_buf.getvalue(), stderr_sink.data(), expected=len(inputs)
        )
        logger.info(
            "batch chunk: %d cases, command %.2fs, parse %.2fs",
            len(inputs),
            command_done - command_started,
            time.perf_counter() - command_done,
        )
        return results

    # -- cleanup -----------------------------------------------------------

    def cleanup(self, box: BoxHandle) -> None:
        # Dropping the entire sandbox in close() is cheaper and safer than
        # running commands against a sandbox that may already be unhealthy.
        return
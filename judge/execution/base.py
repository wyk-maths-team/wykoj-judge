"""Common types for the execution backends."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

from ..language import Language
from ..models import SourceFile

# Execution statuses, matching isolate's metadata vocabulary where possible.
OK = "OK"  # exited with code 0
RE = "RE"  # non-zero exit code
SG = "SG"  # killed by a signal (runtime error)
TO = "TO"  # time limit exceeded
SK = "SK"  # skipped (unused by backends, kept for symmetry)
XX = "XX"  # internal error


class CompilationError(Exception):
    """The submission failed to compile (verdict CE)."""


class CompilerUnavailableError(Exception):
    """The environment cannot compile this language (verdict SE)."""


class JudgeCleanupError(Exception):
    """The sandbox could not be cleaned up (verdict SE)."""


@dataclass
class ExecutionResult:
    status: str = XX
    time: float = 0.0  # CPU seconds (wall seconds where CPU is unavailable)
    max_rss_kb: int = 0
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    message: str = ""


@dataclass
class BoxHandle:
    id: int
    workdir: Optional[str] = None
    meta: dict = field(default_factory=dict)


class Backend:
    """A per-submission sandbox provider.

    One backend instance is created for each submission; it must be usable as a
    context manager (`with make_backend(...) as backend:`).  `close()` is
    responsible for releasing every box created through `create_box()`.
    """

    name = "base"
    #: Backends that can run one program against many inputs in a single
    #: round trip override ``run_batch`` and set this to True.
    supports_batch = False

    def __enter__(self) -> "Backend":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def create_box(self) -> BoxHandle:
        raise NotImplementedError

    def prepare(
        self,
        box: BoxHandle,
        language: Language,
        base_name: str,
        source_files: List[SourceFile],
    ) -> List[str]:
        """Write source files and compile them.  Returns argv for `run`."""
        raise NotImplementedError

    def run(
        self,
        box: BoxHandle,
        argv: List[str],
        stdin_text: str,
        time_limit: Optional[float] = None,
        memory_limit: Optional[int] = None,
    ) -> ExecutionResult:
        raise NotImplementedError

    def run_batch(
        self,
        box: BoxHandle,
        argv: List[str],
        inputs: List[str],
        time_limit: Optional[float] = None,
        memory_limit: Optional[int] = None,
        on_progress=None,
    ) -> List[ExecutionResult]:
        """Run the same program once per input, in order.

        The default is a plain loop over :meth:`run`; backends with a
        batching primitive (the Vercel Sandbox) override it to pay their
        per-command round trip once per subtask instead of once per case.
        """
        results = []
        for index, text in enumerate(inputs, 1):
            results.append(self.run(box, argv, text, time_limit, memory_limit))
            if on_progress is not None:
                on_progress(index)
        return results

    def cleanup(self, box: BoxHandle) -> None:
        """Release resources of a single box (called best-effort)."""

    def close(self) -> None:
        """Release everything; may raise JudgeCleanupError."""

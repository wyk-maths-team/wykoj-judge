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

    def cleanup(self, box: BoxHandle) -> None:
        """Release resources of a single box (called best-effort)."""

    def close(self) -> None:
        """Release everything; may raise JudgeCleanupError."""

"""Backend selection."""

from __future__ import annotations

import os
import shutil
from typing import Optional

from ..settings import Settings, on_vercel
from .base import Backend

VALID_BACKENDS = ("auto", "isolate", "direct", "vercel-sandbox")


def detect_backend(settings: Settings) -> str:
    name = (settings.backend or "auto").lower()
    if name not in VALID_BACKENDS:
        raise ValueError(
            f"unknown JUDGE_BACKEND {settings.backend!r}; expected one of {VALID_BACKENDS}"
        )
    if name != "auto":
        return name
    # Native/Docker deployment: use isolate when it is actually usable.
    if shutil.which("isolate") and os.path.isdir("/var/local/lib/isolate"):
        return "isolate"
    # On Vercel, real isolation needs a configured sandbox image/snapshot.
    if on_vercel() and (
        settings.vercel_sandbox_snapshot_id or settings.vercel_sandbox_image
    ):
        return "vercel-sandbox"
    return "direct"


def make_backend(settings: Settings, slot: Optional[int] = None) -> Backend:
    name = detect_backend(settings)
    if name == "isolate":
        from .isolate import IsolateBackend

        return IsolateBackend(settings, slot=slot)
    if name == "vercel-sandbox":
        from .vercel_sandbox import VercelSandboxBackend

        return VercelSandboxBackend(settings)
    from .direct import DirectBackend

    return DirectBackend(settings)

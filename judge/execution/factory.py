"""Backend selection."""

from __future__ import annotations

import os
import shutil
from typing import Optional

from ..settings import Settings, on_vercel
from .base import Backend, CompilerUnavailableError

VALID_BACKENDS = ("auto", "isolate", "direct", "vercel-sandbox")

# ``direct`` runs submissions as ordinary children of the judge: same uid,
# same filesystem, same network.  Only an explicit opt-in accepts that risk on
# a deployed instance; set it to 1 only for trusted/demo setups.
ALLOW_UNSAFE_DIRECT_ENV = "JUDGE_ALLOW_UNSAFE_DIRECT"


def _allow_unsafe_direct() -> bool:
    return os.environ.get(ALLOW_UNSAFE_DIRECT_ENV) == "1"


def _direct_or_refuse() -> str:
    """Return ``direct`` only where it is acceptable, otherwise refuse.

    On Vercel a submission could read the judge's own environment
    (``SECRET_KEY``, ``GITHUB_TOKEN``) through ``/proc/<judge>/environ`` and
    the cached expected outputs under the work directory.  That is not a
    sandbox, so it must never be selected silently in production: fail with a
    system error until ``isolate`` / ``vercel-sandbox`` is configured, unless
    the operator explicitly accepts the exposure.
    """
    if on_vercel() and not _allow_unsafe_direct():
        raise CompilerUnavailableError(
            "refusing to run submissions with the unsandboxed 'direct' backend: "
            "configure JUDGE_BACKEND=vercel-sandbox with VERCEL_SANDBOX_IMAGE or "
            "VERCEL_SANDBOX_SNAPSHOT_ID (or set "
            f"{ALLOW_UNSAFE_DIRECT_ENV}=1 to accept that submissions can read "
            "the judge's environment and the expected outputs)"
        )
    return "direct"


def detect_backend(settings: Settings) -> str:
    name = (settings.backend or "auto").lower()
    if name not in VALID_BACKENDS:
        raise ValueError(
            f"unknown JUDGE_BACKEND {settings.backend!r}; expected one of {VALID_BACKENDS}"
        )
    if name == "direct":
        return _direct_or_refuse()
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
    return _direct_or_refuse()


def make_backend(settings: Settings, slot: Optional[int] = None) -> Backend:
    name = detect_backend(settings)
    if name == "isolate":
        from .isolate import IsolateBackend

        return IsolateBackend(settings, slot=slot)
    if name == "vercel-sandbox":
        from .vercel_sandbox import VercelSandboxBackend

        return VercelSandboxBackend.acquire(settings)
    from .direct import DirectBackend

    return DirectBackend(settings)

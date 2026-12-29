"""Best-effort hardening for hosts that run the ``direct`` backend.

``direct`` executes a submission as an ordinary child process of the judge:
same uid, same filesystem view, same network namespace.  Three things are
therefore reachable from inside a submission that must not be:

* the judge process' own environment (``/proc/<judge>/environ``), which holds
  ``SECRET_KEY`` and ``GITHUB_TOKEN``;
* the cached expected outputs under ``<work_dir>/test_cases_cache``;
* any file the judge's user can read.

This module holds the mitigations a plain process can apply by itself:

* ``lock_down_process`` marks the judge process non-dumpable, so a same-uid
  child can no longer open ``/proc/<judge>/environ`` or ``/proc/<judge>/mem``;
* ``sandbox_user`` reports the unprivileged account a root judge should run
  submissions as (``nobody``, override with ``WYKOJ_JUDGE_SANDBOX_USER``) so
  callers can drop privileges — see ``runner.py`` and ``DirectBackend``.

Neither of these turns ``direct`` into a sandbox.  They close the cheapest
paths to the judge's secrets; real isolation is ``isolate`` or
``vercel-sandbox``.  ``factory.detect_backend`` refuses to fall back to
``direct`` in production (Vercel) unless ``JUDGE_ALLOW_UNSAFE_DIRECT=1``
explicitly accepts the risk.
"""

from __future__ import annotations

import logging
import os
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

# from <linux/prctl.h>; the only prctl option this module needs.
_PR_SET_DUMPABLE = 4

SANDBOX_USER_ENV = "WYKOJ_JUDGE_SANDBOX_USER"
DEFAULT_SANDBOX_USER = "nobody"


def lock_down_process() -> bool:
    """Make this process non-dumpable (POSIX).

    A non-root child with the same uid then gets EPERM when it opens
    ``/proc/<judge pid>/environ``, which is how a submission read SECRET_KEY
    and GITHUB_TOKEN from the judge on the ``direct`` backend.  Returns True
    when
    the flag was set.
    """
    if os.name != "posix":
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            logger.warning(
                "could not make the judge process non-dumpable (prctl errno %s)",
                ctypes.get_errno(),
            )
            return False
        return True
    except Exception as exc:  # pragma: no cover - platform dependent
        logger.warning("could not make the judge process non-dumpable: %s", exc)
        return False


def sandbox_user() -> Optional[Tuple[int, int]]:
    """(uid, gid) to run submissions as when the judge is root, else None.

    Dropping to an unprivileged account is what keeps a submission away from
    /proc/<judge>/environ (different uid), the expected-output cache and every
    other file owned by root.  Without root there is nothing to drop.
    """
    if os.name != "posix":
        return None
    try:
        if os.geteuid() != 0:
            return None
    except AttributeError:  # pragma: no cover - non-POSIX
        return None
    name = os.environ.get(SANDBOX_USER_ENV) or DEFAULT_SANDBOX_USER
    try:
        import pwd

        entry = pwd.getpwnam(name)
    except (ImportError, KeyError):
        logger.warning(
            "sandbox user %r does not exist; submissions keep the judge's uid",
            name,
        )
        return None
    if entry.pw_uid == 0:
        logger.warning("sandbox user %r is root; refusing to use it", name)
        return None
    return entry.pw_uid, entry.pw_gid


def grant_sandbox_user(path: str) -> None:
    """Hand ``path`` to the sandbox user so it can write there (no-op unless root)."""
    ids = sandbox_user()
    if ids is None:
        return
    try:
        os.chown(path, ids[0], ids[1])
    except OSError as exc:
        logger.warning("could not chown %s for the sandbox user: %s", path, exc)


def grant_sandbox_user_tree(path: str) -> None:
    """Like :func:`grant_sandbox_user`, recursively (used for compiler caches)."""
    ids = sandbox_user()
    if ids is None or not os.path.isdir(path):
        return
    for root, dirs, files in os.walk(path):
        for name in [root, *(os.path.join(root, d) for d in dirs)]:
            try:
                os.chown(name, ids[0], ids[1])
            except OSError:
                pass
        for name in files:
            try:
                os.chown(os.path.join(root, name), ids[0], ids[1])
            except OSError:
                pass


def relax_traverse(path: str, mode: int = 0o711) -> None:
    """Let the sandbox user traverse ``path`` without being able to list it."""
    if os.name != "posix":
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:
        logger.warning("could not chmod %s to %o: %s", path, mode, exc)

"""Locate and (when needed) fetch test cases.

On a normal self-hosted deployment test cases live in the repository
(``test_cases/`` submodule) and are updated with ``git pull``.  Serverless
deployments have a read-only filesystem and no git metadata, so the judge can
instead download a tarball of the test cases repository from the GitHub API
into a writable cache (``/tmp``) and refresh it when it goes stale.
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import tarfile
import threading
import time
import urllib.parse
from pathlib import PurePosixPath
from typing import Optional

import requests

from .settings import REPO_ROOT, Settings, get_settings

logger = logging.getLogger(__name__)

MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024  # refusal threshold while extracting
KEEP_OLD_REVISIONS_SECONDS = 600


class TestCasesNotFound(Exception):
    """The requested task has no usable test cases."""


class TestCaseSyncError(Exception):
    """Test cases could not be fetched from the configured source."""


def valid_task_id(task_id: str) -> bool:
    if not task_id or task_id in (".", "..") or task_id.startswith("."):
        return False
    if "/" in task_id or "\\" in task_id or "\x00" in task_id:
        return False
    return True


def _parse_github_repo(url: str):
    u = (url or "").strip().rstrip("/")
    if not u:
        raise TestCaseSyncError("TEST_CASES_GITHUB is empty")
    if u.startswith("git@github.com:"):
        u = "https://github.com/" + u[len("git@github.com:"):]
    elif u.startswith("ssh://git@github.com/"):
        u = "https://github.com/" + u[len("ssh://git@github.com/"):]
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if u.startswith(prefix):
            path = u[len(prefix):]
            break
    else:
        raise TestCaseSyncError(f"TEST_CASES_GITHUB is not a GitHub URL: {url}")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        raise TestCaseSyncError(
            f"TEST_CASES_GITHUB must look like https://github.com/<owner>/<repo>: {url}"
        )
    return parts[0], parts[1]


class _IterStream(io.RawIOBase):
    """File-like adapter over requests' streaming iterator."""

    def __init__(self, iterator):
        self._iterator = iterator
        self._buffer = b""

    def readable(self) -> bool:  # pragma: no cover - trivial
        return True

    def readinto(self, b):
        while not self._buffer:
            try:
                self._buffer = next(self._iterator)
            except StopIteration:
                return 0
        n = min(len(b), len(self._buffer))
        b[:n] = self._buffer[:n]
        self._buffer = self._buffer[n:]
        return n


class TestCaseStore:
    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._lock = threading.Lock()
        self._active_dir: Optional[str] = None
        self._last_sync = 0.0
        self._cache_root = os.path.join(
            self.settings.work_directory(), "test_cases_cache"
        )
        self._local_dir = self.settings.test_cases_dir or str(
            REPO_ROOT / "test_cases"
        )

    # -- discovery ---------------------------------------------------------

    @staticmethod
    def _has_task_dirs(path: str) -> bool:
        try:
            return any(
                valid_task_id(name) and os.path.isdir(os.path.join(path, name))
                for name in os.listdir(path)
            )
        except OSError:
            return False

    def _prefer_local(self) -> bool:
        return self._has_task_dirs(self._local_dir)

    def _fresh(self) -> bool:
        if not self._active_dir or not os.path.isdir(self._active_dir):
            return False
        ttl = int(self.settings.test_cases_refresh_seconds or 0)
        if ttl <= 0:
            return True
        return (time.time() - self._last_sync) < ttl

    def base_dir(self) -> str:
        if self._prefer_local():
            return self._local_dir
        if not self.settings.test_cases_github:
            return self._local_dir
        if self._fresh():
            return self._active_dir  # type: ignore[return-value]
        with self._lock:
            if self._fresh():
                return self._active_dir  # type: ignore[return-value]
            try:
                self._active_dir = self._sync_locked()
            except Exception as exc:
                logger.error("could not sync test cases from GitHub: %s", exc)
                if self._active_dir and os.path.isdir(self._active_dir):
                    return self._active_dir
                raise TestCaseSyncError(str(exc)) from exc
            return self._active_dir

    def task_dir(self, task_id: str) -> str:
        if not valid_task_id(task_id):
            raise TestCasesNotFound(f"invalid task id: {task_id!r}")
        base = self.base_dir()
        path = os.path.join(base, task_id)
        if not os.path.isdir(path):
            raise TestCasesNotFound(
                f"test cases for task {task_id!r} not found in {base}"
            )
        return path

    # -- updating ----------------------------------------------------------

    def pull(self) -> bool:
        """Force-refresh the test cases.  Used by /pull_test_cases."""
        if self._prefer_local():
            logger.info(
                "test cases are served from the local checkout; nothing to pull"
            )
            return True
        if not self.settings.test_cases_github:
            logger.warning("no test case source configured")
            return False
        with self._lock:
            try:
                self._active_dir = self._sync_locked()
                return True
            except Exception as exc:
                logger.error("failed to pull test cases: %s", exc)
                return False

    def _sync_locked(self) -> str:
        owner, repo = _parse_github_repo(self.settings.test_cases_github or "")
        ref = (self.settings.test_cases_ref or "").strip().strip("/")
        url = f"https://api.github.com/repos/{owner}/{repo}/tarball"
        if ref:
            url += "/" + urllib.parse.quote(ref, safe="")

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "wykoj-judge",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.settings.github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token}"

        os.makedirs(self._cache_root, exist_ok=True)
        rev = os.path.join(self._cache_root, f"rev-{int(time.time() * 1000)}")
        os.makedirs(rev, exist_ok=True)
        rev_abs = os.path.abspath(rev) + os.sep
        total = 0
        extracted = 0

        logger.info("[GitHub] downloading test cases from %s", self.settings.test_cases_github)
        try:
            with requests.get(
                url, headers=headers, stream=True, timeout=(10, 120)
            ) as resp:
                if resp.status_code != 200:
                    body = b""
                    try:
                        body = next(resp.iter_content(256), b"") or b""
                    except Exception:
                        pass
                    raise TestCaseSyncError(
                        f"GitHub API returned HTTP {resp.status_code}: {body[:200]!r}"
                    )
                stream = _IterStream(resp.iter_content(64 * 1024))
                try:
                    archive = tarfile.open(fileobj=stream, mode="r|gz")
                except tarfile.TarError as exc:
                    raise TestCaseSyncError(f"invalid test case archive: {exc}") from exc
                with archive:
                    for member in archive:
                        if not member.isfile():
                            continue
                        parts = [
                            p
                            for p in PurePosixPath(member.name).parts
                            if p not in ("", ".", "/")
                        ]
                        if len(parts) < 2:
                            continue
                        rel = parts[1:]  # drop "<repo>-<sha>" top-level folder
                        if any(p == ".." for p in rel):
                            continue
                        total += member.size
                        if total > MAX_ARCHIVE_BYTES:
                            raise TestCaseSyncError("test case archive is too large")
                        target = os.path.join(rev, *rel)
                        if not os.path.abspath(target).startswith(rev_abs):
                            continue
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        src = archive.extractfile(member)
                        if src is None:
                            continue
                        with open(target, "wb") as out:
                            shutil.copyfileobj(src, out)
                        extracted += 1
        except requests.RequestException as exc:
            shutil.rmtree(rev, ignore_errors=True)
            raise TestCaseSyncError(f"could not download test cases: {exc}") from exc
        except Exception:
            shutil.rmtree(rev, ignore_errors=True)
            raise

        if not self._has_task_dirs(rev):
            shutil.rmtree(rev, ignore_errors=True)
            raise TestCaseSyncError("the test case archive contains no task directories")

        self._last_sync = time.time()
        self._cleanup_old(self._active_dir)
        logger.info("[GitHub] synced %d test case files", extracted)
        return rev

    def _cleanup_old(self, keep: Optional[str]) -> None:
        try:
            now = time.time()
            for name in os.listdir(self._cache_root):
                path = os.path.join(self._cache_root, name)
                if path == keep or not os.path.isdir(path):
                    continue
                try:
                    if now - os.path.getmtime(path) > KEEP_OLD_REVISIONS_SECONDS:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    pass
        except OSError:
            pass

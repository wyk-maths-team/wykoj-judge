"""Locate and fetch test cases.

Native/Docker deployments read ``test_cases/<task_id>/`` from disk (the git
submodule).  Serverless deployments have a read-only filesystem and no
checkout, and the test-cases repository can be several gigabytes, so files are
fetched per task from the GitHub API on demand and cached under the OS temp
directory.  Only files that are actually needed are downloaded: a directory
listing first, then each input/output file lazily.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Iterable, Optional, Set, Tuple

import requests

from .settings import REPO_ROOT, Settings, get_settings

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
LISTING_FILE = "_listing.json"
MAX_FILE_BYTES = 256 * 1024 * 1024  # sanity cap for one test-case file

_generation = 0
_generation_lock = threading.Lock()


class TestCasesNotFound(Exception):
    """The requested task has no usable test cases."""


class TestCaseSyncError(Exception):
    """Test cases could not be fetched from the configured source."""


def invalidate_caches() -> None:
    """Force directory listings to be re-fetched on the next access."""
    global _generation
    with _generation_lock:
        _generation += 1


def valid_task_id(task_id: str) -> bool:
    if not task_id or task_id in (".", "..") or task_id.startswith("."):
        return False
    if "/" in task_id or "\\" in task_id or "\x00" in task_id:
        return False
    return True


def _ensure_private_dir(path: str) -> None:
    """Create the cache directory and keep it out of reach of other users.

    The cache holds expected outputs (the answer key).  A submission on the
    ``direct`` backend runs as the sandbox user when the judge is root, so a
    private directory is what stops it from reading the answers.  ``path`` has
    the shape ``<work>/test_cases_cache/<owner>__<repo>/<task_id>``.
    """
    os.makedirs(path, exist_ok=True)
    if os.name != "posix":
        return
    parent = os.path.dirname
    for candidate in (path, parent(path), parent(parent(path))):
        try:
            os.chmod(candidate, 0o700)
        except OSError:
            pass


def _parse_github_repo(url: str) -> Tuple[str, str]:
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


class TestCaseStore:
    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._lock = threading.Lock()
        self._file_locks: Dict[str, threading.Lock] = {}
        self._local_dir = self.settings.test_cases_dir or str(REPO_ROOT / "test_cases")

    # -- helpers -----------------------------------------------------------

    def _repo(self) -> Optional[Tuple[str, str]]:
        if not self.settings.test_cases_github:
            return None
        return _parse_github_repo(self.settings.test_cases_github)

    def _headers(self, accept: str) -> dict:
        headers = {
            "Accept": accept,
            "User-Agent": "wykoj-judge",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.settings.github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token}"
        return headers

    def _local_task_dir(self, task_id: str) -> Optional[str]:
        if not valid_task_id(task_id):
            return None
        path = os.path.join(self._local_dir, task_id)
        return path if os.path.isdir(path) else None

    def _cache_task_dir(self, task_id: str, owner: str, repo: str) -> str:
        base = os.path.join(
            self.settings.work_directory(), "test_cases_cache", f"{owner}__{repo}"
        )
        return os.path.join(base, task_id)

    def _meta_path(self, task_id: str, owner: str, repo: str) -> str:
        return os.path.join(self._cache_task_dir(task_id, owner, repo), LISTING_FILE)

    @staticmethod
    def _read_meta(path: str) -> Optional[dict]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_meta(path: str, meta: dict) -> None:
        _ensure_private_dir(os.path.dirname(path))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(tmp, path)

    def _file_lock(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._file_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._file_locks[key] = lock
            return lock

    # -- GitHub listing ----------------------------------------------------

    def _listing(self, task_id: str) -> Optional[dict]:
        """Directory listing of a task on GitHub, cached to the work directory.

        Returns None when the task directory does not exist in the repository.
        """
        repo = self._repo()
        if repo is None:
            return None
        owner, repo_name = repo
        meta_path = self._meta_path(task_id, owner, repo_name)
        ttl = int(self.settings.test_cases_refresh_seconds or 0)
        ref = self.settings.test_cases_ref or ""

        with self._lock:
            meta = self._read_meta(meta_path)
            now = time.time()
            if (
                meta is not None
                and meta.get("generation") == _generation
                and meta.get("ref") == ref
                and (ttl <= 0 or now - float(meta.get("fetched_at", 0)) < ttl)
            ):
                return meta

            url = f"{GITHUB_API}/repos/{owner}/{repo_name}/contents/{task_id}"
            params = {"ref": ref} if ref else None
            try:
                response = requests.get(
                    url,
                    headers=self._headers("application/vnd.github+json"),
                    params=params,
                    timeout=(10, 60),
                )
            except requests.RequestException as exc:
                raise TestCaseSyncError(f"could not list {task_id}: {exc}") from exc
            if response.status_code == 404:
                return None
            if response.status_code != 200:
                raise TestCaseSyncError(
                    f"GitHub API returned HTTP {response.status_code} listing {task_id}"
                )
            try:
                entries = response.json()
            except ValueError as exc:
                raise TestCaseSyncError(f"invalid listing for {task_id}: {exc}") from exc
            if not isinstance(entries, list):
                return None

            files = {}
            dirs = []
            for entry in entries:
                if entry.get("type") == "file":
                    files[entry["name"]] = {
                        "sha": entry.get("sha"),
                        "size": entry.get("size"),
                        "url": entry.get("download_url"),
                    }
                elif entry.get("type") == "dir":
                    dirs.append(entry.get("name"))
            meta = {
                "fetched_at": now,
                "ref": ref,
                "generation": _generation,
                "files": files,
                "dirs": dirs,
            }
            self._write_meta(meta_path, meta)
            return meta

    # -- public API --------------------------------------------------------

    def list_files(self, task_id: str) -> Set[str]:
        if not valid_task_id(task_id):
            raise TestCasesNotFound(f"invalid task id: {task_id!r}")
        local = self._local_task_dir(task_id)
        if local is not None:
            try:
                return {
                    name
                    for name in os.listdir(local)
                    if os.path.isfile(os.path.join(local, name))
                }
            except OSError as exc:
                raise TestCasesNotFound(f"cannot list test cases of {task_id!r}: {exc}")
        if not self.settings.test_cases_github:
            raise TestCasesNotFound(
                f"test cases for task {task_id!r} not found in {self._local_dir}"
            )
        meta = self._listing(task_id)
        if meta is None:
            raise TestCasesNotFound(f"test cases for task {task_id!r} not found in GitHub")
        return set(meta.get("files", {}).keys())

    def read_file(self, task_id: str, name: str) -> str:
        if not valid_task_id(task_id) or not name or name in (".", ".."):
            raise TestCasesNotFound(f"invalid test case path: {task_id!r}/{name!r}")
        if "/" in name or "\\" in name:
            raise TestCasesNotFound(f"invalid test case path: {task_id!r}/{name!r}")

        local = self._local_task_dir(task_id)
        if local is not None:
            path = os.path.join(local, name)
            if not os.path.isfile(path):
                raise TestCasesNotFound(f"{task_id}/{name} not found")
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read()

        return self._remote_read(task_id, name)

    def _remote_read(self, task_id: str, name: str) -> str:
        repo = self._repo()
        if repo is None:
            raise TestCasesNotFound(f"test cases for task {task_id!r} not found")
        owner, repo_name = repo
        meta = self._listing(task_id)
        if meta is None:
            raise TestCasesNotFound(f"test cases for task {task_id!r} not found in GitHub")
        entry = meta.get("files", {}).get(name)
        if not entry:
            raise TestCasesNotFound(f"{task_id}/{name} not found")
        size = entry.get("size")
        if isinstance(size, int) and size > MAX_FILE_BYTES:
            raise TestCaseSyncError(f"{task_id}/{name} is too large ({size} bytes)")

        task_cache = self._cache_task_dir(task_id, owner, repo_name)
        path = os.path.join(task_cache, name)
        sha = str(entry.get("sha") or "")
        sha_path = path + ".sha"

        with self._file_lock(f"{task_id}/{name}"):
            if os.path.isfile(path) and sha:
                try:
                    with open(sha_path, "r", encoding="utf-8") as f:
                        recorded = f.read().strip()
                except OSError:
                    recorded = None
                if recorded == sha:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        return f.read()

            url = entry.get("url")
            if not url:
                raise TestCasesNotFound(f"{task_id}/{name} has no download URL")
            try:
                response = requests.get(
                    url, headers=self._headers("*/*"), timeout=(10, 120)
                )
            except requests.RequestException as exc:
                raise TestCaseSyncError(f"could not download {task_id}/{name}: {exc}") from exc
            if response.status_code != 200:
                raise TestCaseSyncError(
                    f"GitHub returned HTTP {response.status_code} for {task_id}/{name}"
                )
            data = response.content
            _ensure_private_dir(task_cache)
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            if sha:
                with open(sha_path, "w", encoding="utf-8") as f:
                    f.write(sha)
            return data.decode("utf-8", "replace")

    def prefetch(
        self,
        task_id: str,
        names: Iterable[str],
        workers: int = 24,
        max_bytes: int = 200 * 1024 * 1024,
    ) -> int:
        """Download the given test-case files in parallel (remote mode only)."""
        if self._repo() is None or self._local_task_dir(task_id) is not None:
            return 0
        meta = self._listing(task_id)
        if meta is None:
            return 0
        files = meta.get("files", {})
        wanted = []
        total = 0
        for name in names:
            entry = files.get(name)
            if not entry:
                continue
            wanted.append(name)
            size = entry.get("size")
            if isinstance(size, (int, float)):
                total += int(size)
        if not wanted:
            return 0
        if total > max_bytes:
            logger.info(
                "prefetch skipped for %s: %.1f MB exceeds the %d MB limit",
                task_id,
                total / 1048576,
                max_bytes // 1048576,
            )
            return 0

        started = time.time()

        def _one(file_name: str):
            try:
                self.read_file(task_id, file_name)
                return None
            except Exception as exc:  # pragma: no cover - network dependent
                return f"{file_name}: {exc}"

        failures = []
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(wanted)))) as pool:
            for error in pool.map(_one, wanted):
                if error:
                    failures.append(error)
        logger.info(
            "prefetched %d/%d test-case files for %s in %.2fs (%.1f MB)",
            len(wanted) - len(failures),
            len(wanted),
            task_id,
            time.time() - started,
            total / 1048576,
        )
        if failures:
            logger.warning("prefetch failures for %s: %s", task_id, "; ".join(failures[:5]))
        return len(wanted) - len(failures)

    def pull(self) -> bool:
        """Invalidate cached listings; used by /pull_test_cases."""
        invalidate_caches()
        if self._repo() is None:
            logger.info("test cases are served from the local checkout; nothing to pull")
        return True

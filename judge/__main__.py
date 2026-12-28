"""Native entry point: HTTP server plus a pool of judging worker processes."""

from __future__ import annotations

import logging
import multiprocessing
import os

import uvicorn

from .common import pending_shutdown
from .judge_manager import JudgeManager
from .server import create_app
from .settings import load_settings, set_settings

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> None:
    settings = load_settings()
    if settings.mode == "auto":
        settings.mode = "queue"
    set_settings(settings)

    os.makedirs(settings.work_directory(), exist_ok=True)
    app = create_app(settings)

    processes = []
    if settings.effective_mode() == "queue":
        # Created here (not as a JudgeManager class attribute) and passed
        # explicitly to each worker process so it works with both the
        # "fork" (Linux) and "spawn" (macOS) start methods.
        JudgeManager.judge_queue = multiprocessing.JoinableQueue()
        for i in range(max(1, settings.max_processes)):
            process = multiprocessing.Process(
                target=JudgeManager.judge_worker,
                args=(i, JudgeManager.judge_queue),
            )
            process.start()
            processes.append(process)

    log_conf = os.path.join(REPO_ROOT, "log_conf.yml")
    try:
        uvicorn.run(
            app,
            port=settings.port,
            host="0.0.0.0",
            log_config=log_conf if os.path.isfile(log_conf) else None,
        )
    finally:
        pending_shutdown.set()
        logger = logging.getLogger(__name__)
        logger.info("Waiting for all queued submissions to finish judging")
        for process in processes:
            process.join()


if __name__ == "__main__":
    main()

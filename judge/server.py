"""FastAPI application: the HTTP surface the wykoj frontend talks to."""

from __future__ import annotations

import hmac
import logging
import os
from typing import Optional

from fastapi import FastAPI, Header

from . import __version__
from .execution import detect_backend
from .execution.hardening import lock_down_process
from .judge import handle_submission
from .judge_manager import JudgeManager
from .models import JudgeRequest
from .settings import Settings, get_settings, on_vercel, set_settings
from .test_cases import TestCaseStore

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    level = getattr(
        logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO
    )
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    if settings is None:
        settings = get_settings()
    set_settings(settings)
    configure_logging()
    # A submission runs as a child of this process on the direct backend; a
    # non-dumpable process keeps /proc/<judge>/environ (SECRET_KEY, GITHUB_TOKEN)
    # out of reach for same-uid children.  No-op on non-POSIX platforms.
    lock_down_process()

    app = FastAPI(title="WYKOJ Judge", version=__version__)
    app.state.settings = settings
    store = TestCaseStore(settings)
    app.state.store = store

    if not settings.secret_key:
        logger.error("SECRET_KEY is not configured; /judge will reject every request")
    if on_vercel() and not os.environ.get("FRONTEND_URL"):
        logger.warning(
            "FRONTEND_URL is not set; judging results cannot be reported to the frontend"
        )

    def authorized(token: Optional[str]) -> bool:
        key = settings.secret_key
        if not key or not token:
            return False
        return hmac.compare_digest(str(token), key)

    @app.get("/")
    def index():
        try:
            backend_name = detect_backend(settings)
        except Exception:
            backend_name = settings.backend
        return {
            "service": "wykoj-judge",
            "version": __version__,
            "success": True,
            "mode": settings.effective_mode(),
            "backend": backend_name,
        }

    @app.get("/ping")
    def ping():
        # The frontend polls this without a token and treats success=True as
        # "judge online".  Report False when the shared secret is missing.
        return {"success": bool(settings.secret_key)}

    @app.post("/pull_test_cases")
    def pull_test_cases(
        x_auth_token: Optional[str] = Header(default=None, alias="X-Auth-Token"),
    ):
        if not authorized(x_auth_token):
            return {"success": False}
        return {"success": store.pull()}

    @app.post("/judge")
    def judge_solution(
        judge_request: JudgeRequest,
        x_auth_token: Optional[str] = Header(default=None, alias="X-Auth-Token"),
    ):
        if not authorized(x_auth_token):
            return {"success": False}

        if settings.effective_mode() == "queue" and JudgeManager.judge_queue is not None:
            JudgeManager.judge_queue.put(judge_request)
            return {"success": True}

        # Inline mode (Vercel / serverless): judge synchronously so the work
        # completes inside this invocation and the verdict gets reported back.
        return handle_submission(judge_request, settings, store=store)

    return app


# ASGI application for `uvicorn app:app`, `vercel dev` and Vercel Functions.
app = create_app()

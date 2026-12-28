"""Per-submission orchestration (queue workers and the inline/serverless path)."""

from __future__ import annotations

import logging
import time
from typing import List, Optional, Union

from .engine import evaluate
from .execution import make_backend
from .models import JudgeRequest, TestCaseResult
from .reporting import report_outcome, summarize
from .settings import Settings, get_settings
from .test_cases import TestCaseStore
from .verdict import Verdict

logger = logging.getLogger(__name__)

_worker_store: Optional[TestCaseStore] = None


def _default_store(settings: Settings) -> TestCaseStore:
    global _worker_store
    if _worker_store is None or _worker_store.settings is not settings:
        _worker_store = TestCaseStore(settings)
    return _worker_store


def run_submission(
    judge_request: JudgeRequest,
    settings: Optional[Settings] = None,
    slot: Optional[int] = None,
    deadline: Optional[float] = None,
    store: Optional[TestCaseStore] = None,
) -> Union[Verdict, List[TestCaseResult]]:
    """Judge one submission, returning a Verdict or per-test results.

    Never raises: any infrastructure problem becomes Verdict.SE so that the
    frontend always receives a final verdict.
    """
    settings = settings or get_settings()
    if deadline is None:
        deadline = time.monotonic() + settings.max_job_seconds
    outcome: Union[Verdict, List[TestCaseResult]] = Verdict.SE
    try:
        backend = make_backend(settings, slot=slot)
        with backend:
            outcome = evaluate(
                judge_request,
                backend,
                settings,
                deadline=deadline,
                store=store or _default_store(settings),
            )
    except Exception:
        logger.exception(
            "unexpected error while judging submission %s",
            judge_request.submission.id,
        )
        outcome = Verdict.SE
    return outcome


def judge(judge_request: JudgeRequest, process_id: int) -> None:
    """Queue-worker entry point: judge and report one submission."""
    settings = get_settings()
    outcome = run_submission(judge_request, settings, slot=process_id)
    if not report_outcome(judge_request, outcome, settings):
        logger.error(
            "process %s: could not report submission %s",
            process_id,
            judge_request.submission.id,
        )


def handle_submission(
    judge_request: JudgeRequest,
    settings: Settings,
    store: Optional[TestCaseStore] = None,
) -> dict:
    """Inline (serverless) entry point: judge and report before returning."""
    outcome = run_submission(judge_request, settings, slot=None, store=store)
    reported = report_outcome(judge_request, outcome, settings)
    return {"success": reported, **summarize(outcome)}

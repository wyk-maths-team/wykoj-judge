"""Per-submission orchestration (queue workers and the inline/serverless path)."""

from __future__ import annotations

import logging
import time
from typing import List, Optional, Union

from .engine import evaluate, start_prefetch
from .execution import make_backend
from .models import JudgeRequest, TestCaseResult
from .reporting import make_session, report_outcome, report_progress, summarize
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
    on_outcome=None,
) -> Union[Verdict, List[TestCaseResult]]:
    """Judge one submission, returning a Verdict or per-test results.

    Never raises: any infrastructure problem becomes Verdict.SE so that the
    frontend always receives a final verdict.  ``on_outcome`` is called with
    the verdict before the execution backend is torn down, so the report does
    not wait for the sandbox destroy.
    """
    settings = settings or get_settings()
    if deadline is None:
        deadline = time.monotonic() + settings.max_job_seconds
    outcome: Union[Verdict, List[TestCaseResult]] = Verdict.SE
    progress_state = {"session": None, "last_sent": 0.0, "last_done": -1}

    def on_progress(done: int, total) -> None:
        now = time.monotonic()
        final = total is not None and done >= total
        if done == progress_state["last_done"] and done != 0:
            return
        if not final and done != 0 and now - progress_state["last_sent"] < 0.15:
            return
        progress_state["last_done"] = done
        progress_state["last_sent"] = now
        if progress_state["session"] is None:
            progress_state["session"] = make_session(settings.secret_key)
        report_progress(
            judge_request, done, total, settings, session=progress_state["session"]
        )

    store = store or _default_store(settings)
    backend = None
    try:
        # The test-case downloads are latency-bound; start them before the
        # execution backend so they overlap with sandbox creation and compile.
        prefetch = start_prefetch(judge_request, store)
        backend = make_backend(settings, slot=slot)
        outcome = evaluate(
            judge_request,
            backend,
            settings,
            deadline=deadline,
            store=store,
            on_progress=on_progress,
            prefetch=prefetch,
        )
    except Exception:
        logger.exception(
            "unexpected error while judging submission %s",
            judge_request.submission.id,
        )
        outcome = Verdict.SE
    finally:
        # Report first: the verdict should not wait for the sandbox destroy.
        if on_outcome is not None:
            try:
                on_outcome(outcome)
            except Exception:
                logger.exception(
                    "could not report submission %s",
                    judge_request.submission.id,
                )
        if backend is not None:
            try:
                backend.close()
            except Exception:
                logger.exception(
                    "could not close the judging backend for submission %s",
                    judge_request.submission.id,
                )
        if progress_state["session"] is not None:
            progress_state["session"].close()
    return outcome


def judge(judge_request: JudgeRequest, process_id: int) -> None:
    """Queue-worker entry point: judge and report one submission."""
    settings = get_settings()
    state = {}

    def report(outcome) -> None:
        state["reported"] = report_outcome(judge_request, outcome, settings)

    run_submission(judge_request, settings, slot=process_id, on_outcome=report)
    if not state.get("reported"):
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
    state = {}

    def report(outcome) -> None:
        state["reported"] = report_outcome(judge_request, outcome, settings)

    outcome = run_submission(
        judge_request, settings, slot=None, store=store, on_outcome=report
    )
    reported = bool(state.get("reported"))
    return {"success": reported, **summarize(outcome)}

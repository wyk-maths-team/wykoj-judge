"""Sending results back to the wykoj frontend."""

from __future__ import annotations

import logging
from typing import List, Optional, Union

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .models import JudgeRequest, TestCaseResult
from .settings import Settings
from .verdict import Verdict

logger = logging.getLogger(__name__)


def make_session(secret_key: Optional[str]) -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=2,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    if secret_key:
        session.headers["X-Auth-Token"] = secret_key
    return session


def build_report_payload(outcome: Union[Verdict, List[TestCaseResult]]) -> dict:
    if isinstance(outcome, Verdict):
        return {"verdict": outcome.value}
    return {"test_case_results": [r.to_dict() for r in outcome]}


def overall_verdict(outcome: Union[Verdict, List[TestCaseResult]]) -> str:
    if isinstance(outcome, Verdict):
        return outcome.value
    overall = Verdict.AC
    for result in outcome:
        if (
            overall == Verdict.AC
            and result.verdict != Verdict.AC
            or overall == Verdict.PS
            and result.verdict not in (Verdict.AC, Verdict.PS)
        ):
            overall = result.verdict
    return overall.value if isinstance(overall, Verdict) else str(overall)


def summarize(outcome: Union[Verdict, List[TestCaseResult]]) -> dict:
    if isinstance(outcome, Verdict):
        return {"verdict": outcome.value, "test_case_results": None}
    return {
        "verdict": overall_verdict(outcome),
        "test_case_results": [r.to_dict() for r in outcome],
    }


def report_outcome(
    judge_request: JudgeRequest,
    outcome: Union[Verdict, List[TestCaseResult]],
    settings: Settings,
    session: Optional[requests.Session] = None,
) -> bool:
    """POST the judging result to the frontend.  Returns True on success."""
    submission_id = judge_request.submission.id
    url = f"{settings.frontend_base_url()}/submission/{submission_id}/report"
    payload = build_report_payload(outcome)

    own_session = session is None
    if own_session:
        session = make_session(settings.secret_key)
    try:
        response = session.post(url, json=payload, timeout=(5, 20))
        if response.status_code >= 400:
            logger.error(
                "reporting submission %s failed: HTTP %s: %s",
                submission_id,
                response.status_code,
                response.text[:300],
            )
            return False
        return True
    except Exception as exc:
        logger.error("reporting submission %s to %s failed: %s", submission_id, url, exc)
        return False
    finally:
        if own_session:
            session.close()


def report_progress(
    judge_request: JudgeRequest,
    done: int,
    total,
    settings: Settings,
    session: Optional[requests.Session] = None,
) -> bool:
    """Best-effort judging progress callback to the frontend."""
    submission_id = judge_request.submission.id
    url = f"{settings.frontend_base_url()}/submission/{submission_id}/progress"
    own_session = session is None
    if own_session:
        session = make_session(settings.secret_key)
    try:
        session.post(
            url,
            json={"done": int(done), "total": total, "stage": "judging"},
            timeout=(3, 5),
        )
        return True
    except Exception as exc:
        logger.debug("reporting progress for %s failed: %s", submission_id, exc)
        return False
    finally:
        if own_session:
            session.close()

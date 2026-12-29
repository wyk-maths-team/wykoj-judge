"""Helpers shared by the execution backends."""

from __future__ import annotations

import base64
import json
import logging
from typing import List, Optional

from ..settings import Settings
from .base import ExecutionResult

logger = logging.getLogger(__name__)


def wall_limit_for(time_limit: Optional[float], settings: Settings) -> float:
    """Wall-clock ceiling for a run.

    Programs may sleep or block on I/O without consuming CPU, so a CPU limit
    alone is not enough.  The wall limit is generous enough not to reject
    ordinary solutions that stay well inside their CPU budget.
    """
    if time_limit:
        return max(2.0, 2.0 * float(time_limit) + 1.0)
    return max(1.0, float(settings.default_wall_limit or 30.0))


def parse_runner_result(stdout_bytes: bytes, stderr_bytes: bytes = b"") -> ExecutionResult:
    """Decode the JSON produced by ``runner.py`` into an ExecutionResult."""
    text = (stdout_bytes or b"").decode("utf-8", "replace").strip()
    if not text:
        tail = (stderr_bytes or b"").decode("utf-8", "replace")[-800:]
        return ExecutionResult(status="XX", message=f"runner produced no output. {tail}")
    try:
        payload = json.loads(text)
    except ValueError:
        return ExecutionResult(
            status="XX", message="invalid runner output: " + text[-800:]
        )
    if not isinstance(payload, dict):
        return ExecutionResult(status="XX", message="invalid runner payload")
    return result_from_payload(payload)


def result_from_payload(payload: dict) -> ExecutionResult:
    """Decode one ``runner.py`` JSON payload into an ExecutionResult."""
    try:
        out = base64.b64decode(payload.get("stdout") or "").decode("utf-8", "replace")
        err = base64.b64decode(payload.get("stderr") or "").decode("utf-8", "replace")
    except (ValueError, TypeError) as exc:
        return ExecutionResult(status="XX", message=f"invalid runner encoding: {exc}")
    return ExecutionResult(
        status=str(payload.get("status") or "XX"),
        time=float(payload.get("time") or 0.0),
        max_rss_kb=int(payload.get("max_rss_kb") or 0),
        stdout=out,
        stderr=err,
        exit_code=int(payload.get("exit_code") or 0),
        message=str(payload.get("message") or ""),
    )


def _parse_packed(
    header_line: bytes, body: bytes, stderr_bytes: bytes, expected: int
) -> List[ExecutionResult]:
    """Decode the packed batch format: metadata line + raw output bytes."""
    try:
        header = json.loads(header_line.decode("utf-8", "replace"))
    except ValueError:
        header = None
    items = header.get("results") if isinstance(header, dict) else None
    if not isinstance(items, list) or (expected and len(items) != expected):
        tail = body[-400:].decode("utf-8", "replace")
        return [
            ExecutionResult(status="XX", message="invalid batch runner output: " + tail)
            for _ in range(max(1, expected))
        ]
    results: List[ExecutionResult] = []
    pos = 0
    for item in items:
        out_len = int(item.get("out_len") or 0)
        err_len = int(item.get("err_len") or 0)
        out = body[pos:pos + out_len].decode("utf-8", "replace")
        pos += out_len
        err = body[pos:pos + err_len].decode("utf-8", "replace")
        pos += err_len
        results.append(
            ExecutionResult(
                status=str(item.get("status") or "XX"),
                time=float(item.get("time") or 0.0),
                max_rss_kb=int(item.get("max_rss_kb") or 0),
                stdout=out,
                stderr=err,
                exit_code=int(item.get("exit_code") or 0),
                message=str(item.get("message") or ""),
            )
        )
    return results


def parse_runner_results(
    stdout_bytes: bytes, stderr_bytes: bytes = b"", expected: int = 0
) -> List[ExecutionResult]:
    """Decode the JSON array produced by ``batch_runner.py``.

    Returns one XX result per expected case when the array is missing or
    malformed, so a broken batch never looks like a wrong answer.
    """
    raw = stdout_bytes or b""
    header_line, sep, body = raw.partition(b"\n")
    if sep and header_line.startswith(b'{"packed"'):
        return _parse_packed(header_line, body, stderr_bytes, expected)
    text = raw.decode("utf-8", "replace").strip()
    failed = [
        ExecutionResult(
            status="XX",
            message="invalid batch runner output: " + (
                text[-400:] or (stderr_bytes or b"").decode("utf-8", "replace")[-400:]
            ),
        )
        for _ in range(max(1, expected))
    ]
    if not text:
        return failed
    try:
        payload = json.loads(text)
    except ValueError:
        return failed
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list) or (expected and len(payload) != expected):
        return failed
    return [
        result_from_payload(item) if isinstance(item, dict) else failed[0]
        for item in payload
    ]

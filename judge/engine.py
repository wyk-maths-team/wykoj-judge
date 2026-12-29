"""The backend-agnostic judging loop.

Implements the same verdict semantics as the original isolate-only judge:
batch output comparison (whitespace-normalised per line), batch graders,
interactive graders and subtask dependency skipping.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional, Union

from .execution.base import (
    Backend,
    CompilationError,
    CompilerUnavailableError,
)
from .models import (
    JudgeRequest,
    SourceFile,
    TaskType,
    TestCase,
    TestCaseResult,
)
from .settings import Settings
from .test_case_manager import TestCaseManager
from .test_cases import TestCaseStore, TestCasesNotFound
from .verdict import Verdict

logger = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parent
_TEST_FILE_RE = re.compile(r"^\d+\.\d+\.(?:in|out)$")


class JudgeDeadlineExceeded(Exception):
    """The per-submission time budget was exhausted."""


def normalize_output(text: str) -> str:
    if not text.endswith("\n"):
        text += "\n"
    return "".join(line.rstrip() + "\n" for line in text.split("\n"))


def _required_case_budget(task_info, has_batch_grader: bool, settings: Settings) -> float:
    """Worst-case time one test case can consume (submission + grader)."""
    if task_info.time_limit:
        submission = 2.0 * float(task_info.time_limit) + 1.0
    else:
        submission = float(settings.default_wall_limit or 30.0)
    if has_batch_grader:
        submission += 2.0 * float(settings.grader_time_limit) + 1.0
    return max(1.0, submission)


class _Prefetch:
    """Handle for a test-case warm-up running on a background thread."""

    def __init__(self, thread: threading.Thread, outcome: dict):
        self._thread = thread
        self._outcome = outcome

    def wait(self) -> None:
        self._thread.join()
        exc = self._outcome.get("error")
        if exc is None:
            return
        if isinstance(exc, TestCasesNotFound):
            raise exc
        logger.warning("test-case prefetch failed: %s", exc)


def _wanted_test_files(task_info, store) -> List[str]:
    names = store.list_files(task_info.task_id)
    wanted = [name for name in names if _TEST_FILE_RE.match(name)]
    if task_info.grader:
        wanted = [name for name in wanted if name.endswith(".in")]
    return wanted


def _prefetch_test_cases(task_info, store) -> None:
    prefetch = getattr(store, "prefetch", None)
    if prefetch is None:
        return
    prefetch(task_info.task_id, _wanted_test_files(task_info, store))


def start_prefetch(judge_request: JudgeRequest, store) -> Optional[_Prefetch]:
    """Warm the test-case cache while the execution backend starts up.

    The per-file downloads are latency-bound; running them on a background
    thread overlaps them with sandbox creation and compilation.
    """
    if getattr(store, "prefetch", None) is None:
        return None
    outcome: dict = {}

    def run() -> None:
        try:
            _prefetch_test_cases(judge_request.task_info, store)
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, name="test-case-prefetch", daemon=True)
    thread.start()
    return _Prefetch(thread, outcome)


def evaluate(
    judge_request: JudgeRequest,
    backend: Backend,
    settings: Settings,
    deadline: Optional[float] = None,
    store: Optional[TestCaseStore] = None,
    on_progress=None,
    prefetch: Optional[_Prefetch] = None,
) -> Union[Verdict, List[TestCaseResult]]:
    try:
        return _evaluate(
            judge_request, backend, settings, deadline, store, on_progress, prefetch
        )
    except JudgeDeadlineExceeded:
        logger.error("judging exceeded the time budget; reporting System Error")
        return Verdict.SE
    except TestCasesNotFound as exc:
        logger.error("test cases unavailable: %s", exc)
        return Verdict.SE
    except Exception as exc:
        logger.exception("unexpected error while judging: %s", exc)
        return Verdict.SE


def _evaluate(
    judge_request: JudgeRequest,
    backend: Backend,
    settings: Settings,
    deadline: Optional[float],
    store: Optional[TestCaseStore],
    on_progress=None,
    prefetch: Optional[_Prefetch] = None,
) -> Union[Verdict, List[TestCaseResult]]:
    start_time = time.perf_counter()
    task_info = judge_request.task_info
    submission = judge_request.submission
    task_type = judge_request.task_type

    has_batch_grader = task_type == TaskType.BATCH and bool(task_info.grader)
    is_interactive = task_type == TaskType.INTERACTIVE
    if is_interactive and not task_info.grader:
        raise ValueError("Missing grader for interactive tasks")

    # ---- compile the submission -----------------------------------------
    submission_box = backend.create_box()
    secret_key: Optional[str] = None
    try:
        if task_type == TaskType.BATCH:
            run_args = backend.prepare(
                submission_box,
                submission.language,
                "code",
                [SourceFile("submission", submission.source_code)],
            )
        elif is_interactive:
            if task_info.grader_source_code is None:
                raise ValueError("interactive task without grader source code")
            secret_key = str(uuid.uuid4())
            template = (
                PACKAGE_DIR / "templates" / "interactive_runner_cpp.in"
            ).read_text(encoding="utf-8")
            runner_source = template.replace(
                "%secret_key_constant%", f'"{secret_key}"'
            )
            run_args = backend.prepare(
                submission_box,
                submission.language,
                "code",
                [
                    SourceFile("submission", submission.source_code),
                    SourceFile("grader", task_info.grader_source_code),
                    SourceFile("runner", runner_source),
                ],
            )
        else:
            raise NotImplementedError(f"unsupported task type: {task_type}")
    except CompilationError:
        return Verdict.CE
    except CompilerUnavailableError as exc:
        logger.error("submission could not be compiled: %s", exc)
        return Verdict.SE
    except NotImplementedError as exc:
        logger.error("submission could not be compiled: %s", exc)
        return Verdict.SE

    # ---- compile the batch grader ---------------------------------------
    grader_box = None
    grader_run_args: List[str] = []
    if has_batch_grader:
        if task_info.grader_source_code is None or task_info.grader_language is None:
            logger.error("grader is enabled but its source or language is missing")
            return Verdict.SE
        grader_box = backend.create_box()
        try:
            grader_run_args = backend.prepare(
                grader_box,
                task_info.grader_language,
                "grader",
                [SourceFile("batch_grader", task_info.grader_source_code)],
            )
        except (CompilationError, CompilerUnavailableError, NotImplementedError) as exc:
            logger.error("grader compilation failed: %s", exc)
            return Verdict.SE

    logger.info(
        "submission %s: compile phase took %.2fs",
        submission.id,
        time.perf_counter() - start_time,
    )

    # ---- run every test case --------------------------------------------
    logger.info("judging submission %s for task %s", submission.id, task_info.task_id)
    test_case_results: List[TestCaseResult] = []
    store = store or TestCaseStore(settings)

    # Per-file GitHub downloads are latency-bound: the warm-up usually ran on
    # a background thread while the sandbox was starting; otherwise do it here.
    if prefetch is not None:
        prefetch.wait()
    else:
        try:
            _prefetch_test_cases(task_info, store)
        except TestCasesNotFound:
            raise
        except Exception as exc:  # pragma: no cover - network dependent
            logger.warning("test-case prefetch failed: %s", exc)

    reverse_dependencies: dict = {}
    if task_info.dependencies:
        for st, dependencies in task_info.dependencies.items():
            for future_st in dependencies:
                reverse_dependencies.setdefault(int(future_st), []).append(int(st))

    if (
        task_type == TaskType.BATCH
        and not task_info.grader
        and getattr(backend, "supports_batch", False)
    ):
        outcome = _evaluate_batched(
            task_info, backend, submission_box, run_args, settings,
            deadline, store, reverse_dependencies,
            on_progress=on_progress,
        )
        if isinstance(outcome, Verdict):
            return outcome
        test_case_results = outcome
    else:
        test_cases_generator = TestCaseManager.iter_test_cases(task_info, store)
        try:
            test_case = next(test_cases_generator)
            while True:
                if deadline is not None and not test_case.skip:
                    remaining = deadline - time.monotonic()
                    # Make sure this test case (and its grader run, if any) fits in
                    # what is left of the submission budget; otherwise report SE
                    # instead of being killed mid-way by the platform timeout.
                    required = _required_case_budget(
                        task_info, has_batch_grader, settings
                    )
                    if remaining < required:
                        raise JudgeDeadlineExceeded()

                if test_case.skip:
                    test_case_result = TestCaseResult(
                        subtask=test_case.subtask,
                        test_case=test_case.test_case,
                        verdict=Verdict.SK,
                        score=0.0,
                        time_used=0.0,
                        memory_used=0.0,
                    )
                else:
                    outcome = _judge_case(
                        test_case=test_case,
                        task_info=task_info,
                        backend=backend,
                        submission_box=submission_box,
                        run_args=run_args,
                        grader_box=grader_box,
                        grader_run_args=grader_run_args,
                        has_batch_grader=has_batch_grader,
                        secret_key=secret_key,
                        settings=settings,
                    )
                    if isinstance(outcome, Verdict):
                        return outcome
                    test_case_result = outcome

                test_case_results.append(test_case_result)
                _notify_progress(on_progress, len(test_case_results), None)
                send_value = None
                if (
                    test_case_result.verdict != Verdict.AC
                    and test_case_result.verdict != Verdict.PS
                    and test_case.subtask in reverse_dependencies
                ):
                    send_value = reverse_dependencies.pop(test_case.subtask)
                test_case = test_cases_generator.send(send_value)
        except StopIteration:
            pass

    end_time = time.perf_counter()
    logger.info(
        "submission %s finished: %d test cases in %.4fs",
        submission.id,
        len(test_case_results),
        end_time - start_time,
    )
    return test_case_results


def _notify_progress(on_progress, done: int, total: Optional[int]) -> None:
    """Best-effort progress callback (never breaks judging)."""
    if on_progress is None:
        return
    try:
        on_progress(done, total)
    except Exception:  # pragma: no cover - progress is best effort
        logger.exception("progress callback failed")


def _evaluate_batched(
    task_info,
    backend,
    submission_box,
    run_args: List[str],
    settings: Settings,
    deadline: Optional[float],
    store,
    reverse_dependencies: dict,
    on_progress=None,
):
    """Judge a plain batch task in dependency waves.

    Every remaining subtask whose prerequisites have all passed is judged
    together in one backend round trip (a wave).  A subtask that fails blocks
    its dependents, which are reported as skipped.  With no dependencies the
    whole task is a single wave.
    """
    groups = list(TestCaseManager.iter_subtask_cases(task_info, store))
    total = sum(len(group) for _, group in groups)
    _notify_progress(on_progress, 0, total)
    if not groups:
        return []

    order = [subtask for subtask, _ in groups]
    case_map = {subtask: cases for subtask, cases in groups}

    # Prerequisites of each subtask, restricted to subtasks that exist.
    prereqs = {}
    for subtask, required in (task_info.dependencies or {}).items():
        try:
            sub = int(subtask)
        except (TypeError, ValueError):
            continue
        if sub in case_map:
            prereqs[sub] = {
                int(p) for p in required
                if str(p).isdigit() and int(p) in case_map
            }

    results: List[TestCaseResult] = []
    passed = set()
    failed = set()
    skipped = set()
    remaining = set(order)

    def _skip(subtask):
        for tc in case_map[subtask]:
            results.append(
                TestCaseResult(
                    subtask=tc.subtask,
                    test_case=tc.test_case,
                    verdict=Verdict.SK,
                    score=0.0,
                    time_used=0.0,
                    memory_used=0.0,
                )
            )
        skipped.add(subtask)

    while remaining:
        # Subtasks blocked by a failed/skipped prerequisite are skipped.
        for sub in [s for s in order if s in remaining]:
            if any(p in failed or p in skipped for p in prereqs.get(sub, ())):
                _skip(sub)
                remaining.discard(sub)
        if not remaining:
            break

        # A wave = every remaining subtask whose prerequisites have all passed.
        wave = [
            sub for sub in order
            if sub in remaining and all(p in passed for p in prereqs.get(sub, ()))
        ]
        if not wave:
            # Dependency cycle (invalid config): treat the rest as skipped.
            logger.error(
                "dependency cycle detected among subtasks %s", sorted(remaining)
            )
            for sub in list(order):
                if sub in remaining:
                    _skip(sub)
                    remaining.discard(sub)
            break

        if deadline is not None:
            left = deadline - time.monotonic()
            required = _required_case_budget(task_info, False, settings)
            if left < required:
                raise JudgeDeadlineExceeded()

        wave_cases = [tc for sub in wave for tc in case_map[sub]]
        done_before = len(results)

        def _wave_progress(done_in_wave, _base=done_before):
            _notify_progress(on_progress, _base + done_in_wave, total)

        outcome = _judge_batch(
            wave_cases, task_info, backend, submission_box, run_args,
            on_progress=_wave_progress if on_progress is not None else None,
        )
        if isinstance(outcome, Verdict):
            return outcome
        results.extend(outcome)
        _notify_progress(on_progress, len(results), total)

        for sub in wave:
            sub_results = [r for r in outcome if r.subtask == sub]
            if all(r.verdict in (Verdict.AC, Verdict.PS) for r in sub_results):
                passed.add(sub)
            else:
                failed.add(sub)
            remaining.discard(sub)

    results.sort(key=lambda r: (r.subtask, r.test_case))
    return results


def _judge_batch(
    cases,
    task_info,
    backend,
    submission_box,
    run_args: List[str],
    on_progress=None,
):
    """Run every case of one subtask in one backend round trip."""
    batch_started = time.perf_counter()
    inputs = []
    for test_case in cases:
        case_input = test_case.input
        if not case_input.endswith("\n"):
            case_input += "\n"  # ensures input has trailing \n
        inputs.append(case_input)
    runs = backend.run_batch(
        submission_box,
        run_args,
        inputs,
        task_info.time_limit,
        task_info.memory_limit,
        on_progress=on_progress,
    )
    logger.info(
        "batch: subtask %s, %d test cases in %.2fs",
        cases[0].subtask if cases else "?",
        len(cases),
        time.perf_counter() - batch_started,
    )
    if len(runs) != len(cases):
        logger.error(
            "batch returned %d results for %d test cases", len(runs), len(cases)
        )
        return Verdict.SE
    results: List[TestCaseResult] = []
    for test_case, run in zip(cases, runs):
        status = run.status
        if status == "OK":
            verdict = Verdict.AC
        elif status == "TO":
            verdict = Verdict.TLE
        elif status in ("RE", "SG"):
            verdict = Verdict.RE
        elif status == "SK":
            verdict = Verdict.SK
        else:
            logger.error(
                "sandbox failed while running test case %s.%s: %s",
                test_case.subtask,
                test_case.test_case,
                run.message,
            )
            return Verdict.SE
        result = TestCaseResult(
            subtask=test_case.subtask,
            test_case=test_case.test_case,
            verdict=verdict,
            score=0.0,
            time_used=min(float(run.time), float(task_info.time_limit)),
            memory_used=run.max_rss_kb / 1024.0,
        )
        if verdict == Verdict.AC:
            output = normalize_output(run.stdout)
            target_output = normalize_output(test_case.output or "")
            if output == target_output:
                result.verdict = Verdict.AC
                result.score = 100.0
            else:
                result.verdict = Verdict.WA
                result.score = 0.0
        results.append(result)
    return results


def _judge_case(
    test_case: TestCase,
    task_info,
    backend: Backend,
    submission_box,
    run_args: List[str],
    grader_box,
    grader_run_args: List[str],
    has_batch_grader: bool,
    secret_key: Optional[str],
    settings: Settings,
) -> Union[TestCaseResult, Verdict]:
    case_input = test_case.input
    if not case_input.endswith("\n"):
        case_input += "\n"  # ensures input has trailing \n

    run = backend.run(
        submission_box,
        run_args,
        case_input,
        task_info.time_limit,
        task_info.memory_limit,
    )

    status = run.status
    if status == "OK":
        verdict = Verdict.AC
    elif status == "TO":
        verdict = Verdict.TLE
    elif status in ("RE", "SG"):
        verdict = Verdict.RE
    elif status == "SK":
        verdict = Verdict.SK
    else:
        logger.error(
            "sandbox failed while running test case %s.%s: %s",
            test_case.subtask,
            test_case.test_case,
            run.message,
        )
        return Verdict.SE

    test_case_result = TestCaseResult(
        subtask=test_case.subtask,
        test_case=test_case.test_case,
        verdict=verdict,
        score=0.0,
        time_used=min(float(run.time), float(task_info.time_limit)),
        memory_used=run.max_rss_kb / 1024.0,
    )

    if verdict != Verdict.AC:
        return test_case_result

    output = normalize_output(run.stdout)

    if task_info.grader:
        if has_batch_grader:
            input_lines_count = case_input.count("\n")
            output_lines_count = output.count("\n")
            grader_input = (
                f"{input_lines_count}\n"
                + case_input  # including trailing \n
                + f"{output_lines_count}\n"
                + output
            )
            grader_proc = backend.run(
                grader_box,
                grader_run_args,
                grader_input,
                settings.grader_time_limit,
                settings.grader_memory_limit,
            )
            if grader_proc.status != "OK":
                logger.error(
                    "grader failed: status=%s message=%s",
                    grader_proc.status,
                    grader_proc.message,
                )
                return Verdict.SE
            grader_output = grader_proc.stdout.strip()
        else:
            raw_grader_output = output.strip().splitlines()
            if len(raw_grader_output) != 2:
                return Verdict.SV
            returned_secret, grader_output = raw_grader_output
            if returned_secret != secret_key:
                return Verdict.SV

        if grader_output == "AC":
            test_case_result.verdict = Verdict.AC
            test_case_result.score = 100.0
        elif grader_output == "WA":
            test_case_result.verdict = Verdict.WA
            test_case_result.score = 0.0
        else:  # Assume it is PS
            try:
                verdict_token, score_token = grader_output.split(maxsplit=1)
                assert verdict_token == "PS"
                value = float(score_token)
                assert 0 <= value <= 100
                test_case_result.verdict = Verdict.PS
                test_case_result.score = value
            except (ValueError, AssertionError):
                logger.error("grader output error: %r", grader_output[:200])
                return Verdict.SE
    else:
        target_output = normalize_output(test_case.output or "")
        if output == target_output:
            test_case_result.verdict = Verdict.AC
            test_case_result.score = 100.0
        else:
            test_case_result.verdict = Verdict.WA
            test_case_result.score = 0.0

    return test_case_result

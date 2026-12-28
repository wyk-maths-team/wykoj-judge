from itertools import count
from typing import Iterable, Optional

from .models import TaskInfo, TestCase
from .test_cases import TestCaseStore


class TestCaseManager:
    @staticmethod
    def iter_test_cases(
        task_info: TaskInfo, store: Optional[TestCaseStore] = None
    ) -> Iterable[TestCase]:
        """Yield test cases of a task.

        Send an iterable of subtask numbers (ints) after receiving a
        TestCase to mark those subtasks as skipped: their remaining
        test cases will be yielded without reading input/output files.
        Send None (or nothing) to read normally.
        """
        store = store or TestCaseStore()
        task_id = task_info.task_id
        files = store.list_files(task_id)  # raises TestCasesNotFound
        skipped_subtasks = set()

        if task_info.grader:
            for i in count(1):
                for j in count(1):
                    if f"{i}.{j}.in" in files:
                        if i in skipped_subtasks:
                            test_case = TestCase(
                                subtask=i, test_case=j, input="", skip=True
                            )
                        else:
                            case_in = store.read_file(task_id, f"{i}.{j}.in")
                            test_case = TestCase(subtask=i, test_case=j, input=case_in)
                        newly_skipped = yield test_case
                        if newly_skipped:
                            skipped_subtasks.update(newly_skipped)
                    elif j == 1:
                        return
                    else:
                        break
        else:
            for i in count(1):
                for j in count(1):
                    if f"{i}.{j}.in" in files and f"{i}.{j}.out" in files:
                        if i in skipped_subtasks:
                            test_case = TestCase(
                                subtask=i, test_case=j, input="", skip=True
                            )
                        else:
                            case_in = store.read_file(task_id, f"{i}.{j}.in")
                            case_out = store.read_file(task_id, f"{i}.{j}.out")
                            test_case = TestCase(
                                subtask=i, test_case=j, input=case_in, output=case_out
                            )
                        newly_skipped = yield test_case
                        if newly_skipped:
                            skipped_subtasks.update(newly_skipped)
                    elif j == 1:
                        return
                    else:
                        break

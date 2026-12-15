from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "ticket" / "wait_for_merge.py"
_spec = importlib.util.spec_from_file_location("wait_for_merge", SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def pr(state: str = "OPEN", *labels: str) -> dict:
    return {"state": state, "labels": [{"name": name} for name in labels]}


QUEUED = pr("OPEN", "queue")


class WaitForMergeTest(unittest.TestCase):
    def wait(self, *responses: dict | None, timeout: float = 7200) -> tuple[str, float]:
        now = [0.0]
        remaining = iter(responses)

        def sleep(seconds: float) -> None:
            now[0] += seconds

        result = script.wait_for_merge(
            lambda: next(remaining), "queue", 60, timeout, clock=lambda: now[0], sleep=sleep
        )
        return result, now[0]

    def test_waits_until_merged(self) -> None:
        self.assertEqual(self.wait(QUEUED, QUEUED, pr("MERGED")), ("merged", 120))

    def test_reports_closed(self) -> None:
        self.assertEqual(self.wait(QUEUED, pr("CLOSED", "queue")), ("closed", 60))

    def test_reports_label_removed_after_second_look(self) -> None:
        self.assertEqual(self.wait(QUEUED, pr(), pr()), ("label-removed", 120))

    def test_label_removed_just_before_merge_is_merged(self) -> None:
        self.assertEqual(self.wait(QUEUED, pr(), pr("MERGED"))[0], "merged")

    def test_label_put_back_keeps_waiting(self) -> None:
        self.assertEqual(self.wait(pr(), QUEUED, pr(), pr("MERGED"))[0], "merged")

    def test_failed_lookup_is_retried(self) -> None:
        self.assertEqual(self.wait(None, None, pr("MERGED")), ("merged", 120))

    def test_times_out(self) -> None:
        self.assertEqual(self.wait(QUEUED, QUEUED, QUEUED, timeout=120), ("timeout", 120))


class FetchPrTest(unittest.TestCase):
    def fetch(self, **run: object) -> dict | None:
        with mock.patch.object(script.subprocess, "run", **run), contextlib.redirect_stderr(io.StringIO()):
            return script.fetch_pr("o/r", 1)

    def test_gh_failures_are_not_an_outcome(self) -> None:
        self.assertIsNone(self.fetch(return_value=subprocess.CompletedProcess([], 1, "", "HTTP 502")))
        self.assertIsNone(self.fetch(return_value=subprocess.CompletedProcess([], 0, "", "")))
        self.assertIsNone(self.fetch(side_effect=subprocess.TimeoutExpired("gh", 30)))


if __name__ == "__main__":
    unittest.main()

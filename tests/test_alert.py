from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from baton import alert
from baton.config import ProjectEntry
from baton.github import Comment, ExternalCommandError, GitHubClient, Issue
from baton.hc import HcClient
from baton.tick import run_tick
from tests.base import FakeResult, IsolatedTickTestCase

NOW = datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc)
ASKED = "질문: 어떤 문법으로 할까요?\n추천: 가. 순서대로 읽힌다\n\n나는 …"


class ReadQuestionTest(unittest.TestCase):
    def test_reads_the_first_two_lines(self) -> None:
        self.assertEqual(alert.read_question(ASKED), alert.Question("어떤 문법으로 할까요?", "가. 순서대로 읽힌다"))
        self.assertEqual(alert.read_question("질문: 다시 할까요?"), alert.Question("다시 할까요?"))
        for text in ("", "진행 중", "질문:", "## 제목\n질문: 뒤에 있음"):
            self.assertIsNone(alert.read_question(text))

    def test_takes_the_newest_question(self) -> None:
        comments = [Comment(1, "질문: 옛 질문"), Comment(2, ASKED), Comment(3, "진행 중")]
        self.assertEqual(alert.latest_question(comments).ask, "어떤 문법으로 할까요?")


class PopupTest(unittest.TestCase):
    def _show(self, result: object, replaces: int | None = None) -> tuple[int | None, mock.Mock]:
        with mock.patch("baton.alert.subprocess.run", side_effect=[result]) as run:
            return alert.show_popup("제목", "a < b", replaces), run

    def test_replaces_the_earlier_popup_and_escapes_markup(self) -> None:
        shown, run = self._show(FakeResult(0, "42\n"), replaces=41)
        self.assertEqual(shown, 42)
        self.assertIn("--replace-id=41", run.call_args.args[0])
        self.assertEqual(run.call_args.args[0][-3:], ["--", "제목", "a &lt; b"])

    def test_failure_is_reported(self) -> None:
        for result in (FakeResult(1, "", "no bus"), FileNotFoundError("notify-send"), subprocess.TimeoutExpired("notify-send", 10)):
            with self.assertRaises(ExternalCommandError):
                self._show(result)


class WaitingQuestionTest(IsolatedTickTestCase):
    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = self.root / "sandbox"
        self.repo.mkdir()
        (self.repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
        self.labels = ["baton:impl", "baton:human"]
        self.comments = [ASKED]
        self.show_popup.return_value = 42

    def _alert(self, minutes: int, first_wait: timedelta = timedelta(0)) -> bool:
        gh = mock.Mock(list_comments=lambda *_: [Comment(i, body) for i, body in enumerate(self.comments)])
        issue = Issue(7, "제목", "", "vally", self.labels, "OPEN", "")
        return alert.alert_waiting_question(gh, "vally/sandbox", issue, "sandbox", issues_root=self.root, now=NOW + timedelta(minutes=minutes), first_wait=first_wait)

    def test_alerts_at_once_and_again_every_thirty_minutes(self) -> None:
        self.assertEqual([self._alert(m) for m in (0, 1, 29, 30, 31, 60)], [True, False, False, True, False, True])
        title, body, replaces = self.show_popup.call_args_list[0].args
        self.assertIn("#7", title)
        self.assertEqual(body, "어떤 문법으로 할까요?\n추천: 가. 순서대로 읽힌다")
        self.assertIsNone(replaces)
        self.assertEqual(self.show_popup.call_args_list[1].args[2], 42)

    def test_gives_an_agent_twenty_minutes_before_the_first_alert(self) -> None:
        wait = timedelta(minutes=20)
        self.assertEqual([self._alert(m, wait) for m in (0, 19, 20, 49, 50)], [False, False, True, False, True])

    def test_falls_back_to_the_title(self) -> None:
        self.comments = ["진행 중"]
        self._alert(0)
        self.assertEqual(self.show_popup.call_args.args[1], "제목")

    def _tick(self, *, dry_run: bool = False) -> str:
        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:2] == ["hc", "ls"]:
                return FakeResult(0, json.dumps({"terminals": []}))
            if cmd[:2] == ["hc", "run"]:
                return FakeResult(0, json.dumps({"address": "t-7", "name": "sandbox-7", "state": "running"}))
            if cmd[:2] == ["hc", "get"]:
                return FakeResult(3, "", "not_found")
            if cmd[:3] == ["gh", "repo", "view"]:
                return FakeResult(0, json.dumps({"nameWithOwner": "vally/sandbox", "owner": {"login": "vally"}}))
            if cmd[:3] == ["gh", "issue", "list"]:
                wanted = cmd[cmd.index("--label") + 1]
                issue = {"number": 7, "title": "제목", "body": "", "author": {"login": "vally"}, "state": "OPEN", "labels": [{"name": x} for x in self.labels]}
                return FakeResult(0, json.dumps([issue] if wanted in self.labels and cmd[cmd.index("--state") + 1] == "open" else []))
            if cmd[:2] == ["gh", "api"] and any(part.endswith("/comments") for part in cmd):
                return FakeResult(0, json.dumps([{"id": 1, "body": body} for body in self.comments]))
            if cmd[:2] == ["gh", "api"] and any("/timeline" in part for part in cmd):
                return FakeResult(0, "[]")
            return FakeResult(1, "", f"unexpected: {cmd}")

        err = io.StringIO()
        run_tick(
            dry_run=dry_run, projects_override=[ProjectEntry(self.repo)], issues_root=self.root / "issues",
            gh=GitHubClient(runner=runner), hc=HcClient(runner=runner), out=io.StringIO(), err=err,
        )
        return err.getvalue()

    def test_tick_alerts_once_and_a_new_question_alerts_again(self) -> None:
        self._tick(dry_run=True)
        self.show_popup.assert_not_called()
        self._tick()
        self._tick()
        self.assertEqual(self.show_popup.call_count, 1)
        self.labels = ["baton:impl"]
        self._tick()
        self.assertEqual(self.show_popup.call_count, 1)
        self.labels = ["baton:impl", "baton:human"]
        self._tick()
        self.assertEqual(self.show_popup.call_count, 2)

    def test_tick_goes_on_and_retries_when_the_popup_fails(self) -> None:
        self.show_popup.side_effect = [ExternalCommandError(["notify-send"], 1, "no bus"), 1]
        self.assertIn("알리지 못했습니다", self._tick())
        self._tick()
        self.assertEqual(self.show_popup.call_count, 2)

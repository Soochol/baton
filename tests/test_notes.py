from __future__ import annotations

import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from baton import cli
from baton.direct import DirectStart, Place, finish_direct, start_direct
from baton.github import GitHubClient, Issue
from baton.issue import lint_issue
from baton.notes import HUMAN_NOTES_MARKER, collect_notes, needs_human, notes_errors, parse_notes, write_notes
from baton.rules import place_rule
from baton.tick import build_poteto_prompt

REPO = "vally/baton-sandbox"

QUIET_NOTES = """## 사람이 알 것
- 배포 때 할 일: 없음
- 바뀐 동작: 표에 합계 줄이 생긴다
- 확인하지 못한 것: 없음
- 에이전트가 대신 정한 것: 없음. 이슈대로 했다.
- 후속 이슈: 없음
"""

DEPLOY_NOTES = QUIET_NOTES.replace("- 배포 때 할 일: 없음", "- **배포 때 할 일**:\n  - FEED_URL 환경변수를 넣는다\n  - 허브와 웹을 함께 올린다")

BUG_DRAFT = """# 합계 줄 누락

## 종류
bug

## 목표
표에 합계 줄이 빠진다.

## 수락 기준
- [ ] 합계 줄이 보인다 — 증거: 화면

## 재현
1. 표를 연다

## 크기
S

## 위험
없음
"""


class FakeResult:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeGitHub:
    def __init__(self) -> None:
        self.labels: dict[int, list[str]] = {}
        self.comments: dict[int, list[str]] = {}
        self.titles: dict[int, str] = {}
        self.state: dict[int, str] = {}
        self.assignees: dict[int, list[str]] = {}
        self.repo_labels = ["baton:ready", "baton:notes"]
        self.pr_state = "MERGED"
        self.next_number = 50

    def add_issue(self, number: int, *, labels: list[str], comments: list[str] | None = None, title: str = "제목", state: str = "OPEN") -> None:
        self.labels[number] = list(labels)
        self.comments[number] = list(comments or [])
        self.titles[number] = title
        self.state[number] = state

    def client(self) -> GitHubClient:
        return GitHubClient(runner=self.run)

    def run(self, cmd: list[str], cwd: Path | None = None) -> FakeResult:
        if cmd[:3] == ["gh", "repo", "view"]:
            return FakeResult(0, json.dumps({"nameWithOwner": REPO}))
        if cmd[:3] == ["gh", "label", "list"]:
            return FakeResult(0, json.dumps([{"name": name} for name in self.repo_labels]))
        if cmd[:3] == ["gh", "label", "create"]:
            self.repo_labels.append(cmd[3])
            return FakeResult(0, "")
        if cmd[:3] == ["gh", "issue", "create"]:
            number = self.next_number
            labels = [cmd[i + 1] for i, token in enumerate(cmd) if token == "--label"]
            missing = [label for label in labels if label not in self.repo_labels]
            if missing:
                return FakeResult(1, "", f"could not add label: {missing}")
            self.add_issue(number, labels=labels, title=cmd[cmd.index("--title") + 1])
            return FakeResult(0, f"https://github.com/{REPO}/issues/{number}\n")
        if cmd[:3] == ["gh", "issue", "list"]:
            label = cmd[cmd.index("--label") + 1]
            return FakeResult(0, json.dumps([
                {"number": number, "title": self.titles[number], "comments": [{"body": body} for body in self.comments[number]]}
                for number, labels in self.labels.items()
                if label in labels
            ]))
        if cmd[:3] == ["gh", "issue", "edit"]:
            number = int(cmd[3])
            for i, token in enumerate(cmd):
                if token == "--add-label":
                    self.labels[number].append(cmd[i + 1])
                elif token == "--remove-label":
                    self.labels[number].remove(cmd[i + 1])
                elif token == "--add-assignee":
                    self.assignees.setdefault(number, []).append(cmd[i + 1])
            return FakeResult(0, "")
        if cmd[:3] == ["gh", "issue", "view"]:
            number = int(cmd[3])
            return FakeResult(0, json.dumps({"state": self.state[number], "stateReason": "", "labels": [{"name": name} for name in self.labels[number]], "closedAt": ""}))
        if cmd[:3] == ["gh", "issue", "close"]:
            self.state[int(cmd[3])] = "CLOSED"
            return FakeResult(0, "")
        if cmd[:3] == ["gh", "pr", "view"]:
            return FakeResult(0, json.dumps({"number": int(cmd[3]), "state": self.pr_state}))
        if cmd[:2] == ["gh", "api"] and cmd[4].endswith("/comments"):
            number = int(cmd[4].split("/")[-2])
            if cmd[3] == "POST":
                self.comments[number].append(cmd[cmd.index("-f") + 1].removeprefix("body="))
                return FakeResult(0, json.dumps({"id": 1}))
            return FakeResult(0, json.dumps([{"id": i, "body": body} for i, body in enumerate(self.comments[number])]))
        return FakeResult(1, "", f"unexpected: {cmd}")


def run_cli(fake: FakeGitHub, argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(cli, "GitHubClient", fake.client), redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class NotesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def _file(self, name: str, text: str) -> str:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_only_deploy_work_or_a_decision_calls_for_a_human(self) -> None:
        self.assertFalse(needs_human(parse_notes(QUIET_NOTES)))
        self.assertTrue(needs_human(parse_notes(DEPLOY_NOTES)))
        self.assertEqual(parse_notes(DEPLOY_NOTES)["배포 때 할 일"], "- FEED_URL 환경변수를 넣는다\n- 허브와 웹을 함께 올린다")
        self.assertTrue(needs_human(parse_notes(QUIET_NOTES.replace("없음. 이슈대로 했다.", "수락 기준 2번을 화면 대신 로그로 확인했다"))))

    def test_notes_missing_a_field_are_rejected_before_posting(self) -> None:
        fake = FakeGitHub()
        fake.add_issue(7, labels=[])
        broken = self._file("notes.md", QUIET_NOTES.replace("- 후속 이슈: 없음\n", ""))
        code, _, err = run_cli(fake, ["notes", "post", f"{REPO}#7", "--file", broken])
        self.assertEqual(code, 1)
        self.assertIn("후속 이슈", err)
        self.assertEqual(fake.comments[7], [])
        self.assertEqual(notes_errors(QUIET_NOTES), [])

    def test_post_labels_the_issue_only_when_a_human_is_needed(self) -> None:
        fake = FakeGitHub()
        fake.add_issue(7, labels=[])
        fake.add_issue(8, labels=[])
        self.assertEqual(run_cli(fake, ["notes", "post", f"{REPO}#7", "--file", self._file("quiet.md", QUIET_NOTES)])[0], 0)
        self.assertEqual(run_cli(fake, ["notes", "post", f"{REPO}#8", "--file", self._file("deploy.md", DEPLOY_NOTES)])[0], 0)
        self.assertEqual(fake.labels[7], [])
        self.assertEqual(fake.labels[8], ["baton:notes"])
        self.assertTrue(fake.comments[7][0].startswith(HUMAN_NOTES_MARKER))
        self.assertEqual(fake.comments[8][0].count(HUMAN_NOTES_MARKER), 1)

    def test_list_gathers_deploy_work_and_clear_removes_the_labels(self) -> None:
        fake = FakeGitHub()
        fake.add_issue(8, labels=["baton:notes"], comments=["진행 기록", f"{HUMAN_NOTES_MARKER}\n{DEPLOY_NOTES}"], title="피드 주소 설정")
        fake.add_issue(9, labels=["baton:notes"], comments=["진행 기록"], title="댓글 없는 이슈")
        fake.add_issue(10, labels=["baton:impl"], comments=[], title="다른 이슈")

        code, out, _ = run_cli(fake, ["notes", "list", "--repo", REPO])
        self.assertEqual(code, 0)
        self.assertIn("사람이 알 것: 2건", out)
        self.assertIn("배포 때 할 일 (1건)", out)
        self.assertIn(f"{REPO}#8 피드 주소 설정\n    - FEED_URL 환경변수를 넣는다", out)
        self.assertIn("양식에 맞는 댓글이 없음 (1건", out)
        self.assertNotIn("#10", out)
        self.assertEqual(fake.labels[8], ["baton:notes"])

        code, out, _ = run_cli(fake, ["notes", "clear", "--repo", REPO])
        self.assertEqual(code, 0)
        self.assertIn("FEED_URL", out)
        self.assertEqual((fake.labels[8], fake.labels[9], fake.labels[10]), ([], [], ["baton:impl"]))

        out_io = io.StringIO()
        write_notes(collect_notes(fake.client(), REPO), out_io)
        self.assertEqual(out_io.getvalue(), "사람이 알 것이 없습니다.\n")


    def test_deploy_list_leaves_out_other_notes(self) -> None:
        fake = FakeGitHub()
        decided = QUIET_NOTES.replace("없음. 이슈대로 했다.", "로그로 확인했다")
        fake.add_issue(8, labels=["baton:notes"], comments=[f"{HUMAN_NOTES_MARKER}\n{DEPLOY_NOTES}"])
        fake.add_issue(9, labels=["baton:notes"], comments=[f"{HUMAN_NOTES_MARKER}\n{decided}"])
        fake.add_issue(10, labels=["baton:notes"], comments=["진행 기록"])
        _, out, _ = run_cli(fake, ["notes", "list", "--repo", REPO, "--deploy"])
        self.assertIn("FEED_URL", out)
        self.assertNotIn("로그로 확인했다", out)
        self.assertIn("확인하지 못한 이슈 1건", out)

    def test_clear_takes_only_the_named_issues(self) -> None:
        fake = FakeGitHub()
        for number in (8, 9):
            fake.add_issue(number, labels=["baton:notes"], comments=[f"{HUMAN_NOTES_MARKER}\n{DEPLOY_NOTES}"])
        fake.add_issue(10, labels=[])
        code, _, err = run_cli(fake, ["notes", "clear", f"{REPO}#8", f"{REPO}#10"])
        self.assertEqual((code, fake.labels[8]), (1, ["baton:notes"]))
        self.assertIn("#10", err)
        self.assertEqual(run_cli(fake, ["notes", "clear", f"{REPO}#8"])[0], 0)
        self.assertEqual((fake.labels[8], fake.labels[9]), ([], ["baton:notes"]))


class AnswerTest(unittest.TestCase):
    def test_answer_comments_and_lets_the_session_go_on(self) -> None:
        fake = FakeGitHub()
        fake.add_issue(7, labels=["baton:impl", "baton:human", "baton:needs-you"])
        self.assertEqual(run_cli(fake, ["answer", f"{REPO}#7", "A안으로 해"])[0], 0)
        self.assertEqual(fake.comments[7], ["A안으로 해"])
        self.assertEqual(fake.labels[7], ["baton:impl", "baton:needs-you"])

    def test_answer_changes_nothing_when_no_one_is_waiting(self) -> None:
        fake = FakeGitHub()
        fake.add_issue(7, labels=["baton:impl"])
        fake.add_issue(8, labels=["baton:human"], state="CLOSED")
        fake.add_issue(9, labels=["baton:human"])
        for ticket, text in ((7, "답"), (8, "답"), (9, " ")):
            self.assertEqual(run_cli(fake, ["answer", f"{REPO}#{ticket}", text])[0], 1)
            self.assertEqual(fake.comments[ticket], [])


class ReproStatusTest(unittest.TestCase):
    def test_a_bug_draft_must_say_whether_the_symptom_was_seen(self) -> None:
        res = lint_issue(BUG_DRAFT, require_repro_status=True)
        self.assertFalse(res.ok)
        self.assertTrue(any("재현 전:" in e for e in res.errors), res.errors)
        for first_line in ("재현함: origin/main@2b49828, python3 -m baton.cli status", "재현 전: 사용자 보고만 있다", "재현 불필요: 오타 수정"):
            draft = BUG_DRAFT.replace("## 재현\n", f"## 재현\n{first_line}\n")
            self.assertTrue(lint_issue(draft, require_repro_status=True).ok, first_line)

    def test_registered_issue_bodies_are_read_without_the_status_line(self) -> None:
        self.assertTrue(lint_issue(BUG_DRAFT).ok)


class DirectTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.repo = Path(self._dir.name) / "repo"
        self.repo.mkdir()
        self.draft = Path(self._dir.name) / "issue.md"
        self.draft.write_text(BUG_DRAFT.replace("## 재현\n", "## 재현\n재현함: origin/main@2b49828, 표 화면\n"), encoding="utf-8")
        self.moves: list[tuple[int, str]] = []

    def _move(self, repo: Path, number: int, title: str) -> str:
        self.moves.append((number, title))
        return "옮김"

    def _start(self, fake: FakeGitHub, branch: str | None = None) -> DirectStart:
        def open_folder(number: int, title: str, name: str) -> Place:
            return Place(place_rule("ready", folder=f"/wt/ticket-{number}", branch=name), name)

        return start_direct(fake.client(), self.repo, self.draft, branch=branch, move=self._move, open_folder=open_folder)

    def test_start_registers_an_issue_and_hands_over_the_shared_rules(self) -> None:
        fake = FakeGitHub()
        started = self._start(fake, "fix/total-row")
        number = started.ref.number
        self.assertTrue(started.lint.ok, started.lint.errors)
        self.assertEqual(fake.labels[number], ["baton:direct"])
        self.assertIn("baton:direct", fake.repo_labels)
        self.assertEqual(fake.assignees[number], ["@me"])
        self.assertEqual(fake.comments[number], ["브랜치: `fix/total-row`"])
        self.assertEqual((self.moves, started.moved), ([(number, "합계 줄 누락")], "옮김"))

        issue = Issue(number=number, title="t", body="b", author="o", labels=[], state="OPEN", url="")
        baton_session = build_poteto_prompt(repo_slug=REPO, issue=issue, mode="plain")
        shared = [line for line in started.rules.splitlines() if not line.startswith("- 작업 폴더:")]
        self.assertGreater(len(shared), 15)
        for line in shared:
            self.assertIn(line, baton_session)
        self.assertIn(f"/wt/ticket-{number}에서 일한다", started.rules)
        self.assertNotRegex(started.rules, r"\{[a-z]+\}")

    def test_start_names_the_branch_after_the_ticket_when_none_is_given(self) -> None:
        fake = FakeGitHub()
        started = self._start(fake)
        self.assertEqual(fake.comments[started.ref.number], [f"브랜치: `ticket/{started.ref.number}`"])

    def test_start_stops_at_a_draft_that_fails_lint(self) -> None:
        fake = FakeGitHub()
        self.draft.write_text(BUG_DRAFT, encoding="utf-8")
        started = self._start(fake)
        self.assertFalse(started.lint.ok)
        self.assertEqual((started.ref.number, fake.labels, self.moves), (0, {}, []))

    def _real_repo(self) -> None:
        origin = Path(self._dir.name) / "origin.git"
        shutil.rmtree(self.repo)
        for args in (
            ["init", "-q", "--bare", "-b", "main", str(origin)],
            ["clone", "-q", str(origin), str(self.repo)],
            ["-C", str(self.repo), "checkout", "-q", "-b", "main"],
            ["-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base"],
            ["-C", str(self.repo), "push", "-q", "origin", "main"],
            ["-C", str(self.repo), "branch", "taken"],
        ):
            subprocess.run(["git", *args], check=True, capture_output=True)

    def test_cli_start_makes_a_worktree_even_without_a_repo_contract(self) -> None:
        self._real_repo()
        fake = FakeGitHub()
        with mock.patch.object(cli, "move_to_ticket_space", self._move):
            code, out, err = run_cli(fake, ["direct", "start", "--repo", str(self.repo), "--file", str(self.draft), "--runner", "herdr"])
        self.assertEqual(code, 0, err)
        folder = self.repo.parent / "repo-wt" / "ticket-50"
        branch = subprocess.run(["git", "-C", str(folder), "branch", "--show-current"], check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(branch, "ticket/50")
        self.assertIn(str(folder), out)

    def test_cli_start_registers_nothing_when_the_branch_exists(self) -> None:
        self._real_repo()
        fake = FakeGitHub()
        code, _, err = run_cli(fake, ["direct", "start", "--repo", str(self.repo), "--file", str(self.draft), "--branch", "taken"])
        self.assertEqual(code, 1)
        self.assertIn("이미 있는 브랜치입니다", err)
        self.assertEqual(fake.labels, {})

    def test_cli_start_can_open_a_new_orca_workspace(self) -> None:
        self._real_repo()
        fake = FakeGitHub()
        with (
            mock.patch.object(cli.OrcaClient, "create_workspace", return_value="/ws/ticket-50") as create,
            mock.patch.object(cli.OrcaClient, "current_workspace", return_value={"path": str(self.repo), "isMainWorktree": True}),
        ):
            code, out, err = run_cli(fake, ["direct", "start", "--repo", str(self.repo), "--file", str(self.draft), "--runner", "orca"])
        self.assertEqual(code, 0, err)
        create.assert_called_once_with(self.repo.resolve(), 50, "합계 줄 누락", "ticket/50")
        self.assertIn("/ws/ticket-50에서 일한다", out)
        self.assertEqual(self.moves, [])

    def test_ask_puts_the_question_on_a_running_ticket_only(self) -> None:
        fake = FakeGitHub()
        fake.add_issue(7, labels=["baton:impl"])
        fake.add_issue(8, labels=["baton:direct"])
        question = Path(self._dir.name) / "q.md"
        for incomplete in ("A와 B 중 무엇? 추천 A", "질문: A와 B 중 무엇?"):
            question.write_text(incomplete, encoding="utf-8")
            self.assertEqual(run_cli(fake, ["ask", f"{REPO}#7", "--file", str(question)])[0], 1)
            self.assertEqual((fake.labels[7], fake.comments[7]), (["baton:impl"], []))
        question.write_text("질문: A와 B 중 무엇?\n추천: A", encoding="utf-8")
        self.assertEqual(run_cli(fake, ["ask", f"{REPO}#7", "--file", str(question)])[0], 0)
        self.assertEqual(fake.labels[7], ["baton:impl", "baton:human", "baton:needs-you"])
        self.assertEqual(fake.comments[7], ["질문: A와 B 중 무엇?\n추천: A"])
        self.assertEqual(run_cli(fake, ["ask", f"{REPO}#8", "--file", str(question)])[0], 1)
        self.assertEqual((fake.labels[8], fake.comments[8]), (["baton:direct"], []))

    def test_finish_leaves_notes_closes_the_issue_and_drops_the_label(self) -> None:
        fake = FakeGitHub()
        fake.add_issue(7, labels=["baton:direct"])
        finish = finish_direct(fake.client(), REPO, 7, pr=12, notes_text=DEPLOY_NOTES)
        self.assertEqual(finish.errors, [])
        self.assertEqual(fake.labels[7], ["baton:notes"])
        self.assertEqual(fake.state[7], "CLOSED")
        self.assertEqual(len(fake.comments[7]), 1)

        again = finish_direct(fake.client(), REPO, 7, pr=12, notes_text=DEPLOY_NOTES)
        self.assertEqual(again.errors, [])
        self.assertEqual(len(fake.comments[7]), 1, "다시 돌려도 댓글을 두 번 남기지 않는다")

    def test_finish_changes_nothing_until_the_pr_is_merged(self) -> None:
        fake = FakeGitHub()
        fake.pr_state = "OPEN"
        fake.add_issue(7, labels=["baton:direct"])
        finish = finish_direct(fake.client(), REPO, 7, pr=12, notes_text=QUIET_NOTES)
        self.assertTrue(any("머지되지 않았습니다" in e for e in finish.errors), finish.errors)
        self.assertEqual((fake.labels[7], fake.comments[7], fake.state[7]), (["baton:direct"], [], "OPEN"))


if __name__ == "__main__":
    unittest.main()

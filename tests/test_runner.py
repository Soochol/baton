from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from baton import cli
from baton.config import ConfigError
from baton.direct import Reuse, reusable_workspace, reuse_workspace
from baton.github import GitClient, GitHubClient
from baton.issue import create_issue_from_file
from baton.orca import OrcaClient
from baton.runner import session_runner
from tests.base import FakeResult
from tests.test_issue import VALID_FEATURE

SLUG = "vally/baton-sandbox"
CHORE = VALID_FEATURE.replace("## 종류\nfeature", "## 종류\nchore")
ORCA_CHAT = {"ORCA_AGENT_SESSION_ID": "99e88376", "ORCA_STRUCTURED_SESSION": "1"}
ORCA_TERMINAL = {"ORCA_TERMINAL_HANDLE": "term_073a", "TERM_PROGRAM": "Orca"}
HERDR = {"HC_TERMINAL_ID": "t5dj", "TERM_PROGRAM": "ghostty"}


class SessionRunnerTest(unittest.TestCase):
    def test_each_kind_of_session_is_recognised(self) -> None:
        for env, runner in ((ORCA_CHAT, "orca"), (ORCA_TERMINAL, "orca"), (HERDR, "herdr"), ({}, "herdr"), ({"ORCA_USER_DATA_PATH": "/x"}, "herdr")):
            with self.subTest(env=env):
                self.assertEqual(session_runner(env), runner)

    def test_a_session_carrying_both_marks_must_choose(self) -> None:
        with self.assertRaisesRegex(ConfigError, "--runner"):
            session_runner({**HERDR, **ORCA_TERMINAL})


class RegisterTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.draft = Path(tmp.name) / "issue.md"
        self.created: list[str] = []

    def _gh(self, cmd: list[str], cwd: Path | None = None) -> FakeResult:
        if cmd[:3] == ["gh", "label", "list"]:
            return FakeResult(0, "[]")
        if cmd[:3] == ["gh", "issue", "create"]:
            self.created = [cmd[i + 1] for i, token in enumerate(cmd) if token == "--label"]
            return FakeResult(0, f"https://github.com/{SLUG}/issues/8\n")
        return FakeResult(0, "")

    def _cli(self, env: dict[str, str], *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("ORCA_", "HC_"))}
        with (
            mock.patch.dict(os.environ, {**clean, **env}, clear=True),
            mock.patch.object(cli, "GitHubClient", lambda: GitHubClient(runner=self._gh)),
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_ticket_runs_where_it_was_filed_unless_told_otherwise(self) -> None:
        self.draft.write_text(VALID_FEATURE, encoding="utf-8")
        create = ("issue", "create", "--repo", SLUG, "--file", str(self.draft))
        for env, extra, on_orca in ((ORCA_CHAT, (), True), (HERDR, (), False), (ORCA_CHAT, ("--runner", "herdr"), False), (HERDR, ("--runner", "orca"), True)):
            with self.subTest(env=env, extra=extra):
                code, out, err = self._cli(env, *create, *extra)
                self.assertEqual(code, 0, err)
                self.assertEqual([label for label in self.created if label.startswith("run:")], ["run:orca" if on_orca else "run:herdr"])
                self.assertIn("띄울 곳: Orca" if on_orca else "띄울 곳: Herdr", out)

    def test_nothing_is_filed_when_the_place_is_unclear(self) -> None:
        self.draft.write_text(VALID_FEATURE, encoding="utf-8")
        code, _, err = self._cli({**HERDR, **ORCA_CHAT}, "issue", "create", "--repo", SLUG, "--file", str(self.draft))
        self.assertNotEqual(code, 0)
        self.assertIn("--runner", err)
        self.assertEqual(self.created, [])

    def test_lint_tells_the_plan_the_person_approves(self) -> None:
        for body, env, plan in ((CHORE, ORCA_CHAT, "흐름 plain · 띄울 곳 Orca"), (VALID_FEATURE, HERDR, "흐름 저장소 기본 · 띄울 곳 Herdr")):
            self.draft.write_text(body, encoding="utf-8")
            self.assertIn(plan, self._cli(env, "issue", "lint", str(self.draft))[1])

    def test_only_a_safe_chore_defaults_to_plain(self) -> None:
        cases = (
            (CHORE, (), ["baton:ready", "lead:plain"]),
            (CHORE, ("poteto",), ["baton:ready", "lead:poteto"]),
            (CHORE.replace("## 위험\n없음", "## 위험\n주문"), (), ["baton:ready"]),
            (VALID_FEATURE, (), ["baton:ready"]),
        )
        for body, lead, labels in cases:
            with self.subTest(labels=labels, lead=lead):
                self.draft.write_text(body, encoding="utf-8")
                _, result = create_issue_from_file(GitHubClient(runner=self._gh), SLUG, self.draft, lead=lead)
                self.assertTrue(result.ok, result.errors)
                self.assertEqual(self.created, labels)


class ReuseWorkspaceTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        origin, self.repo, self.work = root / "origin.git", root / "repo", root / "ws"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.repo)], check=True, capture_output=True)
        self._git(self.repo, "checkout", "-q", "-b", "main")
        self._commit(self.repo)
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "worktree", "add", "-q", "-b", "old", str(self.work), "main")
        self.current: dict[str, object] = {"path": str(self.work), "isMainWorktree": False, "linkedIssue": None}
        self.issue_state = "CLOSED"
        self.pr: list[dict[str, object]] = []

    def _git(self, folder: Path, *args: str) -> str:
        cmd = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args]
        return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()

    def _commit(self, folder: Path) -> str:
        self._git(folder, "commit", "-q", "--allow-empty", "-m", "c")
        return self._git(folder, "rev-parse", "HEAD")

    def _gh(self, cmd: list[str], cwd: Path | None = None) -> FakeResult:
        if cmd[:3] == ["gh", "issue", "view"]:
            return FakeResult(0, json.dumps({"state": self.issue_state, "stateReason": "", "labels": [], "closedAt": ""}))
        return FakeResult(0, json.dumps(self.pr))

    def _reuse(self) -> Reuse | None:
        orca = OrcaClient(runner=lambda cmd, cwd=None: FakeResult(0, json.dumps({"ok": True, "result": {"worktree": self.current}})), orca_bin="o")
        return reusable_workspace(orca, GitClient(), GitHubClient(runner=self._gh), SLUG, self.repo)

    def _merged_pr(self, head: str) -> dict[str, object]:
        return {"number": 3, "url": "", "state": "MERGED", "headRefName": "old", "headRefOid": head, "baseRefName": "main", "title": "", "mergeCommit": None, "mergeable": ""}

    def test_an_untouched_workspace_is_used_as_it_is(self) -> None:
        self.assertEqual(self._reuse(), Reuse(self.work, "old", needs_new_branch=False))

    def test_a_finished_workspace_starts_over_on_a_new_branch(self) -> None:
        self.current["linkedIssue"] = 2
        head = self._commit(self.work)
        self.pr = [self._merged_pr(head)]
        reuse = self._reuse()
        self.assertEqual(reuse, Reuse(self.work, "old", needs_new_branch=True))
        place = reuse_workspace(GitClient(), reuse, "ticket/9")
        self.assertEqual(place.branch, "ticket/9")
        self.assertEqual(self._git(self.work, "branch", "--show-current"), "ticket/9")
        self.assertEqual(self._git(self.work, "rev-parse", "HEAD"), self._git(self.repo, "rev-parse", "origin/main"))

    def test_work_that_is_not_finished_is_left_alone(self) -> None:
        def dirty() -> None:
            (self.work / "draft.txt").write_text("x", encoding="utf-8")

        def commits_without_pr() -> None:
            self._commit(self.work)

        def commits_after_merge() -> None:
            self.current["linkedIssue"] = 2
            self.pr = [self._merged_pr(self._commit(self.work))]
            self._commit(self.work)

        def open_issue() -> None:
            self.current["linkedIssue"], self.issue_state = 2, "OPEN"

        def main_checkout() -> None:
            self.current.update(path=str(self.repo), isMainWorktree=True)

        for arrange in (dirty, commits_without_pr, commits_after_merge, open_issue, main_checkout):
            with self.subTest(arrange.__name__):
                self.setUp()
                arrange()
                self.assertIsNone(self._reuse())


if __name__ == "__main__":
    unittest.main()

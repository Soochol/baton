from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from baton import cli
from baton.github import GitClient, GitHubClient
from baton.hc import HcClient
from baton.landing import RETURNED, load_landing
from baton.notes import HUMAN_NOTES_MARKER
from baton.orca import OrcaClient
from baton.tick import run_tick
from tests.base import FakeResult, IsolatedTickTestCase
from tests.test_notes import DEPLOY_NOTES, QUIET_NOTES
from tests.test_orca import FakeOrca
from tests.test_poteto import _make_issue

SLUG = "vally/baton-sandbox"


class LandingTest(IsolatedTickTestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.origin = self.root / "origin.git"
        self.repo = self.root / "baton-sandbox"
        self.work = self.root / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True, capture_output=True)
        self.git(self.repo, "checkout", "-q", "-b", "main")
        self.set_config('method = "queue"')
        self.commit(self.repo, "base.txt")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "worktree", "add", "-q", "-b", "fix/total", str(self.work), "main")
        self.head = self.commit(self.work, "fix.txt")
        self.git(self.work, "push", "-q", "origin", "fix/total")

        self.projects = self.root / "projects.toml"
        self.projects.write_text(f'[[project]]\npath = "{self.repo}"\n', encoding="utf-8")
        self.notes = self.root / "notes.md"
        self.notes.write_text(QUIET_NOTES, encoding="utf-8")
        self.issue = _make_issue(7, labels=["baton:direct"])
        self.pr = {
            "number": 12, "url": "", "state": "OPEN", "headRefName": "fix/total", "headRefOid": self.head,
            "baseRefName": "main", "title": "합계", "mergeCommit": None, "mergeable": "MERGEABLE", "labels": [],
        }
        self.checks: list[dict[str, str]] = []
        self.comments: list[str] = []
        self.terminals: dict[str, dict[str, object]] = {}
        self.sent: list[tuple[str, str]] = []
        self.prompts: list[str] = []
        self.send_works = True
        self.fail_close_once = False
        self.fail_unlabel_once = False
        self.orca = FakeOrca()

    def git(self, cwd: Path, *args: str) -> str:
        cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
        return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, cwd: Path, name: str) -> str:
        (cwd / name).write_text(name, encoding="utf-8")
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-q", "-m", name)
        return self.git(cwd, "rev-parse", "HEAD")

    def set_config(self, merge: str) -> None:
        text = f'[lead]\nmode = "poteto"\n[checks]\nrequired = ["ci-ok"]\n[merge]\n{merge}\n'
        (self.repo / "baton.toml").write_text(text, encoding="utf-8")

    def labels(self) -> set[str]:
        return {label["name"] for label in self.issue["labels"]}  # type: ignore[attr-defined]

    def pr_labels(self) -> set[str]:
        return {label["name"] for label in self.pr["labels"]}  # type: ignore[attr-defined]

    def terminal(self, *, pid: int | None, cwd: Path | None = None, **labels: str) -> None:
        self.terminals["t1"] = {
            "address": "t1", "name": None, "state": "live", "status": {"state": "idle"}, "labels": labels,
            "cwd": str(cwd or self.repo), "foreground": {"pid": pid, "cwd": str(cwd or self.repo)},
        }

    def runner(self, cmd: list[str], cwd: Path | None = None) -> FakeResult:
        if cmd[0] == "git":
            res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
            return FakeResult(res.returncode, res.stdout, res.stderr)
        if cmd[0] == "timeout":
            if not self.send_works:
                return FakeResult(124)
            self.sent.append((cmd[-2], cmd[-1]))
            return FakeResult(0, "{}")
        if cmd[:2] == ["hc", "ls"]:
            return FakeResult(0, json.dumps({"terminals": list(self.terminals.values())}))
        if cmd[:2] == ["hc", "get"]:
            found = self.terminals.get(cmd[-1])
            return FakeResult(0, json.dumps(found)) if found else FakeResult(3)
        if cmd[:2] == ["hc", "run"]:
            self.prompts.append(Path(cmd[-1]).read_text(encoding="utf-8"))
            return FakeResult(0, json.dumps({"address": "t9"}))
        if cmd[:3] == ["gh", "repo", "view"]:
            return FakeResult(0, json.dumps({"nameWithOwner": SLUG, "owner": {"login": "vally"}}))
        if cmd[:3] == ["gh", "label", "list"]:
            return FakeResult(0, json.dumps([{"name": "baton:land"}]))
        if cmd[:3] == ["gh", "issue", "list"]:
            state, label = cmd[cmd.index("--state") + 1], cmd[cmd.index("--label") + 1]
            shown = state in ("all", str(self.issue["state"]).lower()) and label in self.labels()
            return FakeResult(0, json.dumps([self.issue] if shown else []))
        if cmd[:3] == ["gh", "issue", "view"]:
            return FakeResult(0, json.dumps({**self.issue, "stateReason": "COMPLETED", "closedAt": ""}))
        if cmd[:3] == ["gh", "issue", "close"]:
            if self.fail_close_once:
                self.fail_close_once = False
                return FakeResult(1, "", "HTTP 502")
            self.issue["state"] = "CLOSED"
            return FakeResult(0)
        if cmd[:3] in (["gh", "issue", "edit"], ["gh", "pr", "edit"]):
            if self.fail_unlabel_once and "--remove-label" in cmd:
                self.fail_unlabel_once = False
                return FakeResult(1, "", "HTTP 502")
            target = self.issue if cmd[1] == "issue" else self.pr
            names = {label["name"] for label in target["labels"]}  # type: ignore[attr-defined]
            names |= {cmd[i + 1] for i, token in enumerate(cmd) if token == "--add-label"}
            names -= {cmd[i + 1] for i, token in enumerate(cmd) if token == "--remove-label"}
            target["labels"] = [{"name": name} for name in sorted(names)]
            return FakeResult(0)
        if cmd[:3] == ["gh", "pr", "view"]:
            return FakeResult(0, json.dumps({**self.pr, "statusCheckRollup": self.checks}))
        if cmd[:3] == ["gh", "pr", "merge"]:
            self.assertEqual(cmd[-1], self.head)
            self.pr["state"] = "MERGED"
            return FakeResult(0)
        if cmd[:2] == ["gh", "api"] and "/comments" in cmd[4]:
            if "POST" in cmd:
                self.comments.append(cmd[-1].removeprefix("body="))
                return FakeResult(0, json.dumps({"id": len(self.comments)}))
            return FakeResult(0, json.dumps([{"id": i, "body": body} for i, body in enumerate(self.comments)]))
        return FakeResult(0, "[]" if cmd[:2] == ["gh", "api"] else "{}")

    def land(self, *, cwd: Path | None = None, terminal: str = "t1") -> tuple[int, str]:
        err = io.StringIO()
        before = Path.cwd()
        os.chdir(cwd or self.work)
        try:
            with (
                mock.patch.object(cli, "GitHubClient", lambda: GitHubClient(runner=self.runner)),
                mock.patch.object(cli, "GitClient", lambda: GitClient(runner=self.runner)),
                mock.patch.object(cli, "HcClient", lambda: HcClient(runner=self.runner)),
                mock.patch.object(cli, "OrcaClient", lambda: OrcaClient(runner=self.orca, orca_bin="orca")),
                mock.patch.object(cli, "load_projects", lambda: cli_projects(self.projects)),
                mock.patch.dict(os.environ, {"HC_TERMINAL_ID": terminal}),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err),
            ):
                return cli.main(["land", f"{SLUG}#7", "--pr", "12", "--notes", str(self.notes)]), err.getvalue()
        finally:
            os.chdir(before)

    def tick(self, *, dry_run: bool = False) -> list[str]:
        self.err = io.StringIO()
        decisions = run_tick(
            dry_run=dry_run, projects_path=self.projects, gh=GitHubClient(runner=self.runner), git=GitClient(runner=self.runner),
            hc=HcClient(runner=self.runner), orca=OrcaClient(runner=self.orca, orca_bin="orca"), out=io.StringIO(), err=self.err,
            tab_rename_sleep_fn=lambda _: None,
        )
        return [d.action for d in decisions if d.stage == "baton:land"]

    def eject(self) -> list[str]:
        self.pr["labels"] = []
        self.assertEqual(self.tick(), ["skip"], "라벨이 한 번 안 보인 것만으로 돌려주지 않는다")
        return self.tick()

    def branches(self) -> str:
        return self.git(self.repo, "branch", "-a", "--format=%(refname:short)") + self.git(self.origin, "branch", "--format= origin:%(refname:short)")

    def test_merged_ticket_is_settled_without_its_session(self) -> None:
        self.terminal(pid=100)
        self.notes.write_text(DEPLOY_NOTES, encoding="utf-8")
        self.assertEqual(self.land(), (0, ""))
        self.assertEqual(self.labels(), {"baton:land"})
        self.assertEqual(self.pr_labels(), {"queue"})
        self.assertEqual(self.tick(), ["skip"])
        self.assertEqual(self.comments, [])

        self.pr["state"] = "MERGED"
        self.assertEqual(self.tick(dry_run=True), ["would_settle"])
        self.assertTrue(self.work.exists())
        self.assertEqual(self.tick(), ["settle"])
        self.assertEqual(self.issue["state"], "CLOSED")
        self.assertEqual(self.labels(), {"baton:notes"})
        self.assertEqual(len(self.comments), 1)
        self.assertIn(HUMAN_NOTES_MARKER, self.comments[0])
        self.assertFalse(self.work.exists())
        self.assertNotIn("fix/total", self.branches())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.tick(), [])

    def test_settling_resumes_where_it_failed(self) -> None:
        self.land()
        self.pr["state"] = "MERGED"
        self.fail_close_once = True
        self.assertEqual(self.tick(), [])
        self.assertIn("다음 tick에 다시", self.err.getvalue())
        self.assertEqual(self.tick(), ["settle"])
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(self.issue["state"], "CLOSED")

    def test_a_kept_folder_is_reported_once_even_when_settling_restarts(self) -> None:
        self.land()
        (self.work / "draft.txt").write_text("초안", encoding="utf-8")
        self.pr["state"] = "MERGED"
        self.fail_unlabel_once = True
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.tick(), ["settle"])
        self.assertEqual(sum("지우지 않았습니다" in body for body in self.comments), 1)

    def test_ejected_pr_goes_back_to_the_running_session(self) -> None:
        self.terminal(pid=100)
        self.land()
        self.assertEqual(self.eject(), ["return"])
        self.assertEqual([target for target, _ in self.sent], ["t1"])
        self.assertIn("PR #12", self.sent[0][1])
        self.assertEqual(self.labels(), {"baton:direct"})
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.tick(), [], "돌려준 뒤에는 다시 넘길 때까지 건드리지 않는다")
        self.assertEqual(self.land(), (0, ""))
        self.assertEqual(self.labels(), {"baton:land"})
        self.assertEqual(load_landing("baton-sandbox", 7).ejections, 1)

    def test_a_shell_left_behind_by_the_session_gets_no_message(self) -> None:
        self.terminal(pid=100)
        self.land()
        self.terminal(pid=200)
        self.assertEqual(self.eject(), ["relay"])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.labels(), {"baton:impl"})
        self.assertIn("이어받음", self.prompts[0])
        self.assertIn("브랜치 fix/total와 PR #12", self.prompts[0])
        self.assertIn(str(self.work), self.prompts[0])

    def test_a_message_that_does_not_arrive_is_sent_again(self) -> None:
        self.terminal(pid=100)
        self.land()
        self.send_works = False
        self.assertEqual(self.eject(), ["skip"])
        self.send_works = True
        self.assertEqual(self.tick(), ["return"])
        self.assertEqual(len(self.sent), 1)

    def test_an_ejected_baton_session_is_told_directly(self) -> None:
        self.issue["labels"] = [{"name": "baton:impl"}]
        self.terminal(pid=100, **{"harness.ticket": f"{SLUG}#7", "harness.role": "lead", "harness.mode": "poteto"})
        self.land(terminal="")
        self.assertEqual(self.eject(), ["return"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.labels(), {"baton:impl"})

    def test_third_return_asks_a_human(self) -> None:
        self.terminal(pid=100)
        for expected in ("return", "return", "ask"):
            self.land()
            self.assertEqual(self.eject(), [expected])
        self.assertEqual(self.labels(), {"baton:impl", "baton:human", "baton:needs-you"})
        self.assertIn("3번째", self.comments[-1])
        self.assertEqual(load_landing("baton-sandbox", 7).state, RETURNED)

    def test_closed_pr_asks_a_human(self) -> None:
        self.land()
        self.pr["state"] = "CLOSED"
        self.assertEqual(self.tick(), ["ask"])
        self.assertIn("baton:human", self.labels())

    def test_a_different_merged_commit_keeps_the_work_and_warns(self) -> None:
        self.land()
        self.pr.update(state="MERGED", headRefOid="f" * 40)
        self.assertEqual(self.tick(), ["settle"])
        self.assertIn("ffffffff", self.comments[0])
        self.assertEqual(self.labels(), {"baton:notes"})
        self.assertTrue(self.work.exists())
        self.assertIn("fix/total", self.branches())

    def test_unsaved_or_occupied_folders_are_kept(self) -> None:
        for reason in ("dirty", "ahead", "occupied"):
            with self.subTest(reason):
                self.setUp()
                self.land()
                if reason == "dirty":
                    (self.work / "draft.txt").write_text("초안", encoding="utf-8")
                elif reason == "ahead":
                    self.commit(self.work, "later.txt")
                else:
                    self.terminal(pid=300, cwd=self.work)
                self.pr["state"] = "MERGED"
                self.assertEqual(self.tick(), ["settle"])
                self.assertTrue(self.work.exists())
                self.assertIn("지우지 않았습니다", self.comments[-1])
                self.assertIn("fix/total", self.git(self.repo, "branch"))
                self.assertEqual(self.issue["state"], "CLOSED")

    def test_the_main_checkout_is_never_removed(self) -> None:
        self.git(self.repo, "worktree", "remove", str(self.work))
        self.git(self.repo, "checkout", "-q", "fix/total")
        self.assertEqual(self.land(cwd=self.repo), (0, ""))
        self.pr["state"] = "MERGED"
        self.assertEqual(self.tick(), ["settle"])
        self.assertTrue((self.repo / "fix.txt").exists())
        self.assertIn("fix/total", self.git(self.repo, "branch"))

    def test_land_refuses_unfinished_work(self) -> None:
        self.commit(self.work, "unpushed.txt")
        code, err = self.land()
        self.assertEqual(code, 1)
        self.assertIn("push한 뒤", err)
        self.assertEqual((self.labels(), self.pr_labels()), ({"baton:direct"}, set()))
        self.git(self.work, "reset", "-q", "--hard", self.head)
        self.notes.write_text(QUIET_NOTES.replace("- 후속 이슈: 없음\n", ""), encoding="utf-8")
        self.assertIn("후속 이슈", self.land()[1])
        self.notes.write_text(QUIET_NOTES, encoding="utf-8")
        self.issue["labels"] = [{"name": "baton:ready"}]
        self.assertIn("진행 중인 티켓이 아닙니다", self.land()[1])

    def test_direct_repositories_are_merged_once_checks_pass(self) -> None:
        self.set_config('method = "direct"')
        self.land()
        self.assertEqual(self.pr_labels(), set())
        self.assertEqual(self.tick(), ["skip"])
        self.checks = [{"name": "ci-ok", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        self.assertEqual(self.tick(), ["merge"])
        self.assertEqual(self.tick(), ["settle"])

    def test_a_rerun_check_counts_by_its_latest_result(self) -> None:
        self.set_config('method = "direct"')
        self.land()
        self.checks = [
            {"name": "ci-ok", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-12-14T02:00:00Z"},
            {"name": "ci-ok", "status": "COMPLETED", "conclusion": "FAILURE", "completedAt": "2026-12-14T01:00:00Z"},
        ]
        self.tick()
        self.assertEqual(self.pr["state"], "MERGED")

    def test_direct_repositories_return_failed_checks(self) -> None:
        self.set_config('method = "direct"')
        self.terminal(pid=100)
        self.land()
        self.checks = [{"name": "ci-ok", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.assertEqual(self.tick(), ["return"])

    def test_orca_workspace_with_a_chat_is_told_and_then_kept(self) -> None:
        self.orca.worktrees = [{"id": "w1", "path": str(self.work), "linkedIssue": 7}]
        self.orca.agents = [{"worktreeId": "w1", "kind": "chat", "orcaSessionId": "chat-a", "state": "idle"}]
        self.land(terminal="")
        self.assertEqual(self.eject(), ["return"])
        self.assertEqual(self.orca.named("agent", "send")[0][2], "chat-a")
        self.land(terminal="")
        self.pr["state"] = "MERGED"
        self.assertEqual(self.tick(), ["settle"])
        self.assertTrue(self.work.exists())
        self.assertEqual(self.orca.named("worktree", "rm"), [])
        statuses = [call[call.index("--workspace-status") + 1] for call in self.orca.named("worktree", "set")]
        self.assertEqual(statuses, ["in-review", "in-review", "completed"])
        self.assertIn("12", self.orca.named("worktree", "set")[0])


def cli_projects(path: Path):
    from baton.config import load_projects

    return load_projects(path)

from __future__ import annotations

import io
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from baton.config import LeadConfig
from baton.github import ExternalCommandError, GitHubClient, Issue
from baton.hc import HcClient
from baton.issue import create_issue_from_file
from baton.orca import SESSION_FILE, OrcaClient, link_direct_workspace, resolve_orca_bin
from baton.tick import POTETO_HUMAN_ANSWERED_MESSAGE, POTETO_RESUME_NOTE, collect_status, run_tick
from tests.base import IsolatedTickTestCase
from tests.test_harness import FakeResult
from tests.test_issue import VALID_FEATURE
from tests.test_poteto import _extract_flag_values, _make_issue

SLUG = "vally/baton-sandbox"


class FakeOrca:
    def __init__(self) -> None:
        self.down = False
        self.dirty = False
        self.lose_create_reply = False
        self.repos: list[dict[str, object]] = []
        self.worktrees: list[dict[str, object]] = []
        self.agents: list[dict[str, object]] = []
        self.calls: list[list[str]] = []

    def named(self, *verb: str) -> list[list[str]]:
        return [call for call in self.calls if tuple(call[: len(verb)]) == verb]

    def _start_chat(self, worktree_id: str) -> dict[str, object]:
        session_id = f"chat-{len(self.named('worktree', 'create')) + len(self.named('agent', 'launch'))}"
        self.agents.append({"orcaSessionId": session_id, "kind": "chat", "state": "working", "worktreeId": worktree_id})
        return {"outcome": {"kind": "structured", "sessionId": session_id}}

    def __call__(self, cmd: list[str], cwd: Path | None = None) -> FakeResult:
        args = cmd[1:]
        self.calls.append(args)
        if self.down:
            return FakeResult(1, json.dumps({"ok": False, "error": {"message": "Orca is not running"}}))
        ok = lambda result: FakeResult(0, json.dumps({"ok": True, "result": result}))
        verb = tuple(args[:2])
        if verb == ("repo", "list"):
            return ok({"repos": self.repos})
        if verb == ("repo", "add"):
            self.repos.append({"path": args[3]})
            return ok({})
        if verb == ("agent", "models"):
            return ok({"models": [{"id": "gemini-4-hydrogen"}]})
        if verb == ("agent", "list"):
            return ok({"agents": self.agents, "truncated": False})
        if verb == ("worktree", "list"):
            return ok({"worktrees": self.worktrees})
        if verb == ("worktree", "create"):
            path = f"/ws/{_extract_flag_values(args, '--name')[0]}"
            worktree = {"id": f"repo::{path}", "path": path, "linkedIssue": int(_extract_flag_values(args, "--issue")[0])}
            self.worktrees.append(worktree)
            launch = self._start_chat(str(worktree["id"]))
            if self.lose_create_reply:
                self.lose_create_reply = False
                return FakeResult(1, "", "runtime_timeout")
            return ok({"worktree": worktree, "launch": launch})
        if verb == ("agent", "launch"):
            return ok(self._start_chat(_extract_flag_values(args, "--worktree")[0].removeprefix("id:")))
        if verb == ("worktree", "rm"):
            if self.dirty:
                return FakeResult(1, json.dumps({"ok": False, "error": {"message": "Worktree has uncommitted changes"}}))
            worktree_id = _extract_flag_values(args, "--worktree")[0].removeprefix("id:")
            self.worktrees = [w for w in self.worktrees if w["id"] != worktree_id]
            self.agents = [a for a in self.agents if a["worktreeId"] != worktree_id]
            return ok({"removed": True})
        return ok({})


class OrcaTickTest(IsolatedTickTestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "baton-sandbox"
        self.repo.mkdir()
        self.set_lead('mode = "poteto"')
        self.projects = self.root / "projects.toml"
        self.projects.write_text(f'[[project]]\npath = "{self.repo}"\n', encoding="utf-8")
        self.state = self.root / "state"
        self.orca = FakeOrca()
        self.issues: list[dict[str, object]] = []
        self.comments: list[str] = []
        self.hc_runs: list[list[str]] = []
        self.fail_label_edit = False

    def set_lead(self, lines: str) -> None:
        (self.repo / "baton.toml").write_text(f"[lead]\n{lines}\n", encoding="utf-8")

    def add_issue(self, number: int, *labels: str, state: str = "OPEN") -> dict[str, object]:
        issue = _make_issue(number, labels=list(labels), state=state)
        self.issues.append(issue)
        return issue

    def labels(self, number: int) -> set[str]:
        issue = next(i for i in self.issues if i["number"] == number)
        return {label["name"] for label in issue["labels"]}  # type: ignore[attr-defined]

    def set_labels(self, number: int, *labels: str) -> None:
        next(i for i in self.issues if i["number"] == number)["labels"] = [{"name": name} for name in labels]

    def runner(self, cmd: list[str], cwd: Path | None = None) -> FakeResult:
        if cmd[:2] == ["hc", "ls"]:
            return FakeResult(0, json.dumps({"terminals": []}))
        if cmd[:2] == ["hc", "run"]:
            self.hc_runs.append(cmd)
            return FakeResult(0, json.dumps({"address": "t-1"}))
        if cmd[:3] == ["gh", "repo", "view"]:
            return FakeResult(0, json.dumps({"nameWithOwner": SLUG, "owner": {"login": "vally"}}))
        if cmd[:3] == ["gh", "issue", "list"]:
            state, label = cmd[cmd.index("--state") + 1], cmd[cmd.index("--label") + 1]
            return FakeResult(
                0,
                json.dumps([i for i in self.issues if state in ("all", str(i["state"]).lower()) and label in self.labels(int(str(i["number"])))]),
            )
        if cmd[:3] == ["gh", "issue", "view"]:
            issue = next(i for i in self.issues if str(i["number"]) == cmd[3])
            return FakeResult(0, json.dumps({**issue, "stateReason": "NOT_PLANNED", "closedAt": "2026-12-14T02:00:00Z"}))
        if cmd[:3] == ["gh", "issue", "edit"]:
            if self.fail_label_edit:
                return FakeResult(1, "", "label edit failed")
            number = int(cmd[3])
            updated = (self.labels(number) - set(_extract_flag_values(cmd, "--remove-label"))) | set(_extract_flag_values(cmd, "--add-label"))
            self.set_labels(number, *updated)
            return FakeResult(0, "")
        if cmd[:2] == ["gh", "api"]:
            return FakeResult(0, "[]")
        if cmd[:3] == ["gh", "issue", "comment"]:
            self.comments.append(" ".join(cmd))
            return FakeResult(0, "")
        return FakeResult(1, "", f"unexpected: {cmd}")

    def tick(self, *, dry_run: bool = False) -> dict[int, tuple[str, str]]:
        decisions = run_tick(
            dry_run=dry_run,
            projects_path=self.projects,
            issues_root=self.state,
            gh=GitHubClient(runner=self.runner),
            hc=HcClient(runner=self.runner),
            orca=OrcaClient(runner=self.orca, orca_bin="orca-ide"),
            out=io.StringIO(),
            err=io.StringIO(),
            tab_rename_sleep_fn=lambda _: None,
        )
        return {d.issue_number: (d.action, d.reason) for d in decisions}

    def test_only_labeled_ticket_runs_in_orca_and_later_ticks_do_not_start_it_again(self) -> None:
        self.add_issue(1, "baton:ready", "run:orca")
        self.add_issue(2, "baton:ready")

        self.assertEqual(self.tick(dry_run=True)[1][0], "would_launch")
        self.assertEqual(self.orca.calls, [])

        self.assertEqual({n: a for n, (a, _) in self.tick().items()}, {1: "launch", 2: "launch"})
        create = self.orca.named("worktree", "create")[0]
        self.assertEqual(_extract_flag_values(create, "--repo"), [f"path:{self.repo}"])
        self.assertEqual(_extract_flag_values(create, "--issue"), ["1"])
        self.assertEqual(_extract_flag_values(create, "--agent"), ["claude"])
        prompt = _extract_flag_values(create, "--prompt")[0]
        self.assertTrue(prompt.startswith("/pstack:poteto-mode\n"))
        self.assertIn("다른 worktree를 만들지 않는다", prompt)
        self.assertEqual(self.labels(1), {"baton:impl", "run:orca"})
        self.assertEqual(len(self.hc_runs), 1)
        self.assertIn(f"harness.ticket={SLUG}#2", self.hc_runs[0])

        self.assertEqual(self.tick()[1], ("skip", "poteto 세션 진행 중"))
        self.assertEqual(len(self.orca.named("worktree", "create")), 1)

    def test_lost_create_reply_adopts_the_session_that_started(self) -> None:
        self.add_issue(1, "baton:ready", "run:orca")
        self.orca.lose_create_reply = True
        self.assertEqual(self.tick()[1][0], "skip")
        self.assertIn("baton:ready", self.labels(1))
        self.assertEqual(self.tick()[1][0], "launch")
        self.assertEqual(len(self.orca.agents), 1)

    def test_answer_goes_to_the_open_chat_and_a_closed_chat_is_restarted_in_place(self) -> None:
        self.add_issue(1, "baton:ready", "run:orca")
        self.tick()
        self.set_labels(1, "baton:impl", "baton:human", "run:orca")
        self.tick()
        self.set_labels(1, "baton:impl", "run:orca")
        self.assertEqual(self.tick()[1][0], "resume")
        self.assertEqual(self.orca.named("agent", "send"), [["agent", "send", "chat-1", POTETO_HUMAN_ANSWERED_MESSAGE, "--json"]])
        self.assertEqual(self.tick()[1][0], "skip")

        self.set_labels(1, "baton:impl", "baton:human", "run:orca")
        self.tick()
        self.orca.agents.clear()
        self.set_labels(1, "baton:impl", "run:orca")
        self.assertEqual(self.tick()[1][0], "launch")
        launch = self.orca.named("agent", "launch")[0]
        self.assertEqual(_extract_flag_values(launch, "--worktree"), ["id:repo::/ws/baton-1"])
        self.assertIn(POTETO_RESUME_NOTE, _extract_flag_values(launch, "--prompt")[0])
        self.assertEqual(len(self.orca.named("worktree", "create")), 1)

    def test_orca_down_leaves_its_tickets_alone_and_herdr_tickets_still_run(self) -> None:
        self.add_issue(1, "baton:ready", "run:orca")
        self.tick()
        self.orca.down = True
        self.add_issue(2, "baton:ready")
        self.add_issue(3, "baton:ready", "run:orca")
        self.set_labels(1, "baton:impl", "run:orca")
        result = self.tick()
        self.assertEqual(result[1], ("skip", "Orca에 연결하지 못함"))
        self.assertEqual(result[2][0], "launch")
        self.assertEqual(result[3][0], "skip")
        self.assertIn("baton:ready", self.labels(3))

        self.issues[0]["state"] = "CLOSED"
        self.assertEqual(self.tick()[1][0], "skip")
        self.assertTrue((self.state / "baton-sandbox" / "1" / SESSION_FILE).exists())

    def test_closed_ticket_removes_workspace_but_keeps_one_with_unsaved_files(self) -> None:
        for number in (1, 2):
            self.add_issue(number, "baton:ready", "run:orca")
        self.tick()
        self.issues[0]["state"] = "CLOSED"
        self.assertEqual(self.tick()[1][0], "cleanup")
        self.assertEqual([w["linkedIssue"] for w in self.orca.worktrees], [2])

        self.orca.dirty = True
        self.issues[1]["state"] = "CLOSED"
        self.assertEqual(self.tick()[2][0], "cleanup")
        self.assertEqual(len(self.orca.worktrees), 1)
        self.assertEqual(_extract_flag_values(self.orca.named("worktree", "set")[-1], "--workspace-status"), ["completed"])
        self.assertFalse(any("--force" in call for call in self.orca.calls))
        self.assertEqual(self.tick(), {})

    def test_failed_label_change_takes_the_started_session_down(self) -> None:
        self.add_issue(1, "baton:ready", "run:orca")
        self.fail_label_edit = True
        with self.assertRaises(ExternalCommandError):
            self.tick()
        self.assertEqual(self.orca.worktrees, [])
        self.fail_label_edit = False
        self.assertEqual(self.tick()[1][0], "launch")

    def test_agy_lead_launches_with_separate_effort_and_an_unknown_model_is_refused(self) -> None:
        self.set_lead('mode = "poteto"\nagent = "agy"\nmodel = "gemini-4-gone-high"')
        self.add_issue(1, "baton:ready", "run:orca")
        action, reason = self.tick()[1]
        self.assertEqual(action, "skip")
        self.assertIn("이 계정에서 지금 쓸 수 없는 agy 모델입니다: gemini-4-gone-high", reason)
        self.assertEqual(self.orca.worktrees, [])
        self.assertIn("baton:ready", self.labels(1))

        self.set_lead('mode = "poteto"\nagent = "agy"\nmodel = "gemini-4-hydrogen-high"')
        self.assertEqual(self.tick()[1][0], "launch")
        create = self.orca.named("worktree", "create")[0]
        self.assertEqual(_extract_flag_values(create, "--agent"), ["antigravity"])
        self.assertEqual(_extract_flag_values(create, "--model"), ["gemini-4-hydrogen"])
        self.assertEqual(_extract_flag_values(create, "--effort"), ["high"])
        self.assertTrue(_extract_flag_values(create, "--prompt")[0].startswith("/poteto-mode\n"))

    def test_script_lead_is_skipped_with_a_reason(self) -> None:
        self.add_issue(1, "baton:ready", "run:orca")
        self.set_lead('mode = "script"')
        self.assertEqual(self.tick()[1], ("skip", "script 리드는 Orca에서 돌리지 않음"))
        self.assertEqual(self.orca.calls, [])

    def test_status_shows_the_orca_session(self) -> None:
        self.add_issue(1, "baton:ready", "run:orca")
        self.tick()
        self.orca.agents[0]["state"] = "waiting"
        rows = collect_status(
            projects_path=self.projects,
            issues_root=self.state,
            gh=GitHubClient(runner=self.runner),
            hc=HcClient(runner=self.runner),
            orca=OrcaClient(runner=self.orca, orca_bin="orca-ide"),
            out=io.StringIO(),
        )
        self.assertIn("blocked", rows[0]["lead"])
        self.assertIn("Orca", rows[0]["lead"])
        self.assertEqual(rows[0]["human_turn"], "예")


class OrcaClientTest(IsolatedTickTestCase):
    def test_followup_of_an_orca_ticket_also_runs_on_orca(self) -> None:
        created: list[list[str]] = []
        origin_labels: list[dict[str, str]] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:3] == ["gh", "issue", "view"]:
                return FakeResult(0, json.dumps({**_make_issue(40, labels=[]), "labels": origin_labels}))
            if cmd[:3] == ["gh", "label", "list"]:
                return FakeResult(0, json.dumps([{"name": "run:orca"}]))
            if cmd[:3] == ["gh", "issue", "create"]:
                created.append(cmd)
                return FakeResult(0, f"https://github.com/{SLUG}/issues/41\n")
            return FakeResult(1, "", f"unexpected: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "draft.md"
            draft.write_text(VALID_FEATURE, encoding="utf-8")
            create_issue_from_file(GitHubClient(runner=runner), SLUG, draft, origin=40)
            origin_labels.append({"name": "run:orca"})
            create_issue_from_file(GitHubClient(runner=runner), SLUG, draft, origin=40)
        self.assertNotIn("run:orca", created[0])
        self.assertIn("run:orca", created[1])

    def test_new_workspace_is_tied_to_the_issue_without_starting_a_chat(self) -> None:
        orca = FakeOrca()
        folder = OrcaClient(runner=orca, orca_bin="o").create_workspace(Path("/repo"), 9, "합계", "fix/total")
        create = orca.named("worktree", "create")[0]
        self.assertEqual(folder, "/ws/ticket-9")
        self.assertEqual(_extract_flag_values(create, "--issue"), ["9"])
        self.assertEqual(_extract_flag_values(create, "--branch"), ["fix/total"])
        self.assertEqual(_extract_flag_values(create, "--base-branch"), ["origin/main"])
        self.assertNotIn("--agent", create)

    def test_a_terminal_session_in_the_workspace_is_not_doubled(self) -> None:
        orca = FakeOrca()
        orca.worktrees.append({"id": "w", "path": "/ws/baton-4", "linkedIssue": 4})
        orca.agents.append({"kind": "terminal", "worktreeId": "w"})
        issue = Issue(number=4, title="t", body="", author="", labels=[], state="open", url="")
        with self.assertRaises(ExternalCommandError):
            OrcaClient(runner=orca, orca_bin="o").launch(Path("/repo"), issue, LeadConfig(mode="poteto"), "p")
        self.assertEqual(orca.named("agent", "launch"), [])

    def test_the_screen_reader_named_orca_is_never_picked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reader = Path(tmp) / "orca"
            reader.write_text("#!/bin/sh\n", encoding="utf-8")
            reader.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": tmp, "BATON_ORCA_BIN": ""}):
                self.assertEqual(resolve_orca_bin(), "orca-ide")
                cli = self.fake_home / ".local" / "bin" / "orca-ide"
                cli.parent.mkdir(parents=True)
                cli.write_text("#!/bin/sh\n", encoding="utf-8")
                cli.chmod(0o755)
                self.assertEqual(resolve_orca_bin(), str(cli))

    def test_direct_reports_a_missing_orca_instead_of_failing(self) -> None:
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent", "BATON_ORCA_BIN": ""}):
            self.assertIn("연결하지 못했습니다", link_direct_workspace(Path("/repo"), 7, "합계 줄"))

    def test_runner_option_creates_and_attaches_the_label(self) -> None:
        cmds: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            cmds.append(cmd)
            if cmd[:3] == ["gh", "label", "list"]:
                return FakeResult(0, "[]")
            if cmd[:3] == ["gh", "issue", "create"]:
                return FakeResult(0, f"https://github.com/{SLUG}/issues/8\n")
            return FakeResult(0, "")

        draft = self.fake_home / "issue.md"
        draft.write_text(VALID_FEATURE if VALID_FEATURE.startswith("# ") else f"# 합계 줄\n\n{VALID_FEATURE}", encoding="utf-8")
        ref, result = create_issue_from_file(GitHubClient(runner=runner), SLUG, draft, runner="orca")
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(ref.number, 8)
        self.assertTrue(any(cmd[:4] == ["gh", "label", "create", "run:orca"] for cmd in cmds))
        self.assertIn("run:orca", " ".join(next(cmd for cmd in cmds if cmd[:3] == ["gh", "issue", "create"])))

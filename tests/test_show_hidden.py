from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path

from baton.github import GitHubClient
from baton.hc import HcClient
from baton.tick import run_tick
from tests.base import FakeResult, IsolatedTickTestCase
from tests.test_issue import VALID_FEATURE

SLUG = "vally/sandbox"


class Desk:
    """hc, herdr-app, gh를 흉내 낸다. 라벨과 space를 기억해 여러 tick을 이어 돌린다."""

    def __init__(self, stage: str, labels: dict[str, str] | None, spaces: list[dict], window: bool = True) -> None:
        self.stage, self.labels, self.spaces, self.window = stage, labels, spaces, window
        self.calls: list[list[str]] = []

    def made(self) -> list[str]:
        return [json.loads(c[3])["name"] for c in self.calls if c[:3] == ["herdr-app", "do", "space.new"]]

    def attach(self, labels: dict[str, str]) -> None:
        for space in self.spaces:
            if space["id"] == labels.get("herdr.space"):
                space["tabs"].append({"id": "tb-lead", "terminals": [{"terminal": "t1"}]})

    def terminal(self) -> dict:
        return {"address": "t1", "state": "live", "status": {"state": "working"}, "labels": self.labels}

    def __call__(self, cmd: list[str], cwd: Path | None = None) -> FakeResult:
        self.calls.append(cmd)
        if cmd[0] == "herdr-app" and not self.window:
            return FakeResult(1, "", "창이 없음")
        if cmd[:2] == ["hc", "ls"]:
            return FakeResult(0, json.dumps({"terminals": [self.terminal()] if self.labels is not None else []}))
        if cmd[:2] == ["hc", "get"]:
            return FakeResult(0, json.dumps(self.terminal()))
        if cmd[:2] == ["hc", "label"]:
            new = dict(item.split("=", 1) for item in cmd[3:])
            self.labels = {**(self.labels or {}), **new}
            self.attach(new)
            return FakeResult(0)
        if cmd[:2] == ["hc", "run"]:
            self.labels = dict(cmd[i + 1].split("=", 1) for i, token in enumerate(cmd) if token == "--label")
            self.attach(self.labels)
            return FakeResult(0, json.dumps({"address": "t1"}))
        if cmd[:2] == ["herdr-app", "ls"]:
            return FakeResult(0, json.dumps({"spaces": self.spaces}))
        if cmd[:3] == ["herdr-app", "do", "space.new"]:
            self.spaces.append({"id": "sp-new", "name": json.loads(cmd[3])["name"], "tabs": [{"id": "tb-empty", "terminals": []}]})
            return FakeResult(0, json.dumps({"space": "sp-new", "tab": "tb-empty"}))
        if cmd[:2] == ["herdr-app", "do"]:
            return FakeResult(0, json.dumps({"ok": True}))
        if cmd[:3] == ["gh", "repo", "view"]:
            return FakeResult(0, json.dumps({"nameWithOwner": SLUG, "owner": {"login": "vally"}}))
        if cmd[:3] == ["gh", "issue", "list"]:
            wanted = cmd[cmd.index("--state") + 1] == "open" and cmd[cmd.index("--label") + 1] == self.stage
            issue = {"number": 7, "title": "짧은 제목", "body": VALID_FEATURE, "author": {"login": "vally"}, "labels": [{"name": self.stage}], "state": "OPEN", "url": ""}
            return FakeResult(0, json.dumps([issue] if wanted else []))
        if cmd[:3] == ["gh", "issue", "edit"]:
            return FakeResult(0)
        if cmd[:2] == ["gh", "api"]:
            return FakeResult(0, "[]")
        return FakeResult(1, "", f"unexpected: {cmd}")


class ShowHiddenLeadTest(IsolatedTickTestCase):
    LEAD = {"harness.role": "lead", "harness.ticket": f"{SLUG}#7"}

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "repo").mkdir()
        (self.root / "projects.toml").write_text(f'[[project]]\npath = "{self.root / "repo"}"\n', encoding="utf-8")

    def tick(self, desk: Desk, workspace: str, dry_run: bool = False) -> tuple[list[str], str]:
        (self.root / "repo" / "baton.toml").write_text(f'[workspace]\nworktrees = "../wt"\n{workspace}\n', encoding="utf-8")
        err = io.StringIO()
        decisions = run_tick(
            dry_run=dry_run, projects_path=self.root / "projects.toml", issues_root=self.root / "state",
            gh=GitHubClient(runner=desk), hc=HcClient(runner=desk), out=io.StringIO(), err=err, tab_rename_sleep_fn=lambda _: None,
        )
        return [d.action for d in decisions], err.getvalue()

    def test_hidden_session_gets_its_ticket_space_once(self) -> None:
        desk = Desk("baton:impl", dict(self.LEAD), [])
        self.assertIn("show", self.tick(desk, 'ticket_space = "vally #{number}"')[0])
        self.assertEqual((desk.labels["herdr.space"], desk.made()), ("sp-new", ["vally #7"]))
        self.assertIn(["herdr-app", "do", "tab.rename", '{"id": "tb-lead", "name": "짧은 제목"}'], desk.calls)
        self.assertIn(["herdr-app", "do", "tab.close", '{"id": "tb-empty", "confirmed": true}'], desk.calls)

        del desk.labels["herdr.space"]
        self.assertNotIn("show", self.tick(desk, 'ticket_space = "vally #{number}"')[0], "사용자가 내린 세션은 다시 올리지 않는다")

    def test_waits_quietly_while_the_window_is_closed(self) -> None:
        desk = Desk("baton:impl", dict(self.LEAD), [], window=False)
        actions, err = self.tick(desk, 'ticket_space = "vally #{number}"')
        self.assertNotIn("show", actions)
        self.assertEqual((desk.labels, err), (self.LEAD, ""))
        desk.window = True
        self.assertIn("show", self.tick(desk, 'ticket_space = "vally #{number}"')[0])

    def test_dry_run_changes_nothing(self) -> None:
        desk = Desk("baton:impl", dict(self.LEAD), [])
        self.tick(desk, 'ticket_space = "vally #{number}"', dry_run=True)
        self.assertEqual((desk.labels, desk.made()), (self.LEAD, []))

    def test_launch_makes_the_missing_shared_space(self) -> None:
        desk = Desk("baton:ready", None, [])
        self.assertIn("launch", self.tick(desk, 'herdr_space = "shared"')[0])
        self.assertEqual((desk.labels["herdr.space"], desk.made()), ("sp-new", ["shared"]))

    def test_launch_uses_the_existing_shared_space(self) -> None:
        desk = Desk("baton:ready", None, [{"id": "sp-1", "name": "shared", "tabs": []}])
        self.tick(desk, 'herdr_space = "shared"')
        self.assertEqual((desk.labels["herdr.space"], desk.made()), ("sp-1", []))

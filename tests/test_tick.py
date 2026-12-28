from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from baton.cli import main as cli_main
from baton.github import BATON_LABELS, GitHubClient
from baton.hc import HcClient, format_lead_tab_name, sanitize_terminal_name
from baton.redact import redact_secrets
from baton.tick import collect_status, run_tick
from tests.base import FakeResult, IsolatedTickTestCase, _hc_get_item, _hc_ls_item
from tests.test_issue import VALID_FEATURE


class TickTest(IsolatedTickTestCase):
    def test_terminal_name_sanitization(self) -> None:
        long_name = sanitize_terminal_name("Very.Long.Repository.Name.Here", "-1234-review")
        self.assertLessEqual(len(long_name), 32)
        self.assertTrue(long_name.endswith("-1234-review"))
        self.assertRegex(long_name, r"^[a-z0-9_-]+$")

    def test_hc_get_parses_status_object_and_null_name(self) -> None:
        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:3] == ["hc", "get", "--json"]:
                return FakeResult(
                    0,
                    json.dumps(
                        {
                            "address": "t4xw",
                            "name": None,
                            "state": "live",
                            "status": {"app": "antigravity", "msg": "ok", "state": "done"},
                            "turn": 2,
                            "labels": {"harness.ticket": "o/r#1", "harness.role": "lead"},
                        }
                    ),
                )
            return FakeResult(1, "", "unexpected")

        info = HcClient(runner=runner).get("t4xw")
        assert info is not None
        self.assertEqual(info.name, "")
        self.assertEqual(info.status, "done")
        self.assertEqual(info.turn, 2)
        self.assertEqual(info.labels["harness.role"], "lead")

    def test_ensure_labels_creates_what_is_missing(self) -> None:
        created_names: list[str] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:3] == ["gh", "label", "list"]:
                return FakeResult(0, json.dumps([{"name": "baton:ready"}, {"name": "bug"}]))
            if cmd[:3] == ["gh", "label", "create"]:
                created_names.append(cmd[3])
                return FakeResult(0, "")
            return FakeResult(1, "", "unexpected")

        gh = GitHubClient(runner=runner)
        created, skipped = gh.ensure_labels("o/r")
        self.assertEqual(skipped, ["baton:ready"])
        self.assertIn("baton:followup", created)
        self.assertIn("lead:claude", created)
        self.assertIn("lead:agy", created)
        self.assertEqual(len(created), len(BATON_LABELS) - 1)
        self.assertEqual(created_names, created)

    @mock.patch("baton.tick.MAX_CONCURRENT_LEADS", 2)
    def test_tick_live_ready_leads_count_toward_cap_and_tab_rename_retries_and_warns(self) -> None:
        self.assertEqual(format_lead_tab_name(4, "가" * 30), f"#4 {'가' * 24}…")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = []\n[workspace]\nworktrees = "../wt"\nherdr_space = "sandbox"\n',
                encoding="utf-8",
            )
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")

            # Case A (M1): 2 baton:ready tickets already have live leads -> 3rd baton:ready must be capped!
            issues = [
                {
                    "number": 1,
                    "title": "first",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:ready"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/1",
                },
                {
                    "number": 2,
                    "title": "second",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:ready"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/2",
                },
                {
                    "number": 3,
                    "title": "third",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:ready"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/3",
                },
            ]
            terminals = [
                {
                    "address": "t-r1",
                    "name": "baton-sandbox-1",
                    "state": "live",
                    "status": {"state": "working"},
                    "labels": {"harness.ticket": "vally/baton-sandbox#1", "harness.role": "lead"},
                },
                {
                    "address": "t-r2",
                    "name": "baton-sandbox-2",
                    "state": "live",
                    "status": {"state": "working"},
                    "labels": {"harness.ticket": "vally/baton-sandbox#2", "harness.role": "lead"},
                },
            ]

            def runner_m1(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    for t in terminals:
                        if t["address"] == cmd[3] or t["name"] == cmd[3]:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "sandbox", "tabs": []}]}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(
                        0,
                        json.dumps({"nameWithOwner": "vally/baton-sandbox", "owner": {"login": "vally"}}),
                    )
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    return FakeResult(0, json.dumps(issues if lbl == "baton:ready" else []))
                return FakeResult(1, "", f"unexpected: {cmd}")

            decisions = run_tick(
                dry_run=True,
                projects_path=projects,
                gh=GitHubClient(runner=runner_m1),
                hc=HcClient(runner=runner_m1),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            by_num = {d.issue_number: d for d in decisions}
            self.assertEqual(by_num[3].action, "skip")
            self.assertIn("상한", by_num[3].reason)

            # Case B: Tab appears on 3rd herdr-app ls poll and renames; failure warns without failing launch
            herdr_polls = [0]
            sleep_calls: list[float] = []
            renamed: list[dict[str, object]] = []

            def runner_tab(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in token for token in cmd):
                    return FakeResult(0, "[]")
                if cmd[:2] == ["hc", "run"]:
                    return FakeResult(0, json.dumps({"address": "t-lead-10"}))
                if cmd[:2] == ["herdr-app", "ls"]:
                    herdr_polls[0] += 1
                    tabs = (
                        [{"id": "adopt:tb:t-lead-10", "terminals": [{"terminal": "t-lead-10"}]}]
                        if herdr_polls[0] >= 4
                        else []
                    )
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "sandbox", "tabs": tabs}]}))
                if cmd[:3] == ["herdr-app", "do", "tab.rename"]:
                    renamed.append(json.loads(cmd[3]))
                    return FakeResult(0, json.dumps({"ok": True}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(
                        0,
                        json.dumps({"nameWithOwner": "vally/baton-sandbox", "owner": {"login": "vally"}}),
                    )
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    one = [
                        {
                            "number": 10,
                            "title": "아주 긴 제목으로 스물네 글자가 넘어가면 자른다",
                            "body": VALID_FEATURE,
                            "author": {"login": "vally"},
                            "labels": [{"name": "baton:ready"}],
                            "state": "OPEN",
                            "url": "https://github.com/vally/baton-sandbox/issues/10",
                        }
                    ]
                    return FakeResult(0, json.dumps(one if lbl == "baton:ready" else []))
                return FakeResult(1, "", f"unexpected: {cmd}")

            err_buf = io.StringIO()
            d_ok = run_tick(
                dry_run=False,
                projects_path=projects,
                gh=GitHubClient(runner=runner_tab),
                hc=HcClient(runner=runner_tab),
                out=io.StringIO(),
                err=err_buf,
                tab_rename_sleep_fn=sleep_calls.append,
            )
            self.assertEqual(d_ok[0].action, "launch")
            self.assertEqual(sleep_calls, [1.0, 1.0])
            self.assertEqual(
                renamed,
                [{"id": "adopt:tb:t-lead-10", "name": format_lead_tab_name(10, "아주 긴 제목으로 스물네 글자가 넘어가면 자른다")}],
            )
            self.assertEqual(err_buf.getvalue(), "")

            # Failure to find tab warns and still launches lead
            def runner_tab_fail(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "sandbox", "tabs": []}]}))
                return runner_tab(cmd, cwd)

            err_fail = io.StringIO()
            d_warn = run_tick(
                dry_run=False,
                projects_path=projects,
                gh=GitHubClient(runner=runner_tab_fail),
                hc=HcClient(runner=runner_tab_fail),
                out=io.StringIO(),
                err=err_fail,
                tab_rename_sleep_fn=lambda _: None,
            )
            self.assertEqual(d_warn[0].action, "launch")
            self.assertIn("경고:", err_fail.getvalue())

    def test_status_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")

            lead_term = {
                "address": "t9",
                "name": "baton-sandbox-1",
                "state": "live",
                "status": {"app": "baton", "state": "blocked"},
                "labels": {"harness.ticket": "vally/baton-sandbox#1", "harness.role": "lead"},
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(lead_term)]}))
                if cmd[:2] == ["hc", "get"]:
                    return FakeResult(0, json.dumps(_hc_get_item(lead_term)))
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    if lbl != "baton:impl":
                        return FakeResult(0, "[]")
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 1,
                                    "title": "x",
                                    "body": "",
                                    "author": {"login": "vally"},
                                    "labels": [{"name": "baton:impl"}, {"name": "baton:needs-you"}],
                                    "state": "OPEN",
                                    "url": "https://github.com/vally/baton-sandbox/issues/1",
                                    "createdAt": "2026-12-13T09:00:00Z",
                                    "updatedAt": "2026-12-13T09:00:00Z",
                                }
                            ]
                        ),
                    )
                return FakeResult(1, "", "unexpected")

            out = io.StringIO()
            rows = collect_status(
                projects_path=projects,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=out,
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["human_turn"], "예")
            self.assertEqual(rows[0]["lead"], "blocked · Herdr")
            self.assertIn("vally/baton-sandbox#1", out.getvalue())

    def test_cli_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "ok.md"
            draft.write_text(VALID_FEATURE, encoding="utf-8")
            self.assertEqual(cli_main(["issue", "lint", str(draft)]), 0)
            bad = Path(tmp) / "bad.md"
            bad.write_text("## 종류\nbad\n", encoding="utf-8")
            self.assertNotEqual(cli_main(["issue", "lint", str(bad)]), 0)

    def test_secrets_are_redacted(self) -> None:
        text = redact_secrets("gho_abcdefghijklmnop Bearer abcdefghijklmnop MY_TOKEN=hunter2 평범한 글")
        for secret in ("gho_abcdefghijklmnop", "Bearer abcdefghijklmnop", "hunter2"):
            self.assertNotIn(secret, text)
        self.assertIn("평범한 글", text)


if __name__ == "__main__":
    unittest.main()

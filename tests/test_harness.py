from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from baton.cli import main as cli_main
from baton.config import load_repo_config
from baton.flow import ChangeStage, CheckPRChecks, CompleteMerged, EscalateHuman, LaunchWorker, RunVerify, SendToWorker, Wait
from baton.github import BATON_LABELS, CheckRunInfo, GitClient, GitHubClient, extract_job_id
from baton.hc import HcClient, format_lead_tab_name, format_osc7501, report_status, sanitize_terminal_name
from baton.lead import (
    TicketLead,
    _clean_gh_job_log,
    _format_checks_failure_log,
    _parse_impl_artifact,
    _parse_review_artifact,
)
from baton.statusboard import (
    CONFLICT_COMMENT_MARKER,
    MERGED_COMMENT_MARKER,
    READY_COMMENT_MARKER,
    STATUSBOARD_MARKER,
    redact_secrets,
    render_statusboard,
    upsert_statusboard,
)
from baton.tick import collect_status, run_tick
from tests.base import IsolatedTickTestCase
from tests.test_issue import VALID_FEATURE


class FakeResult:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _hc_ls_item(term: dict[str, object]) -> dict[str, object]:
    """Build real `hc ls --json` terminal item (no `labels`, string `status`)."""
    status_obj = term.get("status")
    status_str = status_obj["state"] if isinstance(status_obj, dict) else status_obj
    return {
        "address": term["address"],
        "name": term["name"],
        "state": term["state"],
        "status": status_str,
        "turn": term.get("turn", 0),
        "cwd": term.get("cwd"),
    }


def _hc_get_item(term: dict[str, object]) -> dict[str, object]:
    """Build real `hc get --json` terminal item (`status` is dict, `labels` present, `name` nullable)."""
    return {
        "address": term["address"],
        "name": term["name"],
        "state": term["state"],
        "status": term.get("status"),
        "turn": term.get("turn", 0),
        "labels": term.get("labels", {}),
        "exit_code": term.get("exit_code"),
        "cwd": term.get("cwd"),
    }


class HarnessIntegrationTest(IsolatedTickTestCase):
    def test_osc7501_and_terminal_name_sanitization(self) -> None:
        seq = format_osc7501("blocked")
        self.assertEqual(seq, "\x1b]7501;state=blocked:app=baton\x1b\\")
        written: list[str] = []
        self.assertTrue(report_status("working", writer=written.append))
        self.assertEqual(written, ["\x1b]7501;state=working:app=baton\x1b\\"])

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

    def test_parse_impl_artifact_v01(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "impl.json"
            p.write_text(json.dumps({"head": "abc1234"}), encoding="utf-8")
            self.assertIsNone(_parse_impl_artifact(p))

            p.write_text(json.dumps({"head": "abc1234", "title": "제목", "summary": "요약"}), encoding="utf-8")
            art = _parse_impl_artifact(p)
            assert art is not None
            self.assertEqual(art.head, "abc1234")
            self.assertEqual(art.title, "제목")
            self.assertEqual(art.summary, "요약")

    def test_ensure_labels_includes_followup_and_merged(self) -> None:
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
        self.assertIn("baton:merged", created)
        self.assertIn("lead:claude", created)
        self.assertIn("lead:agy", created)
        self.assertEqual(len(created), len(BATON_LABELS) - 1)
        self.assertEqual(created_names, created)

    def test_statusboard_sections_order_reviews_followup_and_marker(self) -> None:
        patched: list[tuple[str, str]] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:4] == ["gh", "api", "--method", "GET"]:
                return FakeResult(
                    0,
                    json.dumps(
                        [
                            {"id": 10, "body": f"ordinary comment\n{STATUSBOARD_MARKER}"},
                            {"id": 42, "body": f"{STATUSBOARD_MARKER}\nold"},
                        ]
                    ),
                )
            if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                patched.append((cmd[4], cmd[6]))
                return FakeResult(0, "{}")
            return FakeResult(1, "", "unexpected")

        gh = GitHubClient(runner=runner)
        body = render_statusboard(
            "baton:ship-wait",
            pr_url="https://github.com/o/r/pull/5",
            status_note="PR 준비됨 (TOKEN=secret12345)",
            reviews=[
                {
                    "round": 1,
                    "findings": [{"severity": "medium", "file": "a.py", "summary": "edge case"}],
                }
            ],
            followup_issue="#11 (https://github.com/o/r/issues/11)",
            history=[{"at": "2026-12-13 18:00", "stage": "baton:ready", "result": "ok", "note": "ghp_1234567890abcdef"}],
        )
        self.assertNotIn("secret12345", body)
        self.assertNotIn("ghp_1234567890abcdef", body)
        self.assertIn("[REDACTED]", redact_secrets("Bearer abcdefghijklmnop"))
        self.assertLess(body.index("**PR**:"), body.index("#### 리뷰"))
        self.assertLess(body.index("#### 리뷰"), body.index("#### 후속 이슈"))
        self.assertLess(body.index("#### 후속 이슈"), body.index("#### 이력"))
        self.assertIn("1차 리뷰", body)
        self.assertIn("high 0건, medium 1건, low 0건", body)
        self.assertIn("#11", body)

        upsert_statusboard(gh, "o/r", 1, body)
        self.assertEqual(len(patched), 1)
        self.assertEqual(patched[0][0], "repos/o/r/issues/comments/42")

    @mock.patch("baton.tick.MAX_CONCURRENT_LEADS", 2)
    def test_tick_ship_wait_excluded_from_cap_and_cleans_finished_leads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = ["python3 -m unittest"]\n[workspace]\nworktrees = "../wt"\nherdr_space = "sandbox"\n',
                encoding="utf-8",
            )
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")

            issues = [
                # #1 ship-wait with dead lead -> must recover without counting against cap 2
                {
                    "number": 1,
                    "title": "ship wait",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:ship-wait"}, {"name": "baton:needs-you"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/1",
                },
                # #2 live ship-wait lead -> also NOT counted against active impl cap 2
                {
                    "number": 2,
                    "title": "ship wait live",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:ship-wait"}, {"name": "baton:needs-you"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/2",
                },
                # #3 active impl (1 of 2)
                {
                    "number": 3,
                    "title": "impl 1",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:impl"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/3",
                },
                # #4 ready (2 of 2) -> allowed!
                {
                    "number": 4,
                    "title": "ready 2",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:ready"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/4",
                },
                # #5 ready (3rd) -> capped!
                {
                    "number": 5,
                    "title": "ready 3",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:ready"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/5",
                },
            ]

            terminals = [
                {
                    "address": "t-ship-2",
                    "name": "baton-sandbox-2",
                    "state": "live",
                    "status": {"state": "blocked"},
                    "labels": {"harness.ticket": "vally/baton-sandbox#2", "harness.role": "lead"},
                },
                {
                    "address": "t-impl-3",
                    "name": "baton-sandbox-3",
                    "state": "live",
                    "status": {"state": "working"},
                    "labels": {"harness.ticket": "vally/baton-sandbox#3", "harness.role": "lead"},
                },
                {
                    "address": "t-finished-old",
                    "name": "baton-sandbox-99",
                    "state": "finished",
                    "status": None,
                    "labels": {"harness.ticket": "vally/baton-sandbox#99", "harness.role": "lead"},
                },
            ]
            removed_leads: list[str] = []
            hc_runs: list[list[str]] = []
            issue_list_labels: list[str] = []
            tab_renames: list[dict[str, object]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "rm"]:
                    removed_leads.append(cmd[3])
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": f"t-new-{len(hc_runs)}"}))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "spaces": [
                                    {
                                        "id": "sp1",
                                        "name": "sandbox",
                                        "tabs": [
                                            {"id": "adopt:tb:t-new-1", "terminals": [{"terminal": "t-new-1"}]},
                                            {"id": "adopt:tb:t-new-2", "terminals": [{"terminal": "t-new-2"}]},
                                        ],
                                    }
                                ]
                            }
                        ),
                    )
                if cmd[:3] == ["herdr-app", "do", "tab.rename"]:
                    tab_renames.append(json.loads(cmd[3]))
                    return FakeResult(0, json.dumps({"ok": True}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    issue_list_labels.append(lbl)
                    matched = [i for i in issues if any(x["name"] == lbl for x in i["labels"])]
                    return FakeResult(0, json.dumps(matched))
                return FakeResult(1, "", f"unexpected: {cmd}")

            decisions = run_tick(
                dry_run=False,
                projects_path=projects,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
                tab_rename_sleep_fn=lambda _: None,
            )
            self.assertEqual(issue_list_labels, ["baton:ready", "baton:impl", "baton:verify", "baton:review", "baton:ship-wait"])
            self.assertEqual(removed_leads, ["t-finished-old"])
            by_num = {d.issue_number: d for d in decisions}
            self.assertEqual(by_num[1].action, "launch")  # baton:ship-wait recovered!
            self.assertEqual(by_num[2].action, "skip")    # already live
            self.assertEqual(by_num[3].action, "skip")    # already live
            self.assertEqual(by_num[4].action, "launch")  # 2nd active impl slot!
            self.assertEqual(by_num[5].action, "skip")    # capped at 2 active impls
            self.assertIn("상한", by_num[5].reason)
            self.assertEqual(len(hc_runs), 2)
            self.assertEqual(
                tab_renames,
                [
                    {"id": "adopt:tb:t-new-1", "name": "#4 ready 2"},
                    {"id": "adopt:tb:t-new-2", "name": "#1 ship wait"},
                ],
            )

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

    def test_lead_full_v01_lifecycle_push_pr_same_head_reverify_followup_and_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = ["python3 -m unittest"]\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            state_root = root / "state_root"
            worktree_dir = root / "wt" / "issue-9"
            sha1 = "1111222233334444555566667777888899990001"
            sha2 = "1111222233334444555566667777888899990002"
            merge_sha = "9999888877776666555544443333222211110000"

            clock = [1000.0]
            sleeps: list[float] = []
            statuses: list[str] = []
            killed_or_removed: list[str] = []
            launched: list[dict[str, object]] = []
            worker_tab_renames: list[dict[str, object]] = []
            git_pushes: list[list[str]] = []
            pr_creates: list[list[str]] = []
            followup_creates: list[list[str]] = []
            issue_closes: list[list[str]] = []
            worktree_removes: list[list[str]] = []
            worktree_prunes: list[list[str]] = []
            worktree_adds: list[list[str]] = []
            deleted_branches: list[list[str]] = []

            state: dict[str, object] = {
                "labels": ["baton:ready"],
                "issue_state": "OPEN",
                # Ordinary comment accidentally containing "PR 준비됨" must NOT suppress <!-- baton:ready -->!
                "comments": [{"id": 1, "body": "참고: 곧 PR 준비됨 상태가 됩니다."}],
                "head": sha1,
                "pr": None,
                "verify_attempts": 0,
                "review_round": 0,
                "ship_wait_polls": 0,
                "worktree_present": False,
                "local_branch": False,
                "remote_branch": True,
                "terminals": [
                    {
                        "address": "t-lead-self",
                        "name": "baton-sandbox-9",
                        "state": "live",
                        "status": {"app": "baton", "state": "working"},
                        "turn": 0,
                        "labels": {
                            "harness.ticket": "vally/baton-sandbox#9",
                            "harness.role": "lead",
                            "herdr.space": "sp1",
                        },
                    }
                ],
            }

            lead_dir = state_root / "baton-sandbox"
            lead_dir.mkdir(parents=True, exist_ok=True)

            def get_issue_dir() -> Path:
                issue_dir = lead_dir / "9"
                if not issue_dir.is_dir():
                    raise AssertionError("issue dir not created")
                return issue_dir

            def find_term(target: str) -> dict[str, object] | None:
                for t in state["terminals"]:  # type: ignore[attr-defined]
                    if t["address"] == target or t["name"] == target:
                        return t
                return None

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    if "defaultBranchRef" in cmd:
                        return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "develop"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 9,
                                "title": "리드 push 및 머지 마무리",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": lbl} for lbl in state["labels"]],  # type: ignore[attr-defined]
                                "state": state["issue_state"],
                                "url": "https://github.com/vally/baton-sandbox/issues/9",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "create"]:
                    followup_creates.append(cmd)
                    return FakeResult(0, "https://github.com/vally/baton-sandbox/issues/21\n")
                if cmd[:3] == ["gh", "issue", "close"]:
                    issue_closes.append(cmd)
                    state["issue_state"] = "CLOSED"
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--remove-label" and val in labels:
                            labels.remove(val)
                        elif flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    cid = int(cmd[4].rsplit("/", 1)[-1])
                    body = cmd[6].removeprefix("body=")
                    for c in state["comments"]:  # type: ignore[attr-defined]
                        if c["id"] == cid:
                            c["body"] = body
                    return FakeResult(0, "{}")
                if cmd[:3] == ["gh", "pr", "create"]:
                    self.assertEqual(cwd, worktree_dir)
                    pr_creates.append(cmd)
                    state["pr"] = {
                        "number": 15,
                        "url": "https://github.com/vally/baton-sandbox/pull/15",
                        "state": "OPEN",
                        "headRefName": "h/9",
                        "headRefOid": state["head"],
                        "baseRefName": "develop",
                        "title": "제목",
                        "mergeCommit": None,
                        "mergeable": "MERGEABLE",
                    }
                    return FakeResult(0, "https://github.com/vally/baton-sandbox/pull/15\n")
                if cmd[:3] == ["gh", "pr", "view"]:
                    if state["pr"] is None:
                        return FakeResult(1, "", "no pr")
                    return FakeResult(0, json.dumps(state["pr"]))
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, json.dumps([state["pr"]] if state["pr"] else []))
                if cmd[:2] == ["git", "fetch"]:
                    return FakeResult(0, "")
                if cmd[:3] == ["git", "worktree", "prune"]:
                    worktree_prunes.append(cmd)
                    return FakeResult(0, "")
                if cmd[:3] == ["git", "worktree", "list"]:
                    if state["worktree_present"]:
                        return FakeResult(0, f"worktree {worktree_dir}\n")
                    return FakeResult(0, f"worktree {repo}\n")
                if cmd[:3] == ["git", "worktree", "add"]:
                    worktree_adds.append(cmd)
                    worktree_dir.mkdir(parents=True, exist_ok=True)
                    (worktree_dir / ".git").write_text("gitdir: ...", encoding="utf-8")
                    state["worktree_present"] = True
                    state["local_branch"] = True
                    return FakeResult(0, "")
                if cmd[:3] == ["git", "worktree", "remove"]:
                    worktree_removes.append(cmd)
                    state["worktree_present"] = False
                    if worktree_dir.exists():
                        import shutil

                        shutil.rmtree(worktree_dir)
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "show-ref"]:
                    return FakeResult(0 if state["local_branch"] else 1, "")
                if cmd[:3] == ["git", "branch", "-D"]:
                    deleted_branches.append(cmd)
                    state["local_branch"] = False
                    return FakeResult(0, "")
                if cmd[:3] == ["git", "ls-remote", "--heads"]:
                    return FakeResult(0, "abc refs/heads/h/9\n" if state["remote_branch"] else "")
                if cmd[:3] == ["git", "push", "origin"] and "--delete" in cmd:
                    deleted_branches.append(cmd)
                    state["remote_branch"] = False
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "push"]:
                    git_pushes.append(cmd)
                    if state["pr"] is not None:
                        state["pr"]["headRefOid"] = state["head"]  # type: ignore[index]
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, f"{state['head']}\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in state["terminals"]]}))  # type: ignore[attr-defined]
                if cmd[:2] == ["hc", "get"]:
                    t = find_term(cmd[3])
                    if t is None:
                        return FakeResult(3, "", "not_found")
                    return FakeResult(0, json.dumps(_hc_get_item(t)))
                if cmd[:2] == ["herdr-app", "ls"]:
                    tabs = [
                        {"id": f"adopt:tb:{t['address']}", "terminals": [{"terminal": t["address"]}]}
                        for t in state["terminals"]  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "sandbox", "tabs": tabs}]}))
                if cmd[:3] == ["herdr-app", "do", "tab.rename"]:
                    worker_tab_renames.append(json.loads(cmd[3]))
                    return FakeResult(0, json.dumps({"ok": True}))
                if cmd[:2] == ["hc", "run"]:
                    name = cmd[cmd.index("--name") + 1]
                    cwd_arg = cmd[cmd.index("--cwd") + 1]
                    sep = cmd.index("--")
                    prog_cmd = cmd[sep + 1 :]
                    role = "unknown"
                    has_space_label = False
                    for i, part in enumerate(cmd):
                        if part == "--label" and cmd[i + 1].startswith("harness.role="):
                            role = cmd[i + 1].split("=", 1)[1]
                        if part == "--label" and cmd[i + 1] == "herdr.space=sp1":
                            has_space_label = True
                    addr = f"t-{role}-{len(launched)+1}"
                    launched.append({"role": role, "cwd": cwd_arg, "cmd": prog_cmd, "addr": addr, "space": has_space_label})
                    exit_code = None
                    if role == "verify":
                        state["verify_attempts"] = int(state["verify_attempts"]) + 1  # type: ignore[arg-type]
                        # 1st verify fails, 2nd (same sha1!) & 3rd pass
                        exit_code = 1 if state["verify_attempts"] == 1 else 0
                    term = {
                        "address": addr,
                        "name": None if role == "verify" else name,
                        "state": "finished" if role == "verify" else "live",
                        "status": None,
                        "turn": 0,
                        "labels": {"harness.ticket": "vally/baton-sandbox#9", "harness.role": role},
                        "exit_code": exit_code,
                    }
                    state["terminals"].append(term)  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"address": addr}))
                if cmd[:2] == ["hc", "wait"]:
                    clock[0] += 5.0
                    if "--children" not in cmd:
                        return FakeResult(0, json.dumps({"ended": True, "reason": "exited"}))
                    for t in state["terminals"]:  # type: ignore[attr-defined]
                        if (
                            "baton:impl" in state["labels"]  # type: ignore[operator]
                            and t["labels"]["harness.role"] == "implementer"
                            and t["state"] == "live"
                        ):
                            if t["turn"] == 0:
                                t["turn"] = 1
                                t["status"] = {"app": "agy", "state": "done"}
                                (get_issue_dir() / "impl.json").write_text(
                                    json.dumps({"head": sha1, "title": "리드 push PR", "summary": "초기 구현"}),
                                    encoding="utf-8",
                                )
                                return FakeResult(
                                    0, json.dumps({"children": [{"address": t["address"]}], "ended": True, "reason": "children"})
                                )
                            if t["turn"] == 1 and state["verify_attempts"] == 1:
                                # Re-submit with the EXACT SAME sha1 to verify re-run on same HEAD!
                                t["turn"] = 2
                                t["status"] = {"app": "agy", "state": "done"}
                                (get_issue_dir() / "impl.json").write_text(
                                    json.dumps({"head": sha1, "title": "리드 push PR", "summary": "환경 재시도"}),
                                    encoding="utf-8",
                                )
                                return FakeResult(
                                    0, json.dumps({"children": [{"address": t["address"]}], "ended": True, "reason": "children"})
                                )
                            if t["turn"] == 2 and state["review_round"] == 1:
                                t["turn"] = 3
                                t["status"] = {"app": "agy", "state": "done"}
                                state["head"] = sha2
                                (get_issue_dir() / "impl.json").write_text(
                                    json.dumps({"head": sha2, "title": "리드 push PR", "summary": "리뷰 반영"}),
                                    encoding="utf-8",
                                )
                                return FakeResult(
                                    0, json.dumps({"children": [{"address": t["address"]}], "ended": True, "reason": "children"})
                                )
                        if (
                            "baton:review" in state["labels"]  # type: ignore[operator]
                            and t["labels"]["harness.role"] == "reviewer"
                            and t["state"] == "live"
                            and t["turn"] == 0
                        ):
                            t["turn"] = 1
                            t["status"] = {"app": "agy", "state": "done"}
                            state["review_round"] = int(state["review_round"]) + 1  # type: ignore[arg-type]
                            if state["review_round"] == 1:
                                (get_issue_dir() / "review.1.json").write_text(
                                    json.dumps({"findings": [{"severity": "high", "file": "a.py", "summary": "fix bug"}]}),
                                    encoding="utf-8",
                                )
                            else:
                                (get_issue_dir() / "review.2.json").write_text(
                                    json.dumps(
                                        {"findings": [{"severity": "medium", "file": "b.py", "summary": "cleanup"}]}
                                    ),
                                    encoding="utf-8",
                                )
                            return FakeResult(
                                0, json.dumps({"children": [{"address": t["address"]}], "ended": True, "reason": "children"})
                            )
                    return FakeResult(0, json.dumps({"children": [], "ended": True, "reason": "children"}))
                if cmd[:2] == ["hc", "send"]:
                    return FakeResult(0, json.dumps({"sent": True}))
                if cmd[:2] == ["hc", "read"]:
                    return FakeResult(0, "OK\n" if state["verify_attempts"] > 1 else "FAILED\n")
                if cmd[:2] == ["hc", "kill"]:
                    killed_or_removed.append(cmd[3])
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "rm"]:
                    target = cmd[3]
                    killed_or_removed.append(target)
                    state["terminals"] = [
                        t
                        for t in state["terminals"]  # type: ignore[attr-defined]
                        if t["address"] != target and t["name"] != target
                    ]
                    return FakeResult(0, "")
                return FakeResult(1, "", f"unexpected: {cmd}")

            def fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                clock[0] += sec
                if "baton:ship-wait" in state["labels"]:  # type: ignore[operator]
                    state["ship_wait_polls"] = int(state["ship_wait_polls"]) + 1  # type: ignore[arg-type]
                    if state["ship_wait_polls"] >= 2:
                        state["pr"]["state"] = "MERGED"  # type: ignore[index]
                        state["pr"]["mergeCommit"] = {"oid": merge_sha}  # type: ignore[index]

            with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t-lead-self"}):
                lead = TicketLead(
                    "vally/baton-sandbox#9",
                    repo_path=repo,
                    issues_root=state_root,
                    gh=GitHubClient(runner=runner),
                    git=GitClient(runner=runner),
                    hc=HcClient(runner=runner),
                    status_reporter=lambda s: (statuses.append(s) or True),
                    sleep_fn=fake_sleep,
                    tab_rename_sleep_fn=lambda _: None,
                    now_fn=lambda: clock[0],
                )
                rc = lead.run()

                self.assertEqual(rc, 0)
                impl_launches = [x for x in launched if x["role"] == "implementer"]
                rev_launches = [x for x in launched if x["role"] == "reviewer"]
                ver_launches = [x for x in launched if x["role"] == "verify"]
                self.assertTrue(all(x["space"] for x in impl_launches + rev_launches))
                self.assertTrue(all(not x["space"] for x in ver_launches))
                self.assertEqual(
                    [r["name"] for r in worker_tab_renames],
                    ["#9 구현", "#9 리뷰", "#9 리뷰"],
                )
                # Lead used default branch `develop` for worktree & PR, pushed & created PR once
                self.assertIn("origin/develop", worktree_adds[0])
                self.assertEqual(len(pr_creates), 1)
                self.assertIn("develop", pr_creates[0])
                self.assertEqual(len(git_pushes), 2)
                self.assertIn("Refs #9", pr_creates[0][pr_creates[0].index("--body") + 1])
                # Same-HEAD re-verification ran 3 times total (fail sha1 -> re-verify sha1 pass -> verify sha2 pass)
                self.assertEqual(state["verify_attempts"], 3)
                # 1st review file has stamped head=sha1 -> ignored if runtime lost on sha2!
                r1 = _parse_review_artifact(lead.issue_dir / "review.1.json", require_head=True)
                self.assertIsNotNone(r1)
                assert r1 is not None
                self.assertEqual(r1.head, sha1)
                # Follow-up issue created once with baton:followup (NOT baton:ready)
                self.assertEqual(len(followup_creates), 1)
                self.assertIn("baton:followup", followup_creates[0])
                self.assertNotIn("baton:ready", followup_creates[0])
                self.assertIn("후속: #9 리뷰 지적 1건", followup_creates[0])
                # Ready comment posted despite "PR 준비됨" in ordinary comment, and Merged comment posted
                ready_comments = [c for c in state["comments"] if c["body"].startswith(READY_COMMENT_MARKER)]  # type: ignore[index]
                merged_comments = [c for c in state["comments"] if c["body"].startswith(MERGED_COMMENT_MARKER)]  # type: ignore[index]
                self.assertEqual(len(ready_comments), 1)
                self.assertEqual(len(merged_comments), 1)
                self.assertIn(merge_sha, merged_comments[0]["body"])
                # baton:ship-wait reported blocked and slept 60s before merge, then closed issue, cleaned worktree/branches, done!
                self.assertEqual(sleeps, [60, 60])
                self.assertIn("blocked", statuses)
                self.assertEqual(statuses[-1], "done")
                self.assertEqual(state["labels"], ["baton:merged"])
                self.assertEqual(state["issue_state"], "CLOSED")
                self.assertEqual(len(issue_closes), 1)
                self.assertEqual(len(worktree_removes), 1)
                self.assertGreaterEqual(len(worktree_prunes), 2)
                self.assertEqual(len(deleted_branches), 2)
                self.assertIn("refs/heads/h/9", deleted_branches[1])
                self.assertNotIn("t-lead-self", killed_or_removed)
                self.assertNotIn("baton-sandbox-9", killed_or_removed)

                # Idempotency check in baton:merged
                comment_count_before = len(state["comments"])  # type: ignore[arg-type]
                act_again, done_again, _, _ = lead.step()
                self.assertIsInstance(act_again, CompleteMerged)
                self.assertTrue(done_again)
                self.assertEqual(len(state["comments"]), comment_count_before)
                self.assertEqual(len(followup_creates), 1)

    def test_ship_wait_pr_closed_without_merge_escalates_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[verify]\nlocal = []\n[workspace]\nworktrees = "../wt"\n', encoding="utf-8")

            state: dict[str, object] = {"labels": ["baton:ship-wait", "baton:needs-you"], "comments": []}

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 11,
                                "title": "closed pr",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/11",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 20,
                                    "url": "https://github.com/vally/baton-sandbox/pull/20",
                                    "state": "CLOSED",
                                    "headRefName": "h/11",
                                    "headRefOid": "abcd1234",
                                    "baseRefName": "main",
                                    "mergeCommit": None,
                                }
                            ]
                        ),
                    )
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {repo}\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#11",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            act, finished, _, labels = lead.step()
            self.assertIsInstance(act, EscalateHuman)
            self.assertFalse(finished)
            self.assertIn("baton:human", labels)
            self.assertIn("baton:needs-you", labels)
            self.assertTrue(any("머지 없이 닫혔습니다" in c["body"] for c in state["comments"]))  # type: ignore[index]

    def test_ship_wait_conflict_reopened_pr_and_missing_worktree_remote_race(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[verify]\nlocal = []\n[workspace]\nworktrees = "../wt"\n', encoding="utf-8")

            pr_old = {
                "number": 20,
                "url": "https://github.com/vally/baton-sandbox/pull/20",
                "state": "CLOSED",
                "headRefName": "h/12",
                "headRefOid": "abcd1234",
                "baseRefName": "main",
                "mergeCommit": None,
                "mergeable": "UNKNOWN",
            }
            pr_new = {
                "number": 25,
                "url": "https://github.com/vally/baton-sandbox/pull/25",
                "state": "OPEN",
                "headRefName": "h/12",
                "headRefOid": "abcd1234",
                "baseRefName": "main",
                "mergeCommit": None,
                "mergeable": "CONFLICTING",
            }
            state: dict[str, object] = {
                "labels": ["baton:ship-wait", "baton:needs-you"],
                "issue_state": "OPEN",
                "comments": [{"id": 1, "body": f"{READY_COMMENT_MARKER}\nPR 준비됨"}],
                "prs": [pr_old, pr_new],
                "remote_exists": True,
            }
            prunes: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 12,
                                "title": "conflict and recovery",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": state["issue_state"],
                                "url": "https://github.com/vally/baton-sandbox/issues/12",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--remove-label" and val in labels:
                            labels.remove(val)
                        elif flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "issue", "close"]:
                    state["issue_state"] = "CLOSED"
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "view"]:
                    num = int(cmd[3])
                    for p in state["prs"]:  # type: ignore[attr-defined]
                        if p["number"] == num:
                            return FakeResult(0, json.dumps(p))
                    return FakeResult(1, "", "not found")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, json.dumps(state["prs"]))
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {repo}\n")
                if cmd[:3] == ["git", "worktree", "prune"]:
                    prunes.append(cmd)
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "show-ref"]:
                    return FakeResult(1, "")
                if cmd[:3] == ["git", "ls-remote", "--heads"]:
                    self.assertIn("refs/heads/h/12", cmd)
                    return FakeResult(0, "abc refs/heads/h/12\n" if state["remote_exists"] else "")
                if cmd[:3] == ["git", "push", "origin"] and "--delete" in cmd:
                    self.assertIn("refs/heads/h/12", cmd)
                    # Simulate remote branch already deleted concurrently!
                    state["remote_exists"] = False
                    return FakeResult(1, "", "error: unable to delete 'refs/heads/h/12': remote ref does not exist")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#12",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            # Pre-seed runtime with CLOSED PR #20 (M2), ship_announced=True, and base_updates=2 (2 consecutive failures -> baton:human)
            rt = lead._load_runtime("baton:ship-wait")
            rt["pr_number"] = 20
            rt["ship_announced"] = True
            rt["base_updates"] = 2
            lead._save_runtime(rt)

            # 1. M2 picks up new OPEN PR #25 and detects 2nd CONFLICTING -> EscalateHuman once
            act1, _, _, labels1 = lead.step()
            self.assertEqual(act1, EscalateHuman(reason="기본 브랜치와 충돌합니다"))
            self.assertIn("baton:human", labels1)
            self.assertIn("baton:needs-you", labels1)
            self.assertEqual(lead._load_runtime("baton:ship-wait")["pr_number"], 25)
            conflict_comments = [c for c in state["comments"] if c["body"].startswith(CONFLICT_COMMENT_MARKER)]  # type: ignore[index]
            self.assertEqual(len(conflict_comments), 1)

            # 2. While baton:human is attached and STILL CONFLICTING, step() waits blocked and does NOT post duplicate comment
            state["labels"] = ["baton:ship-wait", "baton:human", "baton:needs-you"]
            act2, _, _, _ = lead.step()
            self.assertEqual(act2, Wait(lead_status="blocked", reason="baton:human 대기 중"))
            conflict_comments = [c for c in state["comments"] if c["body"].startswith(CONFLICT_COMMENT_MARKER)]  # type: ignore[index]
            self.assertEqual(len(conflict_comments), 1)

            # 3. Conflict resolved -> MERGEABLE + human removes BOTH baton:human & baton:needs-you -> resets base_updates and restores baton:needs-you for baton:ship-wait
            pr_new["mergeable"] = "MERGEABLE"
            state["labels"] = ["baton:ship-wait"]
            act3, _, _, labels3 = lead.step()
            self.assertEqual(act3, Wait(lead_status="blocked", reason="baton:ship-wait 머지 대기 중"))
            self.assertIn("baton:needs-you", labels3)
            self.assertEqual(lead._load_runtime("baton:ship-wait")["base_updates"], 0)

            # 4. Merged with missing worktree dir on disk & remote delete race -> prunes worktree & succeeds!
            pr_new["state"] = "MERGED"
            pr_new["mergeCommit"] = {"oid": "deadbeef"}
            act4, done4, _, _ = lead.step()
            self.assertIsInstance(act4, CompleteMerged)
            self.assertTrue(done4)
            self.assertEqual(len(prunes), 1)
            self.assertEqual(state["labels"], ["baton:merged"])

    def test_ship_wait_conflict_update_base_full_run_loop_and_skip_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = ["python3 -m unittest"]\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            worktree_dir = root / "wt" / "issue-15"
            worktree_dir.mkdir(parents=True)
            (worktree_dir / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha_old = "aaaa000000000000000000000000000000000001"
            sha_origin = "bbbb000000000000000000000000000000000002"
            sha_merge = "cccc000000000000000000000000000000000003"
            sha_origin_2 = "eeee000000000000000000000000000000000004"
            sha_merge_2 = "ffff000000000000000000000000000000000005"
            merge_commit = "dddd000000000000000000000000000000000006"

            clock = [1000.0]
            sleeps: list[float] = []
            launched: list[dict[str, object]] = []
            reviewer_launches: list[dict[str, object]] = []
            tab_renames: list[dict[str, object]] = []

            pr = {
                "number": 30,
                "url": "https://github.com/vally/baton-sandbox/pull/30",
                "state": "OPEN",
                "headRefName": "h/15",
                "headRefOid": sha_old,
                "baseRefName": "main",
                "mergeCommit": None,
                "mergeable": "UNKNOWN",
            }
            state: dict[str, object] = {
                "labels": ["baton:ship-wait", "baton:needs-you"],
                "issue_state": "OPEN",
                "comments": [{"id": 1, "body": f"{READY_COMMENT_MARKER}\nPR 준비됨"}],
                "head": sha_old,
                "worktree_present": True,
                "local_branch": True,
                "remote_branch": True,
                "ship_wait_round": 0,
                "terminals": [
                    {
                        "address": "t-lead-15",
                        "name": "baton-sandbox-15",
                        "state": "live",
                        "status": {"app": "baton", "state": "working"},
                        "turn": 0,
                        "labels": {
                            "harness.ticket": "vally/baton-sandbox#15",
                            "harness.role": "lead",
                            "herdr.space": "sp1",
                        },
                    }
                ],
            }
            state_root = root / "state_root"

            def find_term(target: str) -> dict[str, object] | None:
                for t in state["terminals"]:  # type: ignore[attr-defined]
                    if t["address"] == target or t["name"] == target:
                        return t
                return None

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 15,
                                "title": "충돌 자동 해결",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": state["issue_state"],
                                "url": "https://github.com/vally/baton-sandbox/issues/15",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--remove-label" and val in labels:
                            labels.remove(val)
                        elif flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "issue", "close"]:
                    state["issue_state"] = "CLOSED"
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "view"]:
                    return FakeResult(0, json.dumps(pr))
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, json.dumps([pr]))
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    cid = int(cmd[4].rsplit("/", 1)[-1])
                    body = cmd[6].removeprefix("body=")
                    for c in state["comments"]:  # type: ignore[attr-defined]
                        if c["id"] == cid:
                            c["body"] = body
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {worktree_dir if state['worktree_present'] else repo}\n")
                if cmd[:3] == ["git", "worktree", "remove"]:
                    state["worktree_present"] = False
                    return FakeResult(0, "")
                if cmd[:3] == ["git", "worktree", "prune"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, f"{state['head']}\n")
                if cmd[:2] == ["git", "push"] and "--delete" not in cmd:
                    pr["headRefOid"] = state["head"]
                    pr["mergeable"] = "MERGEABLE"
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "log"]:
                    if f"{sha_old}..{sha_merge}" in cmd:
                        return FakeResult(
                            0,
                            f"{sha_merge} {sha_old} {sha_origin}\n{sha_origin} root123\n",
                        )
                    if f"{sha_merge}..{sha_merge_2}" in cmd:
                        return FakeResult(
                            0,
                            f"{sha_merge_2} {sha_merge} {sha_origin_2}\n{sha_origin_2} {sha_origin}\n",
                        )
                    return FakeResult(0, "")
                if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
                    anc = cmd[3]
                    return FakeResult(0 if anc in (sha_origin, sha_origin_2) else 1, "")
                if cmd[:2] == ["git", "show-ref"]:
                    return FakeResult(0 if state["local_branch"] else 1, "")
                if cmd[:3] == ["git", "branch", "-D"]:
                    state["local_branch"] = False
                    return FakeResult(0, "")
                if cmd[:3] == ["git", "ls-remote", "--heads"]:
                    return FakeResult(0, "abc refs/heads/h/15\n" if state["remote_branch"] else "")
                if cmd[:3] == ["git", "push", "origin"] and "--delete" in cmd:
                    state["remote_branch"] = False
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in state["terminals"]]}))  # type: ignore[attr-defined]
                if cmd[:2] == ["hc", "get"]:
                    t = find_term(cmd[3])
                    return FakeResult(0, json.dumps(_hc_get_item(t))) if t else FakeResult(3, "", "not_found")
                if cmd[:2] == ["herdr-app", "ls"]:
                    tabs = [
                        {"id": f"adopt:tb:{t['address']}", "terminals": [{"terminal": t["address"]}]}
                        for t in state["terminals"]  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "sandbox", "tabs": tabs}]}))
                if cmd[:3] == ["herdr-app", "do", "tab.rename"]:
                    tab_renames.append(json.loads(cmd[3]))
                    return FakeResult(0, json.dumps({"ok": True}))
                if cmd[:2] == ["hc", "run"]:
                    name = cmd[cmd.index("--name") + 1]
                    role = "unknown"
                    has_space = False
                    for i, part in enumerate(cmd):
                        if part == "--label" and cmd[i + 1].startswith("harness.role="):
                            role = cmd[i + 1].split("=", 1)[1]
                        if part == "--label" and cmd[i + 1] == "herdr.space=sp1":
                            has_space = True
                    addr = f"t-{role}-{len(launched)+1}"
                    launched.append({"role": role, "cmd": cmd, "space": has_space})
                    if role == "reviewer":
                        reviewer_launches.append({"cmd": cmd})
                    term = {
                        "address": addr,
                        "name": name,
                        "state": "finished" if role == "verify" else "live",
                        "status": None,
                        "turn": 0,
                        "labels": {"harness.ticket": "vally/baton-sandbox#15", "harness.role": role},
                        "exit_code": 0 if role == "verify" else None,
                    }
                    state["terminals"].append(term)  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"address": addr}))
                if cmd[:2] == ["hc", "wait"]:
                    clock[0] += 5.0
                    if "--children" not in cmd:
                        return FakeResult(0, json.dumps({"ended": True, "reason": "exited"}))
                    for t in state["terminals"]:  # type: ignore[attr-defined]
                        if t["labels"]["harness.role"] == "implementer" and t["state"] == "live" and t["turn"] == 0:
                            t["turn"] = 1
                            t["status"] = {"app": "agy", "state": "done"}
                            new_sha = sha_merge if state["ship_wait_round"] == 1 else sha_merge_2
                            state["head"] = new_sha
                            for p in [state_root / "baton-sandbox" / "15"]:
                                if p.is_dir():
                                    (p / "impl.json").write_text(
                                        json.dumps({"head": new_sha, "title": "충돌 자동 해결", "summary": "merge main"}),
                                        encoding="utf-8",
                                    )
                            return FakeResult(
                                0, json.dumps({"children": [{"address": t["address"]}], "ended": True, "reason": "children"})
                            )
                    return FakeResult(0, json.dumps({"children": [], "ended": True, "reason": "children"}))
                if cmd[:2] == ["hc", "read"]:
                    return FakeResult(0, "OK\n")
                if cmd[:2] == ["hc", "kill"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "rm"]:
                    target = cmd[3]
                    state["terminals"] = [
                        t
                        for t in state["terminals"]  # type: ignore[attr-defined]
                        if t["address"] != target and t["name"] != target
                    ]
                    return FakeResult(0, "")
                return FakeResult(1, "", f"unexpected: {cmd}")

            def fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                clock[0] += sec
                state["ship_wait_round"] = int(state["ship_wait_round"]) + 1  # type: ignore[arg-type]
                if state["ship_wait_round"] == 1:
                    # 1st poll: UNKNOWN -> CONFLICTING
                    pr["mergeable"] = "CONFLICTING"
                elif state["ship_wait_round"] == 2:
                    # After 1st update_base returned to baton:ship-wait (resetting base_updates=0), another PR merges -> 2nd conflict!
                    pr["mergeable"] = "CONFLICTING"
                elif state["ship_wait_round"] >= 3:
                    # After 2nd update_base returned to baton:ship-wait: MERGED!
                    pr["state"] = "MERGED"
                    pr["mergeCommit"] = {"oid": merge_commit}

            with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t-lead-15"}):
                lead = TicketLead(
                    "vally/baton-sandbox#15",
                    repo_path=repo,
                    issues_root=state_root,
                    gh=GitHubClient(runner=runner),
                    git=GitClient(runner=runner),
                    hc=HcClient(runner=runner),
                    status_reporter=lambda s: True,
                    sleep_fn=fake_sleep,
                    tab_rename_sleep_fn=lambda _: None,
                    now_fn=lambda: clock[0],
                )
                rt = lead._load_runtime("baton:ship-wait")
                rt["pr_number"] = 30
                rt["ship_announced"] = True
                lead._save_runtime(rt)

                rc = lead.run()
                self.assertEqual(rc, 0)
                # Sleeps: 1st UNKNOWN wait (60s), 2nd post-1st-update wait (60s), 3rd post-2nd-update wait (60s)
                self.assertEqual(sleeps, [60, 60, 60])
                # Two sequential conflicts -> 2 update_base launches, both renamed "#15 고치기", review skipped both times!
                impl_launch = [x for x in launched if x["role"] == "implementer"]
                self.assertEqual(len(impl_launch), 2)
                self.assertTrue(all(x["space"] for x in impl_launch))
                self.assertEqual([r["name"] for r in tab_renames], ["#15 고치기", "#15 고치기"])
                ver_launch = [x for x in launched if x["role"] == "verify"]
                self.assertTrue(all(not x["space"] for x in ver_launch))
                task_str = str(impl_launch[0]["cmd"][-1])
                self.assertIn("git fetch origin", task_str)
                self.assertIn("git merge origin/main", task_str)
                self.assertIn("`git push`하지 않는다", task_str)
                self.assertIn("`gh` 명령을 쓰지 않는다", task_str)
                self.assertIn("다른 에이전트를 띄우지 않는다", task_str)
                self.assertIn("ticket.md:", task_str)
                # Review was SKIPPED!
                self.assertEqual(reviewer_launches, [])
                # History contains "기본 브랜치 반영" and base_updates was reset to 0 upon returning to baton:ship-wait
                rt_end = lead._load_runtime("baton:merged")
                self.assertEqual(rt_end["base_updates"], 0)
                self.assertEqual(
                    sum(1 for row in rt_end["history"] if row.get("result") == "기본 브랜치 반영"),
                    2,
                )
                self.assertEqual(state["labels"], ["baton:merged"])
                self.assertEqual(state["issue_state"], "CLOSED")

    def test_update_base_extra_commit_runs_review_and_second_conflict_escalates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = ["python3 -m unittest"]\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            worktree_dir = root / "wt" / "issue-16"
            worktree_dir.mkdir(parents=True)
            (worktree_dir / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha_old = "aaaa000000000000000000000000000000000001"
            sha_origin = "bbbb000000000000000000000000000000000002"
            sha_merge = "cccc000000000000000000000000000000000003"
            sha_extra = "eeee000000000000000000000000000000000005"

            state: dict[str, object] = {
                "labels": ["baton:verify"],
                "comments": [],
                "head": sha_extra,
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 16,
                                "title": "extra commit",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/16",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--remove-label" and val in labels:
                            labels.remove(val)
                        elif flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 31,
                                "url": "https://github.com/vally/baton-sandbox/pull/31",
                                "state": "OPEN",
                                "headRefName": "h/16",
                                "headRefOid": sha_extra,
                                "baseRefName": "main",
                                "mergeCommit": None,
                                "mergeable": "CONFLICTING",
                            }
                        ),
                    )
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {worktree_dir}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, f"{sha_extra}\n")
                if cmd[:2] == ["git", "log"]:
                    # Two non-base commits (sha_extra + sha_merge) -> must NOT skip review!
                    return FakeResult(
                        0,
                        f"{sha_extra} {sha_merge}\n{sha_merge} {sha_old} {sha_origin}\n{sha_origin} root\n",
                    )
                if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
                    return FakeResult(0 if cmd[3] == sha_origin else 1, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#16",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            rt = lead._load_runtime("baton:verify")
            rt["pr_number"] = 31
            rt["last_bounce_kind"] = "update_base"
            rt["pre_update_head"] = sha_old
            rt["base_updates"] = 1
            lead._save_runtime(rt)
            (lead.issue_dir / "verify.1.json").write_text(
                json.dumps({"head": sha_extra, "passed": True}),
                encoding="utf-8",
            )

            # 1. Extra commit mixed with merge -> transitions to baton:review instead of skipping!
            act1, _, _, _ = lead.step()
            self.assertEqual(act1, ChangeStage(next_stage="baton:review"))

            # 2. Later in baton:ship-wait with base_updates == 2 and CONFLICTING -> escalates to baton:human!
            rt2 = lead._load_runtime("baton:ship-wait")
            rt2["base_updates"] = 2
            lead._save_runtime(rt2)
            state["labels"] = ["baton:ship-wait", "baton:needs-you"]
            act2, _, _, labels2 = lead.step()
            self.assertEqual(act2, EscalateHuman(reason="기본 브랜치와 충돌합니다"))
            self.assertIn("baton:human", labels2)
            self.assertIn("baton:needs-you", labels2)

    def test_update_base_two_consecutive_verify_failures_escalate_and_human_clear_resets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = ["python3 -m unittest"]\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-19"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")
            sha1 = "1111000000000000000000000000000000000001"
            sha2 = "2222000000000000000000000000000000000002"

            state: dict[str, object] = {
                "labels": ["baton:verify"],
                "comments": [],
                "head": sha1,
                "terminals": [
                    {
                        "address": "t-impl-19",
                        "name": "baton-sandbox-19-impl",
                        "state": "live",
                        "status": {"state": "done"},
                        "turn": 1,
                        "labels": {"harness.ticket": "vally/baton-sandbox#19", "harness.role": "implementer"},
                    }
                ],
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 19,
                                "title": "2 consecutive fail",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/19",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--remove-label" and val in labels:
                            labels.remove(val)
                        elif flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, "[]")
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, f"{state['head']}\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in state["terminals"]]}))  # type: ignore[attr-defined]
                if cmd[:2] == ["hc", "get"]:
                    for t in state["terminals"]:  # type: ignore[attr-defined]
                        if t["address"] == cmd[3] or t["name"] == cmd[3]:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    if cmd[3] == "t-impl-new":
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "t-impl-new",
                                    "name": "ver",
                                    "state": "finished",
                                    "status": None,
                                    "exit_code": 0,
                                }
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "wait"]:
                    return FakeResult(0, json.dumps({"ended": True, "reason": "exited"}))
                if cmd[:2] == ["hc", "read"]:
                    return FakeResult(0, "OK\n")
                if cmd[:2] == ["hc", "rm"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "send"]:
                    return FakeResult(0, json.dumps({"sent": True}))
                if cmd[:2] == ["hc", "run"]:
                    return FakeResult(0, json.dumps({"address": "t-impl-new"}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#19",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            rt = lead._load_runtime("baton:verify")
            rt["in_update_base"] = True
            rt["last_bounce_kind"] = "update_base"
            rt["base_updates"] = 0
            lead._save_runtime(rt)

            # 1st verify failure during update_base -> increments base_updates to 1 and bounces verify_failed
            (lead.issue_dir / "verify.1.json").write_text(
                json.dumps({"head": sha1, "passed": False, "failed_command": "pytest"}),
                encoding="utf-8",
            )
            act1, _, _, _ = lead.step()
            self.assertEqual(act1.kind, "verify_failed")
            self.assertEqual(lead._load_runtime("baton:impl")["base_updates"], 1)

            # 2nd verify failure during update_base -> escalates to baton:human!
            state["labels"] = ["baton:verify"]
            state["head"] = sha2
            (lead.issue_dir / "verify.2.json").write_text(
                json.dumps({"head": sha2, "passed": False, "failed_command": "pytest"}),
                encoding="utf-8",
            )
            act2, _, _, labels2 = lead.step()
            self.assertIsInstance(act2, EscalateHuman)
            self.assertIn("baton:human", labels2)
            self.assertIn("baton:needs-you", labels2)

            # Human removes baton:human -> resets base_updates and in_update_base to 0/False
            state["labels"] = ["baton:verify"]
            act3, _, _, _ = lead.step()
            self.assertIsInstance(act3, RunVerify)
            rt_cleared = lead._load_runtime("baton:verify")
            self.assertEqual(rt_cleared["base_updates"], 0)
            self.assertFalse(rt_cleared["in_update_base"])

    def test_m2_is_only_base_merge_checks_prev_head_and_l1_human_only_remove_resumes(self) -> None:
        prev_head = "aaaa000000000000000000000000000000000001"
        other_base_1 = "bbbb000000000000000000000000000000000002"
        other_base_2 = "cccc000000000000000000000000000000000003"
        merge_sha = "dddd000000000000000000000000000000000004"

        def runner_m2_mismatch(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:2] == ["git", "log"]:
                # Both parents are origin/main ancestors; prev_head was reset away!
                return FakeResult(0, f"{merge_sha} {other_base_1} {other_base_2}\n")
            if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
                return FakeResult(0 if cmd[3] in (other_base_1, other_base_2) else 1, "")
            return FakeResult(1, "", "unexpected")

        git_bad = GitClient(runner=runner_m2_mismatch)
        self.assertFalse(git_bad.is_only_base_merge(Path("."), prev_head, merge_sha, "origin/main"))

        def runner_m2_valid(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:2] == ["git", "log"]:
                return FakeResult(0, f"{merge_sha} {prev_head} {other_base_2}\n")
            if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
                return FakeResult(0 if cmd[3] == other_base_2 else 1, "")
            return FakeResult(1, "", "unexpected")

        git_ok = GitClient(runner=runner_m2_valid)
        self.assertTrue(git_ok.is_only_base_merge(Path("."), prev_head, merge_sha, "origin/main"))

        # L1: removing ONLY baton:human while leaving baton:needs-you in baton:impl resumes and strips baton:needs-you
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[verify]\nlocal = []\n[workspace]\nworktrees = "../wt"\n', encoding="utf-8")
            wt = root / "wt" / "issue-17"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            state: dict[str, object] = {"labels": ["baton:impl", "baton:needs-you"], "comments": []}

            def runner_l1(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 17,
                                "title": "l1",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/17",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--remove-label" and val in labels:
                            labels.remove(val)
                        elif flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, "[]")
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    return FakeResult(0, json.dumps({"id": 1}))
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, f"{prev_head}\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "get"]:
                    if cmd[3] == "tv-30":
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "tv-30",
                                    "name": "baton-sandbox-30-verify",
                                    "state": "stopped",
                                    "exit_code": 0,
                                    "labels": {},
                                }
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    return FakeResult(0, json.dumps({"address": "t-impl-17"}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#17",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner_l1),
                git=GitClient(runner=runner_l1),
                hc=HcClient(runner=runner_l1),
                status_reporter=lambda s: True,
            )
            rt = lead._load_runtime("baton:impl")
            rt["was_human_blocked"] = True
            rt["nudge_count"] = 1
            lead._save_runtime(rt)

            act, _, _, _ = lead.step()
            self.assertEqual(act, LaunchWorker(role="implementer"))
            self.assertEqual(state["labels"], ["baton:impl"])
            self.assertEqual(lead._load_runtime("baton:impl")["nudge_count"], 0)

    def test_worker_tab_skipped_without_space_and_warns_on_rename_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[verify]\nlocal = []\n[workspace]\nworktrees = "../wt"\n', encoding="utf-8")
            wt = root / "wt" / "issue-18"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            herdr_calls: list[list[str]] = []
            hc_runs: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 18,
                                "title": "tab fallback",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": "baton:impl"}],
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/18",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, "[]")
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, "[]")
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    return FakeResult(0, json.dumps({"id": 1}))
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, "aaaa1111\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "get"]:
                    if cmd[3] == "t-lead-with-space":
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "t-lead-with-space",
                                    "name": "baton-sandbox-18",
                                    "state": "live",
                                    "labels": {"herdr.space": "sp1"},
                                }
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": "t-impl-18"}))
                if cmd[0] == "herdr-app":
                    herdr_calls.append(cmd)
                    return FakeResult(1, "", "failed")
                return FakeResult(1, "", f"unexpected: {cmd}")

            # 1. Without HC_TERMINAL_ID / space id: no herdr.space label, no herdr-app call
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("HC_TERMINAL_ID", None)
                lead_no_space = TicketLead(
                    "vally/baton-sandbox#18",
                    repo_path=repo,
                    issues_root=root / "state_root-a",
                    gh=GitHubClient(runner=runner),
                    git=GitClient(runner=runner),
                    hc=HcClient(runner=runner),
                    status_reporter=lambda s: True,
                    tab_rename_sleep_fn=lambda _: None,
                )
                act, _, _, _ = lead_no_space.step()
                self.assertEqual(act, LaunchWorker(role="implementer"))
                self.assertEqual(herdr_calls, [])
                self.assertFalse(any(x.startswith("herdr.space=") for x in hc_runs[-1]))

            # 2. With space id and herdr-app failure: logs warning and succeeds
            with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t-lead-with-space"}):
                lead_warn = TicketLead(
                    "vally/baton-sandbox#18",
                    repo_path=repo,
                    issues_root=root / "state_root-b",
                    gh=GitHubClient(runner=runner),
                    git=GitClient(runner=runner),
                    hc=HcClient(runner=runner),
                    status_reporter=lambda s: True,
                    tab_rename_sleep_fn=lambda _: None,
                )
                act2, _, _, _ = lead_warn.step()
                self.assertEqual(act2, LaunchWorker(role="implementer"))
                self.assertIn("herdr.space=sp1", hc_runs[-1])
                self.assertGreaterEqual(len(herdr_calls), 5)
                self.assertIn("작업자 탭 이름을 바꾸지 못했습니다", lead_warn.log_path.read_text(encoding="utf-8"))

    def test_human_wait_sleeps_60s_and_resumes_when_labels_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = ["python3 -m unittest"]\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            worktree_dir = root / "wt" / "issue-3"
            worktree_dir.mkdir(parents=True)
            (worktree_dir / ".git").write_text("gitdir: ...", encoding="utf-8")

            clock = [5000.0]
            sleeps: list[float] = []
            wait_calls: list[list[str]] = []

            class _StopLoop(BaseException):
                pass

            state: dict[str, object] = {
                "labels": ["baton:impl", "baton:human", "baton:needs-you"],
                "terminals": [
                    {
                        "address": "t-lead-15",
                        "name": "baton-sandbox-15",
                        "state": "live",
                        "status": {"app": "baton", "state": "working"},
                        "turn": 0,
                        "labels": {
                            "harness.ticket": "vally/baton-sandbox#15",
                            "harness.role": "lead",
                            "herdr.space": "sp1",
                        },
                    }
                ],
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 3,
                                "title": "human",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/3",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, "[]")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {worktree_dir}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, "aaaa1111\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in state["terminals"]]}))  # type: ignore[attr-defined]
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in state["terminals"]:  # type: ignore[attr-defined]
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "wait"]:
                    wait_calls.append(cmd)
                    raise _StopLoop()
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, "[]")
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    return FakeResult(0, json.dumps({"id": 1}))
                if cmd[:2] == ["hc", "run"]:
                    self.assertEqual(wait_calls, [])
                    name = cmd[cmd.index("--name") + 1]
                    state["terminals"].append(  # type: ignore[attr-defined]
                        {
                            "address": "t-impl",
                            "name": name,
                            "state": "live",
                            "status": None,
                            "turn": 0,
                            "labels": {"harness.ticket": "vally/baton-sandbox#3", "harness.role": "implementer"},
                        }
                    )
                    return FakeResult(0, json.dumps({"address": "t-impl"}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            def fake_sleep(s: float) -> None:
                sleeps.append(s)
                clock[0] += s
                state["labels"] = ["baton:impl"]

            lead = TicketLead(
                "vally/baton-sandbox#3",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
                sleep_fn=fake_sleep,
                now_fn=lambda: clock[0],
            )
            rt = lead._load_runtime("baton:impl")
            rt["nudge_count"] = 1
            rt["stage_started_at"] = 0.0
            lead._save_runtime(rt)

            with self.assertRaises(_StopLoop):
                lead.run()

            self.assertEqual(sleeps, [60])
            self.assertEqual(len(wait_calls), 1)
            rt_after = lead._load_runtime("baton:impl")
            self.assertEqual(rt_after["nudge_count"], 0)
            self.assertGreaterEqual(rt_after["stage_started_at"], 5060.0)

    def test_verify_timeout_human_clear_reruns_verify_and_review_rejects_old_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = ["cmd1", "cmd2"]\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            worktree_dir = root / "wt" / "issue-4"
            worktree_dir.mkdir(parents=True)
            (worktree_dir / ".git").write_text("gitdir: ...", encoding="utf-8")
            sha1 = "bbbb111122223333444455556666777788889999"
            sha2 = "cccc111122223333444455556666777788889999"

            clock = [1000.0]
            wait_timeouts: list[int] = []
            state: dict[str, object] = {"labels": ["baton:verify"], "comments": [], "head": sha1}

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 4,
                                "title": "m1-m4",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/4",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--remove-label" and val in labels:
                            labels.remove(val)
                        elif flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, "[]")
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {worktree_dir}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, f"{state['head']}\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    if target in ("baton-sandbox-4-verify", "t-ver"):
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "t-ver",
                                    "name": target,
                                    "state": "finished" if len(wait_timeouts) in (1, 3) else "live",
                                    "status": None,
                                    "exit_code": 0 if len(wait_timeouts) in (1, 3) else None,
                                    "labels": {"harness.ticket": "vally/baton-sandbox#4", "harness.role": "verify"},
                                }
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    return FakeResult(0, json.dumps({"address": "t-ver"}))
                if cmd[:2] == ["hc", "wait"]:
                    t_arg = int(cmd[cmd.index("--timeout") + 1])
                    wait_timeouts.append(t_arg)
                    if len(wait_timeouts) in (1, 3):
                        clock[0] += 1000.0
                        return FakeResult(0, json.dumps({"ended": True, "reason": "exited"}))
                    clock[0] += 900.0
                    return FakeResult(0, json.dumps({"ended": False, "reason": "timeout"}))
                if cmd[:2] == ["hc", "read"]:
                    return FakeResult(0, "ok\n")
                if cmd[:2] in (["hc", "kill"], ["hc", "rm"]):
                    return FakeResult(0, "")
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#4",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
                now_fn=lambda: clock[0],
            )
            # 1. RunVerify shares 1800s budget and times out -> next step escalates!
            lead.step()
            self.assertEqual(wait_timeouts, [1800, 800])
            act, _, _, _ = lead.step()
            self.assertIsInstance(act, EscalateHuman)

            # 2. Human clears baton:human & baton:needs-you WITHOUT changing HEAD -> re-runs verify instead of re-escalating!
            state["labels"] = ["baton:verify"]
            act_rerun, _, _, _ = lead.step()
            self.assertIsInstance(act_rerun, RunVerify)

            # 3. Verify-2 New Issue #2: during 2nd review on sha2 with runtime.json lost, old review.1.json (head=sha1) is ignored!
            state["labels"] = ["baton:review"]
            state["head"] = sha2
            (lead.issue_dir / "review.1.json").write_text(
                json.dumps({"head": sha1, "findings": []}), encoding="utf-8"
            )
            lead.runtime_path.unlink(missing_ok=True)
            act_rev, _, _, _ = lead.step()
            self.assertEqual(act_rev, LaunchWorker(role="reviewer"))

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
            self.assertEqual(rows[0]["lead"], "blocked")
            self.assertIn("vally/baton-sandbox#1", out.getvalue())

    def test_cli_models_and_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "ok.md"
            draft.write_text(VALID_FEATURE, encoding="utf-8")
            self.assertEqual(cli_main(["issue", "lint", str(draft)]), 0)
            bad = Path(tmp) / "bad.md"
            bad.write_text("## 종류\nbad\n", encoding="utf-8")
            self.assertNotEqual(cli_main(["issue", "lint", str(bad)]), 0)
            self.assertEqual(cli_main(["models"]), 0)

    def test_verify5_m1_base_updates_kept_until_mergeable_and_m2_clears_in_update_base_on_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[verify]\nlocal = []\n[workspace]\nworktrees = "../wt"\n', encoding="utf-8")
            wt = root / "wt" / "issue-22"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha_prev = "aaaa000000000000000000000000000000000001"
            sha_origin = "bbbb000000000000000000000000000000000002"
            sha_new = "cccc000000000000000000000000000000000003"
            state: dict[str, object] = {
                "labels": ["baton:verify"],
                "comments": [],
                "mergeable": "CONFLICTING",
                "only_merge": True,
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 22,
                                "title": "m1-m2",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": l} for l in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/22",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    it = iter(cmd[4:])
                    for flag in it:
                        val = next(it)
                        labels = state["labels"]  # type: ignore[assignment]
                        if flag == "--remove-label" and val in labels:
                            labels.remove(val)
                        elif flag == "--add-label" and val not in labels:
                            labels.append(val)
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 40,
                                "url": "https://github.com/vally/baton-sandbox/pull/40",
                                "state": "OPEN",
                                "headRefName": "h/22",
                                "headRefOid": sha_new,
                                "baseRefName": "main",
                                "mergeCommit": None,
                                "mergeable": state["mergeable"],
                            }
                        ),
                    )
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, f"{sha_new}\n")
                if cmd[:2] == ["git", "log"]:
                    if state["only_merge"]:
                        return FakeResult(0, f"{sha_new} {sha_prev} {sha_origin}\n")
                    return FakeResult(0, f"{sha_new} other\n")
                if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
                    return FakeResult(0 if cmd[3] == sha_origin else 1, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#22",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            rt = lead._load_runtime("baton:verify")
            rt["pr_number"] = 40
            rt["in_update_base"] = True
            rt["last_bounce_kind"] = "update_base"
            rt["pre_update_head"] = sha_prev
            rt["base_updates"] = 1
            lead._save_runtime(rt)
            (lead.issue_dir / "verify.1.json").write_text(
                json.dumps({"head": sha_new, "passed": True}),
                encoding="utf-8",
            )

            # M1: EnterShipWait while still CONFLICTING does NOT reset base_updates!
            lead.step()
            rt_ship = lead._load_runtime("baton:ship-wait")
            self.assertEqual(rt_ship["base_updates"], 1)
            self.assertFalse(rt_ship["in_update_base"])

            # Once MERGEABLE is observed, base_updates resets to 0
            state["mergeable"] = "MERGEABLE"
            lead.step()
            self.assertEqual(lead._load_runtime("baton:ship-wait")["base_updates"], 0)

            # M2: Transitioning to baton:review after update_base clears in_update_base
            state["labels"] = ["baton:verify"]
            state["only_merge"] = False
            rt_m2 = lead._load_runtime("baton:verify")
            rt_m2["in_update_base"] = True
            rt_m2["last_bounce_kind"] = "update_base"
            rt_m2["base_updates"] = 1
            lead._save_runtime(rt_m2)
            act_m2, _, _, _ = lead.step()
            self.assertEqual(act_m2, ChangeStage(next_stage="baton:review"))
            self.assertFalse(lead._load_runtime("baton:review")["in_update_base"])

    def test_verify5_l1_turn_read_before_tab_rename_and_l2_retry_space_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[verify]\nlocal = []\n[workspace]\nworktrees = "../wt"\n', encoding="utf-8")
            wt = root / "wt" / "issue-23"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            worker_turn = [0]
            lead_get_calls = [0]
            call_order: list[str] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 23,
                                "title": "l1-l2",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": "baton:impl"}],
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/23",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, "[]")
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, "[]")
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    return FakeResult(0, json.dumps({"id": 1}))
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, "aaaa1111\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    if target == "t-lead-23":
                        lead_get_calls[0] += 1
                        if lead_get_calls[0] == 1:
                            # L2: transient failure on 1st call
                            return FakeResult(1, "", "temporary socket error")
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "t-lead-23",
                                    "name": "baton-sandbox-23",
                                    "state": "live",
                                    "labels": {"herdr.space": "sp1"},
                                }
                            ),
                        )
                    if target == "t-impl-23":
                        call_order.append("hc_get_worker")
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "t-impl-23",
                                    "name": "baton-sandbox-23-impl",
                                    "state": "live",
                                    "status": None,
                                    "turn": worker_turn[0],
                                    "labels": {},
                                }
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    call_order.append("hc_run")
                    return FakeResult(0, json.dumps({"address": "t-impl-23", "turn": 0}))
                if cmd[:2] == ["herdr-app", "ls"]:
                    call_order.append("herdr_ls")
                    # Simulate worker completing fast turn DURING tab lookup!
                    worker_turn[0] = 1
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "spaces": [
                                    {
                                        "id": "sp1",
                                        "tabs": [{"id": "adopt:tb:t-impl-23", "terminals": [{"terminal": "t-impl-23"}]}],
                                    }
                                ]
                            }
                        ),
                    )
                if cmd[:3] == ["herdr-app", "do", "tab.rename"]:
                    call_order.append("tab_rename")
                    return FakeResult(0, json.dumps({"ok": True}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t-lead-23"}):
                lead = TicketLead(
                    "vally/baton-sandbox#23",
                    repo_path=repo,
                    issues_root=root / "state_root",
                    gh=GitHubClient(runner=runner),
                    git=GitClient(runner=runner),
                    hc=HcClient(runner=runner),
                    status_reporter=lambda s: True,
                    tab_rename_sleep_fn=lambda _: None,
                )
                # L2: 1st call fails transiently -> does NOT cache None; 2nd call succeeds & caches!
                self.assertIsNone(lead._get_herdr_space_id())
                self.assertEqual(lead._get_herdr_space_id(), "sp1")
                self.assertEqual(lead._get_herdr_space_id(), "sp1")
                self.assertEqual(lead_get_calls[0], 2)

                # L1: hc_get_worker happens BEFORE herdr_ls / tab_rename, so launch_turn is 0 (not 1)!
                lead.step()
                self.assertEqual(call_order, ["hc_run", "hc_get_worker", "herdr_ls", "tab_rename"])
                self.assertEqual(lead._load_runtime("baton:impl")["worker_turns"]["implementer"], 0)

    def test_selective_verify_steps_and_skip_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                """
[verify]
local = ["echo always"]

[[verify.step]]
run = "pytest backend"
when = ["backend/**/*.py"]

[[verify.step]]
run = "npm test"
when = ["frontend/**"]

[workspace]
worktrees = "../wt"
""",
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-30"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha1 = "1111000000000000000000000000000000000001"
            changed_state = {"files": ["backend/app.py"]}
            ran_cmds: list[str] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 30,
                                "title": "selective verify",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": "baton:verify"}],
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/30",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 30,
                                    "url": "https://github.com/vally/baton-sandbox/pull/30",
                                    "state": "OPEN",
                                    "headRefName": "h/30",
                                    "headRefOid": sha1,
                                    "baseRefName": "main",
                                    "title": "selective verify",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    if "POST" in cmd:
                        body_arg = next((tok[len("body=") :] for tok in cmd if tok.startswith("body=")), "")
                        if STATUSBOARD_MARKER not in body_arg:
                            state["comments"].append(body_arg)  # type: ignore[attr-defined]
                        return FakeResult(0, json.dumps({"id": 100}))
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{sha1}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "fetch"]:
                    return FakeResult(0, "")
                if cmd[:6] == ["git", "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames"]:
                    return FakeResult(0, "\n".join(changed_state["files"]) + "\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "get"]:
                    if cmd[3] == "tv-30":
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "tv-30",
                                    "name": "baton-sandbox-30-verify",
                                    "state": "stopped",
                                    "exit_code": 0,
                                    "labels": {},
                                }
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    idx = cmd.index("--")
                    ran_cmds.append(cmd[idx + 3])
                    return FakeResult(0, json.dumps({"address": "tv-30"}))
                if cmd[:2] == ["hc", "wait"]:
                    return FakeResult(0, json.dumps({"reason": "exited"}))
                if cmd[:2] == ["hc", "read"]:
                    return FakeResult(0, "ok\n")
                if cmd[:2] == ["hc", "rm"]:
                    return FakeResult(0, "{}")
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#30",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )

            # 1) backend/app.py changed -> runs echo always + pytest backend, skips npm test
            action, _, _, _ = lead.step()
            self.assertEqual(action, RunVerify(head=sha1))
            self.assertEqual(ran_cmds, ["echo always", "pytest backend"])
            v1 = json.loads((lead.issue_dir / "verify.1.json").read_text(encoding="utf-8"))
            self.assertTrue(v1["passed"])
            self.assertEqual(v1["ran_commands"], ["echo always", "pytest backend"])
            self.assertEqual(v1["skipped_commands"], ["npm test"])
            rt1 = lead._load_runtime("baton:verify")
            self.assertEqual(rt1["history"][-1]["result"], "검증 #1 통과 (2개 실행, 1개 건너뜀)")
            self.assertEqual(rt1["history"][-1]["note"], "")

            # 2) Only selective steps, changed file is docs/note.md -> all skipped -> passes
            (repo / "baton.toml").write_text(
                '[[verify.step]]\nrun = "pytest backend"\nwhen = ["backend/**/*.py"]\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            lead.repo_cfg = load_repo_config(repo)
            (lead.issue_dir / "verify.1.json").unlink()
            changed_state["files"] = ["docs/note.md"]
            ran_cmds.clear()

            action2, _, _, _ = lead.step()
            self.assertEqual(action2, RunVerify(head=sha1))
            self.assertEqual(ran_cmds, [])
            v2 = json.loads((lead.issue_dir / "verify.2.json").read_text(encoding="utf-8"))
            self.assertTrue(v2["passed"])
            self.assertEqual(v2["ran_commands"], [])
            self.assertEqual(v2["skipped_commands"], ["pytest backend"])
            rt2 = lead._load_runtime("baton:verify")
            self.assertEqual(rt2["history"][-1]["result"], "검증 #2 건너뜀 (돌릴 명령 없음)")
            self.assertEqual(rt2["history"][-1]["note"], "")

    def test_github_checks_wait_fail_log_bounce_pass_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                """
[verify]
local = []

[checks]
required = ["ci-ok"]
timeout_minutes = 30

[workspace]
worktrees = "../wt"
""",
                encoding="utf-8",
            )
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            wt = root / "wt" / "issue-31"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha1 = "aaaa000000000000000000000000000000000001"
            sha2 = "bbbb000000000000000000000000000000000002"
            now_val = [1000.0]
            long_failed_log = "\n".join(f"line-{i}" for i in range(1, 201))
            state: dict[str, object] = {
                "labels": ["baton:verify"],
                "head": sha1,
                "rollup_head": "0000000000000000000000000000000000000000",
                "rollup": [],
                "sent_messages": [],
                "comments": [],
            }

            lead_term = {
                "address": "t31",
                "name": "baton-sandbox-31",
                "state": "live",
                "status": {"app": "baton", "state": "working"},
                "labels": {"harness.ticket": "vally/baton-sandbox#31", "harness.role": "lead"},
            }
            impl_term = {
                "address": "ti31",
                "name": "baton-sandbox-31-impl",
                "state": "live",
                "status": {"app": "agy", "state": "done"},
                "turn": 1,
                "labels": {"harness.ticket": "vally/baton-sandbox#31", "harness.role": "implementer"},
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    if lbl not in state["labels"]:  # type: ignore[operator]
                        return FakeResult(0, "[]")
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 31,
                                    "title": "checks test",
                                    "body": VALID_FEATURE,
                                    "author": {"login": "vally"},
                                    "labels": [{"name": n} for n in state["labels"]],  # type: ignore[attr-defined]
                                    "state": "OPEN",
                                    "url": "https://github.com/vally/baton-sandbox/issues/31",
                                    "createdAt": "2026-12-13T09:00:00Z",
                                    "updatedAt": "2026-12-13T09:00:00Z",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 31,
                                "title": "checks test",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": n} for n in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/31",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    cur = list(state["labels"])  # type: ignore[arg-type]
                    for i, tok in enumerate(cmd):
                        if tok == "--add-label" and cmd[i + 1] not in cur:
                            cur.append(cmd[i + 1])
                        if tok == "--remove-label" and cmd[i + 1] in cur:
                            cur.remove(cmd[i + 1])
                    state["labels"] = cur
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "issue", "comment"]:
                    state["comments"].append(cmd[cmd.index("--body") + 1])  # type: ignore[attr-defined]
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 1715,
                                    "url": "https://github.com/vally/baton-sandbox/pull/1715",
                                    "state": "OPEN",
                                    "headRefName": "h/31",
                                    "headRefOid": state["head"],
                                    "baseRefName": "main",
                                    "title": "checks test",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "headRefOid": state["rollup_head"],
                                    "statusCheckRollup": state["rollup"],
                                }
                            ),
                        )
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 1715,
                                "url": "https://github.com/vally/baton-sandbox/pull/1715",
                                "state": "OPEN",
                                "headRefName": "h/31",
                                "headRefOid": state["head"],
                                "baseRefName": "main",
                                "title": "checks test",
                                "mergeable": "MERGEABLE",
                            }
                        ),
                    )
                if cmd[:5] == ["gh", "run", "view", "--job", "150959809606"]:
                    return FakeResult(0, long_failed_log)
                if cmd[:5] == ["gh", "run", "view", "--job", "150959809605"]:
                    raise AssertionError("required aggregator job ci-ok log should not be fetched when lint failed")
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    if "POST" in cmd:
                        body_arg = next((tok[len("body=") :] for tok in cmd if tok.startswith("body=")), "")
                        if STATUSBOARD_MARKER not in body_arg:
                            state["comments"].append(body_arg)  # type: ignore[attr-defined]
                        return FakeResult(0, json.dumps({"id": 100}))
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{state['head']}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    if any("harness.role=lead" in tok for tok in cmd):
                        return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(lead_term)]}))
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(lead_term), _hc_ls_item(impl_term)]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    if target == "t31":
                        return FakeResult(0, json.dumps(_hc_get_item(lead_term)))
                    if target == "ti31":
                        return FakeResult(0, json.dumps(_hc_get_item(impl_term)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "send"]:
                    state["sent_messages"].append(cmd[-1])  # type: ignore[attr-defined]
                    return FakeResult(0, "{}")
                if cmd[:2] in (["hc", "kill"], ["hc", "rm"]):
                    return FakeResult(0, "{}")
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#31",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
                now_fn=lambda: now_val[0],
            )

            # 1) Local verify passes (empty commands)
            a1, _, _, _ = lead.step()
            self.assertEqual(a1, RunVerify(head=sha1))

            # 2) rollup headRefOid mismatches sha1 -> waits with waiting_checks=True
            a2, _, _, _ = lead.step()
            self.assertEqual(a2, Wait(lead_status="working", reason="GitHub 검사 대기 중"))
            self.assertTrue(lead._load_runtime("baton:verify")["waiting_checks"])

            # baton status shows `checks` next to lead status
            out = io.StringIO()
            rows = collect_status(
                projects_path=projects,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=out,
                now_ts=now_val[0],
            )
            self.assertEqual(rows[0]["lead"], "working checks")
            self.assertIn("working checks", out.getvalue())

            # 3) matching head, but check is STALE -> still waits
            state["rollup_head"] = sha1
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "STALE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/150959809605",
                    "workflowName": "CI",
                }
            ]
            a3, _, _, _ = lead.step()
            self.assertEqual(a3, Wait(lead_status="working", reason="GitHub 검사 대기 중"))

            # 4) ci-ok (required) fails AND lint (non-required) fails -> resolves checks.1.json & fetches only lint log (last 120 lines)
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/49075921007/job/150959809605",
                    "workflowName": "CI",
                },
                {
                    "__typename": "CheckRun",
                    "name": "lint",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/49075921007/job/150959809606",
                    "workflowName": "Lint",
                },
            ]
            a4, _, _, _ = lead.step()
            self.assertEqual(a4, CheckPRChecks(head=sha1))
            c1 = json.loads((lead.issue_dir / "checks.1.json").read_text(encoding="utf-8"))
            self.assertEqual(c1, {"head": sha1, "passed": False, "failed": ["ci-ok", "lint"], "timed_out": False})
            log_text = (lead.issue_dir / "checks.1.log").read_text(encoding="utf-8")
            self.assertNotIn("line-80\n", log_text)
            self.assertIn("line-81", log_text)
            self.assertIn("line-200", log_text)
            self.assertIn("https://github.com/vally/baton-sandbox/actions/runs/49075921007/job/150959809605", log_text)
            self.assertIn("# lint", log_text)
            self.assertNotIn("# ci-ok", log_text)

            # 5) Next step bounces to baton:impl with checks_failed sharing verify_bounces
            a5, _, _, _ = lead.step()
            self.assertEqual(a5, SendToWorker(role="implementer", kind="checks_failed", next_stage="baton:impl", archive_impl=True))
            rt5 = lead._load_runtime("baton:impl")
            self.assertEqual(rt5["verify_bounces"], 1)
            self.assertFalse(rt5["waiting_checks"])
            self.assertIn("checks.1.log", state["sent_messages"][-1])  # type: ignore[index]

            # 6) New commit on baton:verify passes local verify and GitHub checks -> moves to baton:review
            state["labels"] = ["baton:verify"]
            state["head"] = sha2
            state["rollup_head"] = sha2
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/2/job/222",
                    "workflowName": "CI",
                }
            ]
            lead.step()  # RunVerify sha2
            lead.step()  # CheckPRChecks sha2 -> writes checks.2.json
            c2 = json.loads((lead.issue_dir / "checks.2.json").read_text(encoding="utf-8"))
            self.assertTrue(c2["passed"])
            a8, _, _, _ = lead.step()
            self.assertEqual(a8, ChangeStage(next_stage="baton:review"))
            history_results = [row["result"] for row in lead._load_runtime("baton:review")["history"]]
            self.assertIn("GitHub 검사 #1 실패 (ci-ok, lint)", history_results)
            self.assertIn("GitHub 검사 #2 통과 (ci-ok)", history_results)

    def test_github_checks_timeout_escalates_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = []\n[checks]\nrequired = ["ci-ok"]\ntimeout_minutes = 5\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-32"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha1 = "cccc000000000000000000000000000000000001"
            now_val = [1000.0]
            state: dict[str, object] = {"labels": ["baton:verify"], "comments": []}

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 32,
                                "title": "timeout test",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": n} for n in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/32",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    cur = list(state["labels"])  # type: ignore[arg-type]
                    for i, tok in enumerate(cmd):
                        if tok == "--add-label" and cmd[i + 1] not in cur:
                            cur.append(cmd[i + 1])
                        if tok == "--remove-label" and cmd[i + 1] in cur:
                            cur.remove(cmd[i + 1])
                    state["labels"] = cur
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "issue", "comment"]:
                    state["comments"].append(cmd[cmd.index("--body") + 1])  # type: ignore[attr-defined]
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 32,
                                    "url": "https://github.com/vally/baton-sandbox/pull/32",
                                    "state": "OPEN",
                                    "headRefName": "h/32",
                                    "headRefOid": sha1,
                                    "baseRefName": "main",
                                    "title": "timeout test",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(0, json.dumps({"headRefOid": sha1, "statusCheckRollup": []}))
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 32,
                                "url": "https://github.com/vally/baton-sandbox/pull/32",
                                "state": "OPEN",
                                "headRefName": "h/32",
                                "headRefOid": sha1,
                                "baseRefName": "main",
                                "title": "timeout test",
                                "mergeable": "MERGEABLE",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    if "POST" in cmd:
                        body_arg = next((tok[len("body=") :] for tok in cmd if tok.startswith("body=")), "")
                        if STATUSBOARD_MARKER not in body_arg:
                            state["comments"].append(body_arg)  # type: ignore[attr-defined]
                        return FakeResult(0, json.dumps({"id": 100}))
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{sha1}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#32",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
                now_fn=lambda: now_val[0],
            )
            lead.step()  # RunVerify (empty)
            lead.step()  # Wait for checks (sets checks_started_at = 1000.0)

            now_val[0] = 1000.0 + 5 * 60 + 1
            act, _, _, _ = lead.step()
            self.assertIsInstance(act, EscalateHuman)
            self.assertIn("baton:human", state["labels"])  # type: ignore[operator]
            self.assertIn("baton:needs-you", state["labels"])  # type: ignore[operator]
            self.assertEqual(len(state["comments"]), 1)  # type: ignore[arg-type]
            c1 = json.loads((lead.issue_dir / "checks.1.json").read_text(encoding="utf-8"))
            self.assertTrue(c1["timed_out"])
            self.assertFalse(c1["passed"])

            # Subsequent step does not duplicate comment
            lead.step()
            self.assertEqual(len(state["comments"]), 1)  # type: ignore[arg-type]

            # Clearing baton:human bumps min_verify_index & min_checks_index and resets checks_started_at
            state["labels"] = ["baton:verify", "baton:needs-you"]
            act_verify, _, _, _ = lead.step()
            self.assertEqual(act_verify, RunVerify(head=sha1))
            act_resume, _, _, _ = lead.step()
            self.assertEqual(act_resume, Wait(lead_status="working", reason="GitHub 검사 대기 중"))
            self.assertEqual(lead._load_runtime("baton:verify")["min_checks_index"], 2)

    def test_verify6_h1_checks_index_uses_json_and_verify_without_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = []\n[checks]\nrequired = ["ci-ok"]\ntimeout_minutes = 30\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-41"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha1 = "1111000000000000000000000000000000000041"
            sha2 = "2222000000000000000000000000000000000041"
            run_view_calls: list[str] = []
            state: dict[str, object] = {
                "labels": ["baton:verify"],
                "head": sha2,
                "rollup_head": sha2,
                "rollup": [
                    {
                        "__typename": "CheckRun",
                        "name": "ci-ok",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/49103984402/job/151048341316",
                        "workflowName": "CI",
                        "startedAt": "2026-12-13T10:00:00Z",
                        "completedAt": "2026-12-13T10:02:00Z",
                    }
                ],
                "sent_messages": [],
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 41,
                                "title": "h1 repro",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": n} for n in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/41",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    cur = list(state["labels"])  # type: ignore[arg-type]
                    for i, tok in enumerate(cmd):
                        if tok == "--add-label" and cmd[i + 1] not in cur:
                            cur.append(cmd[i + 1])
                        if tok == "--remove-label" and cmd[i + 1] in cur:
                            cur.remove(cmd[i + 1])
                    state["labels"] = cur
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 41,
                                    "url": "https://github.com/vally/baton-sandbox/pull/41",
                                    "state": "OPEN",
                                    "headRefName": "h/41",
                                    "headRefOid": state["head"],
                                    "baseRefName": "main",
                                    "title": "h1 repro",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(
                            0,
                            json.dumps({"headRefOid": state["rollup_head"], "statusCheckRollup": state["rollup"]}),
                        )
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 41,
                                "url": "https://github.com/vally/baton-sandbox/pull/41",
                                "state": "OPEN",
                                "headRefName": "h/41",
                                "headRefOid": state["head"],
                                "baseRefName": "main",
                                "title": "h1 repro",
                                "mergeable": "MERGEABLE",
                            }
                        ),
                    )
                if cmd[:4] == ["gh", "run", "view", "--job"]:
                    run_view_calls.append(cmd[4])
                    return FakeResult(0, "error line 1\nerror line 2\n")
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    return FakeResult(0, json.dumps({"id": 100}))
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{state['head']}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "terminals": [
                                    _hc_ls_item(
                                        {
                                            "address": "ti41",
                                            "name": "baton-sandbox-41-impl",
                                            "state": "live",
                                            "status": {"state": "done"},
                                            "turn": 1,
                                        }
                                    )
                                ]
                            }
                        ),
                    )
                if cmd[:2] == ["hc", "get"]:
                    if cmd[3] == "ti41":
                        return FakeResult(
                            0,
                            json.dumps(
                                _hc_get_item(
                                    {
                                        "address": "ti41",
                                        "name": "baton-sandbox-41-impl",
                                        "state": "live",
                                        "status": {"state": "done"},
                                        "turn": 1,
                                        "labels": {"harness.ticket": "vally/baton-sandbox#41", "harness.role": "implementer"},
                                    }
                                )
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "send"]:
                    state["sent_messages"].append(cmd[-1])  # type: ignore[attr-defined]
                    return FakeResult(0, "{}")
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#41",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            # Round 1 had verify.1.json (no .log) and checks.1.json passed (no .log), then bounced -> min_*_index = 2
            (lead.issue_dir / "verify.1.json").write_text(
                json.dumps({"head": sha1, "passed": True}), encoding="utf-8"
            )
            (lead.issue_dir / "checks.1.json").write_text(
                json.dumps({"head": sha1, "passed": True, "failed": [], "timed_out": False}),
                encoding="utf-8",
            )
            rt = lead._load_runtime("baton:verify")
            rt["min_verify_index"] = 2
            rt["min_checks_index"] = 2
            lead._save_runtime(rt)

            a1, _, _, _ = lead.step()  # RunVerify -> must write verify.2.json, NOT overwrite verify.1.json
            self.assertEqual(a1, RunVerify(head=sha2))
            self.assertTrue((lead.issue_dir / "verify.2.json").exists())
            self.assertEqual(json.loads((lead.issue_dir / "verify.1.json").read_text(encoding="utf-8"))["head"], sha1)

            a2, _, _, _ = lead.step()  # CheckPRChecks -> must write checks.2.json & checks.2.log, NOT overwrite checks.1.json
            self.assertEqual(a2, CheckPRChecks(head=sha2))
            self.assertEqual(
                json.loads((lead.issue_dir / "checks.1.json").read_text(encoding="utf-8")),
                {"head": sha1, "passed": True, "failed": [], "timed_out": False},
            )
            self.assertTrue((lead.issue_dir / "checks.2.json").exists())
            self.assertTrue((lead.issue_dir / "checks.2.log").exists())

            # Next step must bounce once (not repeat CheckPRChecks)
            a3, _, _, _ = lead.step()
            self.assertEqual(
                a3,
                SendToWorker(role="implementer", kind="checks_failed", next_stage="baton:impl", archive_impl=True),
            )
            self.assertEqual(run_view_calls, ["151048341316"])
            self.assertIn("checks.2.log", state["sent_messages"][-1])  # type: ignore[index]

    def test_verify6_h2_update_base_keeps_base_updates_when_mergeable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = []\n[checks]\nrequired = ["ci-ok"]\ntimeout_minutes = 30\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-42"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha0 = "0000000000000000000000000000000000000042"
            sha1 = "1111000000000000000000000000000000000042"
            sha2 = "2222000000000000000000000000000000000042"
            state: dict[str, object] = {
                "labels": ["baton:ship-wait", "baton:needs-you"],
                "head": sha0,
                "pr_head": sha0,
                "mergeable": "CONFLICTING",
                "comments": [],
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 42,
                                "title": "h2 repro",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": n} for n in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/42",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    cur = list(state["labels"])  # type: ignore[arg-type]
                    for i, tok in enumerate(cmd):
                        if tok == "--add-label" and cmd[i + 1] not in cur:
                            cur.append(cmd[i + 1])
                        if tok == "--remove-label" and cmd[i + 1] in cur:
                            cur.remove(cmd[i + 1])
                    state["labels"] = cur
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 42,
                                    "url": "https://github.com/vally/baton-sandbox/pull/42",
                                    "state": "OPEN",
                                    "headRefName": "h/42",
                                    "headRefOid": state["pr_head"],
                                    "baseRefName": "main",
                                    "title": "h2 repro",
                                    "mergeable": state["mergeable"],
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "headRefOid": state["pr_head"],
                                    "statusCheckRollup": [
                                        {
                                            "__typename": "CheckRun",
                                            "name": "ci-ok",
                                            "status": "COMPLETED",
                                            "conclusion": "FAILURE",
                                            "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/99",
                                            "workflowName": "CI",
                                            "startedAt": "2026-12-13T10:00:00Z",
                                            "completedAt": "2026-12-13T10:01:00Z",
                                        }
                                    ],
                                }
                            ),
                        )
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 42,
                                "url": "https://github.com/vally/baton-sandbox/pull/42",
                                "state": "OPEN",
                                "headRefName": "h/42",
                                "headRefOid": state["pr_head"],
                                "baseRefName": "main",
                                "title": "h2 repro",
                                "mergeable": state["mergeable"],
                            }
                        ),
                    )
                if cmd[:4] == ["gh", "run", "view", "--job"]:
                    return FakeResult(0, "failed log\n")
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    if "POST" in cmd:
                        body_arg = next((tok[len("body=") :] for tok in cmd if tok.startswith("body=")), "")
                        if STATUSBOARD_MARKER not in body_arg:
                            state["comments"].append(body_arg)  # type: ignore[attr-defined]
                        return FakeResult(0, json.dumps({"id": 100}))
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{state['head']}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "push"]:
                    state["pr_head"] = state["head"]
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "get"]:
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    return FakeResult(0, json.dumps({"address": "ti42"}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#42",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            # 1) CONFLICTING in baton:ship-wait -> update_base (in_update_base=True)
            a1, _, _, _ = lead.step()
            self.assertEqual(
                a1,
                SendToWorker(role="implementer", kind="update_base", next_stage="baton:impl", archive_impl=True),
            )
            # 2) Implementer resolves conflict -> PR becomes MERGEABLE! First checks failure -> base_updates becomes 1
            state["head"] = sha1
            state["mergeable"] = "MERGEABLE"
            (lead.issue_dir / "impl.json").write_text(
                json.dumps({"head": sha1, "title": "merge base", "summary": "resolved"}),
                encoding="utf-8",
            )
            lead.step()  # PublishPR -> baton:verify
            lead.step()  # RunVerify (empty)
            lead.step()  # CheckPRChecks -> fails
            a_bounce, _, _, _ = lead.step()
            self.assertEqual(
                a_bounce,
                SendToWorker(role="implementer", kind="checks_failed", next_stage="baton:impl", archive_impl=True),
            )
            rt_mid = lead._load_runtime("baton:impl")
            self.assertEqual(rt_mid["base_updates"], 1)
            self.assertTrue(rt_mid["in_update_base"])

            # 3) Next step in baton:impl with PR MERGEABLE must NOT reset base_updates!
            state["head"] = sha2
            (lead.issue_dir / "impl.json").write_text(
                json.dumps({"head": sha2, "title": "fix checks", "summary": "attempt 2"}),
                encoding="utf-8",
            )
            lead.step()  # PublishPR -> baton:verify (must keep base_updates == 1)
            self.assertEqual(lead._load_runtime("baton:verify")["base_updates"], 1)
            lead.step()  # RunVerify (empty)
            lead.step()  # CheckPRChecks -> fails 2nd time
            a_esc, _, _, _ = lead.step()
            self.assertIsInstance(a_esc, EscalateHuman)
            self.assertIn("baton:human", state["labels"])  # type: ignore[operator]

    def test_verify6_m1_resolved_checks_clears_timer_and_survives_elapsed_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = []\n[checks]\nrequired = ["ci-ok"]\ntimeout_minutes = 5\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-43"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha1 = "3333000000000000000000000000000000000043"
            now_val = [1000.0]
            state: dict[str, object] = {
                "labels": ["baton:verify"],
                "conclusion": "",
                "status": "IN_PROGRESS",
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 43,
                                "title": "m1 repro",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": n} for n in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/43",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    cur = list(state["labels"])  # type: ignore[arg-type]
                    for i, tok in enumerate(cmd):
                        if tok == "--add-label" and cmd[i + 1] not in cur:
                            cur.append(cmd[i + 1])
                        if tok == "--remove-label" and cmd[i + 1] in cur:
                            cur.remove(cmd[i + 1])
                    state["labels"] = cur
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 43,
                                    "url": "https://github.com/vally/baton-sandbox/pull/43",
                                    "state": "OPEN",
                                    "headRefName": "h/43",
                                    "headRefOid": sha1,
                                    "baseRefName": "main",
                                    "title": "m1 repro",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "headRefOid": sha1,
                                    "statusCheckRollup": [
                                        {
                                            "__typename": "CheckRun",
                                            "name": "ci-ok",
                                            "status": state["status"],
                                            "conclusion": state["conclusion"],
                                            "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/10",
                                            "workflowName": "CI",
                                        }
                                    ],
                                }
                            ),
                        )
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 43,
                                "url": "https://github.com/vally/baton-sandbox/pull/43",
                                "state": "OPEN",
                                "headRefName": "h/43",
                                "headRefOid": sha1,
                                "baseRefName": "main",
                                "title": "m1 repro",
                                "mergeable": "MERGEABLE",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    return FakeResult(0, json.dumps({"id": 100}))
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{sha1}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#43",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
                now_fn=lambda: now_val[0],
            )
            lead.step()  # RunVerify (empty)
            lead.step()  # CheckPRChecks -> IN_PROGRESS, sets checks_started_at = 1000.0
            self.assertEqual(lead._load_runtime("baton:verify")["checks_started_at"], 1000.0)

            # Passed right before timeout
            now_val[0] = 1200.0
            state["status"] = "COMPLETED"
            state["conclusion"] = "SUCCESS"
            act_pass, _, _, _ = lead.step()
            self.assertEqual(act_pass, CheckPRChecks(head=sha1))
            self.assertIsNone(lead._load_runtime("baton:verify")["checks_started_at"])

            # Clock jumps past 5 minutes before next step -> must NOT overwrite with timeout!
            now_val[0] = 2000.0
            act_next, _, _, _ = lead.step()
            self.assertEqual(act_next, ChangeStage(next_stage="baton:review"))
            c1 = json.loads((lead.issue_dir / "checks.1.json").read_text(encoding="utf-8"))
            self.assertTrue(c1["passed"])
            self.assertFalse(c1["timed_out"])

    def test_verify6_m2_changed_files_no_quote_and_no_renames(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

            (repo / "backend").mkdir()
            (repo / "backend" / "a.py").write_text("x = 1\n" * 10, encoding="utf-8")
            (repo / "docs").mkdir()
            (repo / "docs" / "설명.md").write_text("초기\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)

            subprocess.run(["git", "checkout", "-b", "h/44"], cwd=repo, check=True, capture_output=True)
            (repo / "archive").mkdir()
            subprocess.run(["git", "mv", "backend/a.py", "archive/a.py"], cwd=repo, check=True)
            (repo / "docs" / "설명.md").write_text("수정\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "rename and korean"], cwd=repo, check=True, capture_output=True)

            files = GitClient().changed_files_against_base(repo, "main")
            self.assertIn("backend/a.py", files)
            self.assertIn("archive/a.py", files)
            self.assertIn("docs/설명.md", files)

    def test_verify6_m3_checks_latest_by_timestamp_and_collects_latest_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = []\n[checks]\nrequired = ["ci-ok"]\ntimeout_minutes = 30\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-45"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha1 = "4545000000000000000000000000000000000045"
            fetched_jobs: list[str] = []
            state: dict[str, object] = {"rollup": []}

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 45,
                                "title": "m3 test",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": "baton:verify"}],
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/45",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 45,
                                    "url": "https://github.com/vally/baton-sandbox/pull/45",
                                    "state": "OPEN",
                                    "headRefName": "h/45",
                                    "headRefOid": sha1,
                                    "baseRefName": "main",
                                    "title": "m3 test",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(0, json.dumps({"headRefOid": sha1, "statusCheckRollup": state["rollup"]}))
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 45,
                                "url": "https://github.com/vally/baton-sandbox/pull/45",
                                "state": "OPEN",
                                "headRefName": "h/45",
                                "headRefOid": sha1,
                                "baseRefName": "main",
                                "title": "m3 test",
                                "mergeable": "MERGEABLE",
                            }
                        ),
                    )
                if cmd[:4] == ["gh", "run", "view", "--job"]:
                    fetched_jobs.append(cmd[4])
                    return FakeResult(0, f"failed log for {cmd[4]}\n")
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    return FakeResult(0, json.dumps({"id": 100}))
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{sha1}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#45",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            lead.step()  # RunVerify (empty)

            # 1) Rerun IN_PROGRESS (newer startedAt, no completedAt) beats older COMPLETED SUCCESS
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "startedAt": "2026-12-13T10:00:00Z",
                    "completedAt": "2026-12-13T10:02:00Z",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/10",
                },
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "IN_PROGRESS",
                    "conclusion": "",
                    "startedAt": "2026-12-13T10:05:00Z",
                    "completedAt": "",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/2/job/20",
                },
            ]
            act_wait, _, _, _ = lead.step()
            self.assertEqual(act_wait, Wait(lead_status="working", reason="GitHub 검사 대기 중"))

            # 2) Failed rollup with duplicate names: only latest per name is used (lint rerun passed -> NOT failed; test latest only)
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "lint",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "startedAt": "2026-12-13T10:00:00Z",
                    "completedAt": "2026-12-13T10:01:00Z",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/101",
                },
                {
                    "__typename": "CheckRun",
                    "name": "lint",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "startedAt": "2026-12-13T10:03:00Z",
                    "completedAt": "2026-12-13T10:04:00Z",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/2/job/102",
                },
                {
                    "__typename": "CheckRun",
                    "name": "test",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "startedAt": "2026-12-13T10:03:00Z",
                    "completedAt": "2026-12-13T10:05:00Z",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/2/job/202",
                },
                {
                    "__typename": "CheckRun",
                    "name": "test",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "startedAt": "2026-12-13T10:00:00Z",
                    "completedAt": "2026-12-13T10:01:00Z",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/201",
                },
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "startedAt": "2026-12-13T10:05:00Z",
                    "completedAt": "2026-12-13T10:06:00Z",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/2/job/301",
                },
            ]
            act_fail, _, _, _ = lead.step()
            self.assertEqual(act_fail, CheckPRChecks(head=sha1))
            c1 = json.loads((lead.issue_dir / "checks.1.json").read_text(encoding="utf-8"))
            self.assertEqual(c1["failed"], ["test", "ci-ok"])
            # ci-ok is required while test is non-required -> only test's latest job (202) is fetched
            self.assertEqual(fetched_jobs, ["202"])

            # 3) Newer SUCCESS appears BEFORE older FAILURE in rollup array -> must pass!
            (lead.issue_dir / "checks.1.json").unlink()
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "startedAt": "2026-12-13T10:07:00Z",
                    "completedAt": "2026-12-13T10:08:00Z",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/3/job/401",
                },
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "startedAt": "2026-12-13T10:00:00Z",
                    "completedAt": "2026-12-13T10:02:00Z",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/10",
                },
                {
                    "__typename": "StatusContext",
                    "context": "status-ctx",
                    "state": "SUCCESS",
                    "targetUrl": "https://ci.example.com/status/1",
                    "createdAt": "2026-12-13T10:08:00Z",
                },
            ]
            lead.step()  # CheckPRChecks -> passes checks.2.json
            c2 = json.loads((lead.issue_dir / "checks.2.json").read_text(encoding="utf-8"))
            self.assertTrue(c2["passed"])
            pr_checks = GitHubClient(runner=runner).get_pr_checks("vally/baton-sandbox", 45)
            assert pr_checks is not None
            ctx_info = [c for c in pr_checks.checks if c.name == "status-ctx"][0]
            self.assertEqual(ctx_info.started_at, "2026-12-13T10:08:00Z")

    def test_verify6_m4_startup_failure_and_l2_job_url_and_json_error(self) -> None:
        # L2: extract_job_id only matches GitHub Actions run/job URLs
        self.assertEqual(
            extract_job_id("https://github.com/vally/baton-sandbox/actions/runs/49103984402/job/151048278940"),
            "151048278940",
        )
        self.assertIsNone(extract_job_id("https://ci.example.com/job/99999"))

        # L2: get_pr_checks tolerates corrupt JSON output
        bad_gh = GitHubClient(runner=lambda cmd, cwd=None: FakeResult(0, "{corrupt json"))
        self.assertIsNone(bad_gh.get_pr_checks("vally/baton-sandbox", 1))

        # M4: STARTUP_FAILURE immediately fails checks instead of timing out
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = []\n[checks]\nrequired = ["ci-ok"]\ntimeout_minutes = 30\n[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-46"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")
            sha1 = "4646000000000000000000000000000000000046"

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 46,
                                "title": "m4 test",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": "baton:verify"}],
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/46",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 46,
                                    "url": "https://github.com/vally/baton-sandbox/pull/46",
                                    "state": "OPEN",
                                    "headRefName": "h/46",
                                    "headRefOid": sha1,
                                    "baseRefName": "main",
                                    "title": "m4 test",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "headRefOid": sha1,
                                    "statusCheckRollup": [
                                        {
                                            "__typename": "CheckRun",
                                            "name": "ci-ok",
                                            "status": "COMPLETED",
                                            "conclusion": "STARTUP_FAILURE",
                                            "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/49103984402",
                                            "workflowName": "CI",
                                            "startedAt": "2026-12-13T10:00:00Z",
                                            "completedAt": "2026-12-13T10:00:01Z",
                                        }
                                    ],
                                }
                            ),
                        )
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 46,
                                "url": "https://github.com/vally/baton-sandbox/pull/46",
                                "state": "OPEN",
                                "headRefName": "h/46",
                                "headRefOid": sha1,
                                "baseRefName": "main",
                                "title": "m4 test",
                                "mergeable": "MERGEABLE",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    return FakeResult(0, json.dumps({"id": 100}))
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{sha1}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#46",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            lead.step()  # RunVerify
            act, _, _, _ = lead.step()
            self.assertEqual(act, CheckPRChecks(head=sha1))
            c1 = json.loads((lead.issue_dir / "checks.1.json").read_text(encoding="utf-8"))
            self.assertFalse(c1["passed"])
            self.assertEqual(c1["failed"], ["ci-ok"])

    def test_verify6_l1_status_hides_checks_for_human_or_dead_lead(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[verify]\nlocal = []\n[workspace]\nworktrees = "../wt"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"
            for num in (51, 52):
                hdir = state_root / "baton-sandbox" / str(num)
                hdir.mkdir(parents=True)
                (hdir / "runtime.json").write_text(
                    json.dumps({"stage": "baton:verify", "stage_started_at": 900.0, "waiting_checks": True}),
                    encoding="utf-8",
                )

            issues = [
                {
                    "number": 51,
                    "title": "manual human",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:verify"}, {"name": "baton:human"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/51",
                },
                {
                    "number": 52,
                    "title": "dead lead",
                    "body": VALID_FEATURE,
                    "author": {"login": "vally"},
                    "labels": [{"name": "baton:verify"}],
                    "state": "OPEN",
                    "url": "https://github.com/vally/baton-sandbox/issues/52",
                },
            ]
            t51 = {
                "address": "t51",
                "name": "baton-sandbox-51",
                "state": "live",
                "status": {"app": "baton", "state": "blocked"},
                "labels": {"harness.ticket": "vally/baton-sandbox#51", "harness.role": "lead"},
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [i for i in issues if any(x["name"] == lbl for x in i["labels"])]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(0, json.dumps(issues[0]))
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t51)]}))
                if cmd[:2] == ["hc", "get"]:
                    if cmd[3] == "t51":
                        return FakeResult(0, json.dumps(_hc_get_item(t51)))
                    return FakeResult(3, "", "not_found")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {repo}\n")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            rows = collect_status(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                now_ts=1000.0,
            )
            by_ticket = {r["ticket"]: r for r in rows}
            self.assertEqual(by_ticket["vally/baton-sandbox#51"]["lead"], "blocked")
            self.assertEqual(by_ticket["vally/baton-sandbox#52"]["lead"], "-")

            # lead.step() also clears waiting_checks in runtime.json when baton:human is present
            lead = TicketLead(
                "vally/baton-sandbox#51",
                repo_path=repo,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
            )
            lead.step()
            self.assertFalse(lead._load_runtime("baton:verify")["waiting_checks"])

    def test_fix6_checks_log_cleaning_filtering_limits_and_wording(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                """
[verify]
local = ["pytest -q"]

[checks]
required = ["ci-ok"]
timeout_minutes = 5

[workspace]
worktrees = "../wt"
""",
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-55"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha1 = "5555000000000000000000000000000000000001"
            now_val = [1000.0]
            fetched_jobs: list[str] = []
            posted_boards: list[str] = []

            real_test_log = "\n".join(
                [
                    "test\tCheckout\t\ufeff2026-12-13T11:50:50.0000000Z ##[group]Run actions/checkout@v4",
                    "test\tCheckout\t2026-12-13T11:50:50.1000000Z Syncing repository",
                    "test\tCheckout\t2026-12-13T11:50:50.2000000Z ##[endgroup]",
                    "test\tRun python3 tools/ci_gate.py\t\ufeff2026-12-13T11:50:59.3214648Z ##[group]Run python3 tools/ci_gate.py",
                    "test\tRun python3 tools/ci_gate.py\t2026-12-13T11:50:59.3215984Z \x1b[36;1mpython3 tools/ci_gate.py\x1b[0m",
                    "test\tRun python3 tools/ci_gate.py\t2026-12-13T11:50:59.3252900Z shell: /usr/bin/bash -e {0}",
                    "test\tRun python3 tools/ci_gate.py\t2026-12-13T11:50:59.3272987Z ##[endgroup]",
                    "test\tRun python3 tools/ci_gate.py\t2026-12-13T11:50:59.3683330Z \x1b[1m\x1b[91merror\x1b[0m: ci_gate failed",
                    "test\tRun python3 tools/ci_gate.py\t2026-12-13T11:50:59.3737354Z ##[error]Process completed with exit code 1.",
                ]
            )

            def make_long_job_log(job_tag: str, count: int) -> str:
                return "\n".join(
                    [f"{job_tag}\tBuild\t2026-12-13T11:51:00.{i:07d}Z {job_tag}-line-{i}" for i in range(1, count)]
                    + [f"{job_tag}\tBuild\t2026-12-13T11:52:00.0000000Z ##[error]{job_tag} failed"]
                )

            job_logs = {
                "1001": real_test_log,
                "1002": "ci-ok\tCheck\t2026-12-13T11:51:05.5085244Z ##[error]ci-ok failed\n",
                "2001": make_long_job_log("unit", 150),
                "2002": make_long_job_log("lint", 150),
                "2003": make_long_job_log("e2e", 150),
            }
            state: dict[str, object] = {
                "verify_exit": 1,
                "rollup": [],
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 55,
                                "title": "fix6 test",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": "baton:verify"}],
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/55",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "issue", "comment"]:
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 55,
                                    "url": "https://github.com/vally/baton-sandbox/pull/55",
                                    "state": "OPEN",
                                    "headRefName": "h/55",
                                    "headRefOid": sha1,
                                    "baseRefName": "main",
                                    "title": "fix6 test",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(0, json.dumps({"headRefOid": sha1, "statusCheckRollup": state["rollup"]}))
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 55,
                                "url": "https://github.com/vally/baton-sandbox/pull/55",
                                "state": "OPEN",
                                "headRefName": "h/55",
                                "headRefOid": sha1,
                                "baseRefName": "main",
                                "title": "fix6 test",
                                "mergeable": "MERGEABLE",
                            }
                        ),
                    )
                if cmd[:4] == ["gh", "run", "view", "--job"]:
                    job_id = cmd[4]
                    fetched_jobs.append(job_id)
                    return FakeResult(0, job_logs[job_id])
                if cmd[:3] == ["gh", "api", "--method"]:
                    if "GET" in cmd:
                        return FakeResult(0, "[]")
                    if "POST" in cmd:
                        body_arg = next((tok[len("body=") :] for tok in cmd if tok.startswith("body=")), "")
                        if STATUSBOARD_MARKER in body_arg:
                            posted_boards.append(body_arg)
                        return FakeResult(0, json.dumps({"id": 100}))
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return FakeResult(0, f"{sha1}\n")
                if cmd[:3] == ["git", "status", "--porcelain"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "get"]:
                    if cmd[3] == "tv-55":
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "tv-55",
                                    "name": "baton-sandbox-55-verify",
                                    "state": "stopped",
                                    "exit_code": state["verify_exit"],
                                    "labels": {},
                                }
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    return FakeResult(0, json.dumps({"address": "tv-55"}))
                if cmd[:2] == ["hc", "wait"]:
                    return FakeResult(0, json.dumps({"reason": "exited"}))
                if cmd[:2] == ["hc", "read"]:
                    return FakeResult(0, "failed\n" if state["verify_exit"] else "ok\n")
                if cmd[:2] == ["hc", "rm"]:
                    return FakeResult(0, "{}")
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#55",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                status_reporter=lambda s: True,
                now_fn=lambda: now_val[0],
            )

            # 1) Local verify fail -> "검증 #1 실패 (pytest -q)"
            lead.step()
            rt = lead._load_runtime("baton:verify")
            self.assertEqual(rt["history"][-1]["result"], "검증 #1 실패 (pytest -q)")

            # 2) Local verify pass -> "검증 #2 통과 (1개 실행, 0개 건너뜀)"
            (lead.issue_dir / "verify.1.json").unlink()
            rt["min_verify_index"] = 2
            lead._save_runtime(rt)
            state["verify_exit"] = 0
            lead.step()
            rt = lead._load_runtime("baton:verify")
            self.assertEqual(rt["history"][-1]["result"], "검증 #2 통과 (1개 실행, 0개 건너뜀)")

            # 3) Non-required job `test` + required `ci-ok` both fail -> only `test` log fetched & cleaned
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "test",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/1001",
                },
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/1002",
                },
            ]
            lead.step()
            self.assertEqual(fetched_jobs, ["1001"])
            log1 = (lead.issue_dir / "checks.1.log").read_text(encoding="utf-8")
            self.assertIn("실패한 검사:\n- test (FAILURE):", log1)
            self.assertIn("- ci-ok (FAILURE):", log1)
            self.assertIn("# test\n## Checkout\nSyncing repository\n## Run python3 tools/ci_gate.py\n", log1)
            self.assertIn("python3 tools/ci_gate.py\n", log1)
            self.assertIn("error: ci_gate failed\n", log1)
            self.assertIn("오류: Process completed with exit code 1.\n", log1)
            self.assertNotIn("\x1b", log1)
            self.assertNotIn("\ufeff", log1)
            self.assertNotIn("##[group]", log1)
            self.assertNotIn("##[endgroup]", log1)
            self.assertNotIn("##[error]", log1)
            self.assertNotIn("2026-12-13T11:50:", log1)
            self.assertNotIn("# ci-ok", log1)
            self.assertEqual(
                lead._load_runtime("baton:verify")["history"][-1]["result"],
                "GitHub 검사 #1 실패 (test, ci-ok)",
            )

            # 4) Only required `ci-ok` fails -> fetches `ci-ok` log
            fetched_jobs.clear()
            (lead.issue_dir / "checks.1.json").unlink()
            rt = lead._load_runtime("baton:verify")
            rt["min_checks_index"] = 2
            lead._save_runtime(rt)
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/1002",
                }
            ]
            lead.step()
            self.assertEqual(fetched_jobs, ["1002"])
            log2 = (lead.issue_dir / "checks.2.log").read_text(encoding="utf-8")
            self.assertIn("# ci-ok\n## Check\n오류: ci-ok failed\n", log2)

            # 5) 3 long non-required jobs -> each <=120 lines, total <=300 lines, header & tails kept
            fetched_jobs.clear()
            (lead.issue_dir / "checks.2.json").unlink()
            rt = lead._load_runtime("baton:verify")
            rt["min_checks_index"] = 3
            lead._save_runtime(rt)
            state["rollup"] = [
                {
                    "__typename": "CheckRun",
                    "name": "unit",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/2001",
                },
                {
                    "__typename": "CheckRun",
                    "name": "lint",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/2002",
                },
                {
                    "__typename": "CheckRun",
                    "name": "e2e",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/2003",
                },
                {
                    "__typename": "CheckRun",
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/1/job/1002",
                },
            ]
            lead.step()
            self.assertEqual(fetched_jobs, ["2001", "2002", "2003"])
            log3 = (lead.issue_dir / "checks.3.log").read_text(encoding="utf-8")
            log3_lines = log3.splitlines()
            self.assertLessEqual(len(log3_lines), 300)
            self.assertIn("실패한 검사:", log3)
            self.assertIn("# unit", log3)
            self.assertIn("# lint", log3)
            self.assertIn("# e2e", log3)
            self.assertIn("오류: unit failed", log3)
            self.assertIn("오류: lint failed", log3)
            self.assertIn("오류: e2e failed", log3)
            self.assertNotIn("unit-line-1\n", log3)

            # 6) Timeout -> "GitHub 검사 #4 시간 초과"
            (lead.issue_dir / "checks.3.json").unlink()
            rt = lead._load_runtime("baton:verify")
            rt["min_checks_index"] = 4
            lead._save_runtime(rt)
            state["rollup"] = []
            lead.step()  # starts checks_started_at
            now_val[0] = 1000.0 + 5 * 60 + 1
            lead.step()  # timeout

            lead_log_text = lead.log_path.read_text(encoding="utf-8")
            self.assertIn("검증 #1 실패 (pytest -q)", lead_log_text)
            self.assertIn("검증 #2 통과 (1개 실행, 0개 건너뜀)", lead_log_text)
            self.assertIn("GitHub 검사 #1 실패 (test, ci-ok)", lead_log_text)
            self.assertIn("GitHub 검사 #2 실패 (ci-ok)", lead_log_text)
            self.assertIn("GitHub 검사 #4 시간 초과", lead_log_text)
            for line in lead_log_text.splitlines():
                after_ts = line.split("] ", 1)[1] if "] " in line else line
                if after_ts.startswith(("검증 #", "GitHub 검사 #")):
                    self.assertNotIn("[", after_ts)
                    self.assertNotIn("]", after_ts)
            self.assertIn("GitHub 검사 #4 시간 초과", lead._load_runtime("baton:human")["history"][-2]["result"])
            self.assertTrue(posted_boards)

    def test_verify7_medium1_step_header_restored_after_tail_slice(self) -> None:
        # Real Soochol/vallythevally clippy (598 lines) + ci-ok (11 lines) log shape from verify-7.md
        clippy_lines = [
            "clippy\tClippy with prebuilt DuckDB\t\ufeff2026-12-13T10:00:00.0000000Z ##[group]Run dev-build",
            "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:00:00.1000000Z ##[endgroup]",
        ]
        for i in range(1, 585):
            clippy_lines.append(
                f"clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:00:{i % 60:02d}.0000000Z   | note line {i}"
            )
        clippy_lines.extend(
            [
                "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:05:00.0000000Z     Checking api v0.1.0 (/home/runner/work/vallythevally/vallythevally/crates/api)",
                "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:05:00.1000000Z \x1b[1m\x1b[91merror[E0432]\x1b[0m: unresolved import `server::accumulate`",
                "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:05:00.2000000Z   --> crates/api/src/accumulate.rs:23:13",
                "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:05:00.3000000Z    |",
                "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:05:00.4000000Z 23 | use server::accumulate::{Cycle, DayOfMonth, MonthDay, Weekdays, due_on};",
                "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:05:00.5000000Z    |             ^^^^^^^^^^ could not find `accumulate` in `server`",
                "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:05:00.6000000Z dev-build: 실패: cargo clippy returned non-zero exit status 101.",
                "clippy\tClippy with prebuilt DuckDB\t2026-12-13T10:05:00.7000000Z ##[error]Process completed with exit code 1.",
            ]
        )
        ci_ok_log = "\n".join(
            [
                "ci-ok\tRequire every job to pass\t\ufeff2026-12-13T10:06:00.0000000Z ##[group]Run check",
                "ci-ok\tRequire every job to pass\t2026-12-13T10:06:00.1000000Z ##[endgroup]",
                "ci-ok\tRequire every job to pass\t2026-12-13T10:06:00.2000000Z failed: success failure failure failure success",
                "ci-ok\tRequire every job to pass\t2026-12-13T10:06:00.3000000Z ##[error]Process completed with exit code 1.",
            ]
        )
        failed = [
            CheckRunInfo(
                name="clippy",
                status="COMPLETED",
                conclusion="FAILURE",
                details_url="https://github.com/Soochol/vallythevally/actions/runs/1/job/151039886833",
            ),
            CheckRunInfo(
                name="ci-ok",
                status="COMPLETED",
                conclusion="FAILURE",
                details_url="https://github.com/Soochol/vallythevally/actions/runs/1/job/151041723934",
            ),
        ]
        logs = {"151039886833": "\n".join(clippy_lines), "151041723934": ci_ok_log}
        out = _format_checks_failure_log(failed, ["ci-ok"], lambda jid: logs.get(jid))
        self.assertIn("# clippy\n## Clippy with prebuilt DuckDB\n  | note line", out)
        self.assertEqual(out.count("## Clippy with prebuilt DuckDB"), 1)
        self.assertIn("error[E0432]: unresolved import `server::accumulate`", out)
        self.assertIn("오류: Process completed with exit code 1.", out)
        clippy_body = out.split("# clippy\n", 1)[1].splitlines()
        self.assertEqual(len(clippy_body), 120)

        # Multi-job trimming to 300 lines also keeps `## <step>` at the top of each trimmed job
        long_unit = "\n".join(
            [f"unit\tRun unit tests\t2026-12-13T10:00:00.{i:07d}Z unit-{i}" for i in range(150)]
            + ["unit\tRun unit tests\t2026-12-13T10:01:00.0000000Z ##[error]unit failed"]
        )
        long_lint = "\n".join(
            [f"lint\tRun clippy\t2026-12-13T10:00:00.{i:07d}Z lint-{i}" for i in range(150)]
            + ["lint\tRun clippy\t2026-12-13T10:01:00.0000000Z ##[error]lint failed"]
        )
        long_e2e = "\n".join(
            [f"e2e\tRun e2e\t2026-12-13T10:00:00.{i:07d}Z e2e-{i}" for i in range(150)]
            + ["e2e\tRun e2e\t2026-12-13T10:01:00.0000000Z ##[error]e2e failed"]
        )
        multi_failed = [
            CheckRunInfo("unit", "COMPLETED", "FAILURE", "https://github.com/o/r/actions/runs/1/job/1"),
            CheckRunInfo("lint", "COMPLETED", "FAILURE", "https://github.com/o/r/actions/runs/1/job/2"),
            CheckRunInfo("e2e", "COMPLETED", "FAILURE", "https://github.com/o/r/actions/runs/1/job/3"),
        ]
        multi_out = _format_checks_failure_log(
            multi_failed, [], lambda jid: {"1": long_unit, "2": long_lint, "3": long_e2e}.get(jid)
        )
        self.assertLessEqual(len(multi_out.splitlines()), 300)
        self.assertIn("# unit\n## Run unit tests\n", multi_out)
        self.assertIn("# lint\n## Run clippy\n", multi_out)
        self.assertIn("# e2e\n## Run e2e\n", multi_out)
        self.assertIn("오류: unit failed", multi_out)
        self.assertIn("오류: lint failed", multi_out)
        self.assertIn("오류: e2e failed", multi_out)

        # Slice landing 1 line before step B drops orphan step A line and does not duplicate ## Step B
        boundary_lines = (
            [f"j\tCheckout\t2026-12-13T10:00:00.{i:07d}Z checkout-{i}" for i in range(10)]
            + [f"j\tRun tests\t2026-12-13T10:01:00.{i:07d}Z test-{i}" for i in range(118)]
        )
        boundary_out = _format_checks_failure_log(
            [CheckRunInfo("j", "COMPLETED", "FAILURE", "https://github.com/o/r/actions/runs/1/job/9")],
            [],
            lambda _: "\n".join(boundary_lines),
        )
        self.assertIn("# j\n## Run tests\ntest-0\n", boundary_out)
        self.assertEqual(boundary_out.count("## Run tests"), 1)
        self.assertNotIn("checkout-", boundary_out)

    def test_verify7_medium2_statusboard_sanitizes_all_history_cells(self) -> None:
        body = render_statusboard(
            "baton:verify",
            history=[
                {
                    "at": "2026-12-13\n21:00 | KST",
                    "stage": "baton:verify|check",
                    "result": "검증 #1 실패 (pytest -q || true\nand more)",
                    "note": "verify.1.log | line2\ngh_secret=ghp_1234567890abcdef",
                },
                {
                    "at": "2026-12-13 21:05",
                    "stage": "baton:verify",
                    "result": "GitHub 검사 #1 실패 (lint | test, ci-ok)",
                    "note": "checks.1.log",
                },
            ],
        )
        table_rows = [
            line
            for line in body.splitlines()
            if line.startswith("| 2026-")
        ]
        self.assertEqual(len(table_rows), 2)
        for row in table_rows:
            self.assertEqual(row.count("|"), 5, f"broken table row: {row}")
        self.assertIn("| 2026-12-13 21:00 / KST | `baton:verify/check` | 검증 #1 실패 (pytest -q // true and more) | verify.1.log / line2 gh_secret=[REDACTED] |", table_rows[0])
        self.assertIn("| 2026-12-13 21:05 | `baton:verify` | GitHub 검사 #1 실패 (lint / test, ci-ok) | checks.1.log |", table_rows[1])

    def test_verify7_low1_many_jobs_preserve_error_lines_and_name_only_prefix(self) -> None:
        # 80 failed jobs: header (81) + 21 name-only (42) + 59 with error line (177) = 300 lines
        items_80 = [
            CheckRunInfo(
                name=f"matrix-{i}",
                status="COMPLETED",
                conclusion="FAILURE",
                details_url=f"https://github.com/o/r/actions/runs/1/job/{1000 + i}",
            )
            for i in range(1, 81)
        ]

        def fetch_matrix(job_id: str) -> str:
            idx = int(job_id) - 1000
            lines = [f"matrix-{idx}\tTest\t2026-12-13T10:00:00.{j:07d}Z line-{j}" for j in range(1, 96)]
            lines.append(f"matrix-{idx}\tTest\t2026-12-13T10:01:00.0000000Z ##[error]ROOT_CAUSE_{1000 + idx}")
            return "\n".join(lines)

        out_80 = _format_checks_failure_log(items_80, [], fetch_matrix)
        out_80_lines = out_80.splitlines()
        self.assertLessEqual(len(out_80_lines), 300)
        for i in range(1, 22):
            self.assertIn(f"\n# matrix-{i}\n", out_80)
            self.assertNotIn(f"ROOT_CAUSE_{1000 + i}", out_80)
        for i in range(22, 81):
            self.assertIn(f"# matrix-{i}\n오류: ROOT_CAUSE_{1000 + i}", out_80)
        self.assertNotIn("line-90", out_80)

        # >100 failed jobs (budget < 0): all listed in header, trailing jobs still keep `# <name>` + error line
        items_120 = [
            CheckRunInfo(
                name=f"matrix-{i}",
                status="COMPLETED",
                conclusion="FAILURE",
                details_url=f"https://github.com/o/r/actions/runs/1/job/{1000 + i}",
            )
            for i in range(1, 121)
        ]
        out_120 = _format_checks_failure_log(items_120, [], fetch_matrix)
        self.assertLessEqual(len(out_120.splitlines()), 300)
        self.assertIn("- matrix-1 (FAILURE):", out_120)
        self.assertIn("- matrix-120 (FAILURE):", out_120)
        self.assertIn("# matrix-120\n오류: ROOT_CAUSE_1120", out_120)

    def test_verify7_low2_cr_progress_collapse_and_colon_ansi_sgr(self) -> None:
        raw_log = (
            "test\tBuild\t\ufeff2026-12-13T10:00:00.0000000Z \x1b[36;1mCompiling\x1b[0m\r\n"
            "test\tBuild\t2026-12-13T10:00:01.0000000Z Progress 10%\rProgress 50%\r\x1b[KProgress 100%\r\x1b[0m\n"
            + "".join(
                f"test\tBuild\t2026-12-13T10:00:02.{i:07d}Z step {i}\rstep {i} done\n"
                for i in range(1, 10)
            )
            + "test\tBuild\t2026-12-13T10:00:10.0000000Z \x1b[38:2::255:0:0m##[error]colon sgr failed\x1b[0m\n"
        )
        cleaned = _clean_gh_job_log(raw_log)
        self.assertEqual(cleaned[0], "## Build")
        self.assertEqual(cleaned[1], "Compiling")
        self.assertEqual(cleaned[2], "Progress 100%")
        self.assertNotIn("Progress 10%", "\n".join(cleaned))
        self.assertNotIn("Progress 50%", "\n".join(cleaned))
        self.assertNotIn("step 1\n", "\n".join(cleaned))
        self.assertIn("step 9 done", cleaned)
        self.assertEqual(cleaned[-1], "오류: colon sgr failed")
        self.assertEqual(len(cleaned), 13)

    def test_verify_and_checks_timeouts_are_independent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[verify]\nlocal = ["cargo test --workspace"]\ntimeout_minutes = 60\n'
                '[checks]\nrequired = ["ci-ok"]\ntimeout_minutes = 45\n'
                '[workspace]\nworktrees = "../wt"\n',
                encoding="utf-8",
            )
            wt = root / "wt" / "issue-60"
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ...", encoding="utf-8")

            sha = "6060000000000000000000000000000000000060"
            clock = [1000.0]
            wait_timeouts: list[int] = []
            state: dict[str, object] = {
                "labels": ["baton:verify"],
                "check_status": "IN_PROGRESS",
                "check_conclusion": "",
                "comments": [],
            }

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))
                if cmd[:3] == ["gh", "issue", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 60,
                                "title": "independent timeouts",
                                "body": VALID_FEATURE,
                                "author": {"login": "vally"},
                                "labels": [{"name": n} for n in state["labels"]],  # type: ignore[attr-defined]
                                "state": "OPEN",
                                "url": "https://github.com/vally/baton-sandbox/issues/60",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "issue", "edit"]:
                    cur = list(state["labels"])  # type: ignore[arg-type]
                    for i, tok in enumerate(cmd):
                        if tok == "--add-label" and cmd[i + 1] not in cur:
                            cur.append(cmd[i + 1])
                        if tok == "--remove-label" and cmd[i + 1] in cur:
                            cur.remove(cmd[i + 1])
                    state["labels"] = cur
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "number": 60,
                                    "url": "https://github.com/vally/baton-sandbox/pull/60",
                                    "state": "OPEN",
                                    "headRefName": "h/60",
                                    "headRefOid": sha,
                                    "baseRefName": "main",
                                    "title": "independent timeouts",
                                    "mergeable": "MERGEABLE",
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "pr", "view"]:
                    fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
                    if "statusCheckRollup" in fields:
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "headRefOid": sha,
                                    "statusCheckRollup": [
                                        {
                                            "__typename": "CheckRun",
                                            "name": "ci-ok",
                                            "status": state["check_status"],
                                            "conclusion": state["check_conclusion"],
                                        }
                                    ],
                                }
                            ),
                        )
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 60,
                                "url": "https://github.com/vally/baton-sandbox/pull/60",
                                "state": "OPEN",
                                "headRefName": "h/60",
                                "headRefOid": sha,
                                "baseRefName": "main",
                                "title": "independent timeouts",
                                "mergeable": "MERGEABLE",
                            }
                        ),
                    )
                if cmd[:4] == ["gh", "api", "--method", "GET"]:
                    return FakeResult(0, json.dumps(state["comments"]))
                if cmd[:4] == ["gh", "api", "--method", "POST"]:
                    body = cmd[6].removeprefix("body=")
                    cid = len(state["comments"]) + 1  # type: ignore[arg-type]
                    state["comments"].append({"id": cid, "body": body})  # type: ignore[attr-defined]
                    return FakeResult(0, json.dumps({"id": cid}))
                if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
                    return FakeResult(0, "{}")
                if cmd[:3] == ["git", "worktree", "list"]:
                    return FakeResult(0, f"worktree {wt}\n")
                if cmd[:2] == ["git", "status"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return FakeResult(0, f"{sha}\n")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    if target in ("baton-sandbox-60-verify", "t-ver"):
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "address": "t-ver",
                                    "name": target,
                                    "state": "finished",
                                    "exit_code": 0,
                                    "labels": {"harness.ticket": "vally/baton-sandbox#60", "harness.role": "verify"},
                                }
                            ),
                        )
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    return FakeResult(0, json.dumps({"address": "t-ver"}))
                if cmd[:2] == ["hc", "wait"]:
                    wait_timeouts.append(int(cmd[cmd.index("--timeout") + 1]))
                    clock[0] += 45 * 60  # 45 minutes compile (> default 30m, < configured 60m)
                    return FakeResult(0, json.dumps({"ended": True, "reason": "exited"}))
                if cmd[:2] == ["hc", "read"]:
                    return FakeResult(0, "test result: ok\n")
                if cmd[:2] in (["hc", "kill"], ["hc", "rm"]):
                    return FakeResult(0, "")
                return FakeResult(1, "", f"unexpected: {cmd}")

            lead = TicketLead(
                "vally/baton-sandbox#60",
                repo_path=repo,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                now_fn=lambda: clock[0],
                sleep_fn=lambda _: None,
                status_reporter=lambda _: True,
            )
            rt_dir = lead.issue_dir
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:verify", "stage_started_at": 1000.0}),
                encoding="utf-8",
            )

            # 1) Local verify gets full 60m (3600s) budget and passes after 45m
            act1, _, _, _ = lead.step()
            self.assertIsInstance(act1, RunVerify)
            self.assertEqual(wait_timeouts, [3600])
            verify_art = json.loads((rt_dir / "verify.1.json").read_text(encoding="utf-8"))
            self.assertTrue(verify_art["passed"])
            self.assertFalse(verify_art["timed_out"])

            # 2) GitHub checks start at 45m into stage; waiting 40m (total 85m > 60m) stays waiting
            act2, _, _, _ = lead.step()
            self.assertEqual(act2, Wait(lead_status="working", reason="GitHub 검사 대기 중"))
            clock[0] += 40 * 60
            act3, _, _, _ = lead.step()
            self.assertEqual(act3, Wait(lead_status="working", reason="GitHub 검사 대기 중"))
            self.assertNotIn("baton:human", state["labels"])  # type: ignore[operator]

            # 3) Checks pass at 41m (< 45m checks timeout) -> transitions to baton:review
            clock[0] += 60
            state["check_status"] = "COMPLETED"
            state["check_conclusion"] = "SUCCESS"
            act4, _, _, _ = lead.step()
            self.assertIsInstance(act4, CheckPRChecks)
            act5, _, _, _ = lead.step()
            self.assertEqual(act5, ChangeStage(next_stage="baton:review"))


if __name__ == "__main__":
    unittest.main()

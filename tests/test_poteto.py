from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import baton.config as baton_config
import baton.issue as baton_issue_mod
import baton.lead as baton_lead
import baton.tick as baton_tick
from baton.cli import main as cli_main
from baton.config import ChecksConfig, ConfigError, MergeConfig, RepoConfig
from baton.github import ExternalCommandError, GitHubClient, Issue
from baton.hc import HcClient
from baton.issue import create_issue_from_file
from baton.tick import (
    POTETO_HUMAN_ANSWERED_MESSAGE,
    POTETO_RESUME_NOTE,
    build_poteto_command,
    build_poteto_prompt,
    collect_status,
    default_tick_lock_path,
    run_tick,
)
from tests.base import IsolatedTickTestCase
from tests.test_harness import FakeResult, _hc_get_item, _hc_ls_item
from tests.test_issue import VALID_FEATURE

VALID_CHORE = VALID_FEATURE.replace("## 종류\nfeature", "## 종류\nchore")


def _make_issue(
    number: int,
    *,
    title: str = "테스트 이슈",
    body: str = VALID_FEATURE,
    labels: list[str] | None = None,
    author: str = "vally",
    state: str = "OPEN",
) -> dict[str, object]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "author": {"login": author},
        "labels": [{"name": lbl} for lbl in (labels or ["baton:ready"])],
        "state": state,
        "url": f"https://github.com/vally/baton-sandbox/issues/{number}",
        "createdAt": "2026-12-14T01:00:00Z",
        "updatedAt": "2026-12-14T01:00:00Z",
    }


def _extract_flag_values(cmd: list[str], flag: str) -> list[str]:
    vals: list[str] = []
    for i, token in enumerate(cmd):
        if token == flag and i + 1 < len(cmd):
            vals.append(cmd[i + 1])
    return vals


class PotetoModeTest(IsolatedTickTestCase):
    def test_prompt_includes_rules_no_secrets_and_fake_claude_wrapper_execution(self) -> None:
        issue = Issue(
            number=17,
            title='버그 "따옴표" 수정 ghp_1234567890abcdef',
            body=(
                "## 종류\nfeature\n\n"
                "## 목표\n`echo $HOME` 과 $(whoami) 및 API_KEY=supersecretvalue99 처리\n"
                "리터럴 {issue} {repo} {merge_rule} 유지\n"
                "sk-abcdefghijklmnopqrstuvwxyz1234\n"
            ),
            author="vally",
            labels=["baton:ready"],
            state="OPEN",
            url="https://github.com/vally/baton-sandbox/issues/17",
        )
        prompt = build_poteto_prompt(repo_slug="vally/baton-sandbox", issue=issue)
        lines = prompt.splitlines()
        self.assertEqual(lines[0], "/pstack:poteto-mode")
        self.assertIn("vally/baton-sandbox", prompt)
        self.assertIn("#17", prompt)

        # Rules from roles/poteto-rules.md are rendered and appended
        for expected in (
            '작업은 `git fetch origin` 뒤 `origin/main`에서 만든 새 브랜치에서 하고 main에 직접 push하지 않는다. PR 본문에 "Closes #17".',
            "진행 내용과 결과를 이슈(vally/baton-sandbox#17)에 gh issue comment로 단계마다 짧게 남긴다.",
            "gh pr edit <PR> --add-label queue로 머지 큐에 올린다.",
            "gh pr merge는 쓰지 않는다.",
            "배포하지 않는다.",
            "이 이슈의 PR이 머지된 뒤에야 할 수 있으면 --after 17 옵션을 붙이고, 이 변경과 상관없이 따로 할 수 있으면 붙이지 않는다.",
            "--file <파일> --from 17로 올리면 바로 실행된다.",
            baton_tick.HUMAN_NOTES_MARKER,
            "## 사람이 알 것",
            "notes post vally/baton-sandbox#17 --file <파일>로 이 이슈의 마지막 댓글로 남긴다.",
            "구현 방법의 선택은 PR 본문에 적는다.",
            "bug면 ## 재현 첫 줄을 재현함:, 재현 전:, 재현 불필요: 중 하나로 시작해",
            "혼자 풀 수 없으면 이슈에 구체적인 질문을 댓글로 남기고 baton:human, baton:needs-you 라벨을 붙이고 멈춘다.",
            "비밀값은 이슈·PR·댓글에 쓰지 않는다.",
            "리터럴 {issue} {repo} {merge_rule} 유지",
        ):
            self.assertIn(expected, prompt)

        # No secrets leaked into prompt
        self.assertNotIn("ghp_1234567890abcdef", prompt)
        self.assertNotIn("supersecretvalue99", prompt)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz1234", prompt)
        self.assertIn("[REDACTED]", prompt)

        # Run wrapper commands with fake `claude` and `agy` executables in PATH
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            captured = tmp_path / "captured.json"
            for tool_name in ("claude", "agy"):
                fake_bin = bin_dir / tool_name
                fake_bin.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys\n"
                    f"with open({str(captured)!r}, 'w', encoding='utf-8') as f:\n"
                    "    json.dump({'bin': sys.argv[0], 'argv': sys.argv[1:], 'cwd': os.getcwd()}, f, ensure_ascii=False)\n",
                    encoding="utf-8",
                )
                fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)

            prompt_file = tmp_path / "prompt with spaces.md"
            prompt_file.write_text(prompt, encoding="utf-8")
            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

            claude_cmd = build_poteto_command("claude", "claude-opus-5-5", prompt_file)
            subprocess.run(claude_cmd, cwd=str(tmp_path), env=env, capture_output=True, text=True, check=True)
            payload = json.loads(captured.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["argv"],
                [
                    "--model",
                    "claude-opus-5-5",
                    "--dangerously-skip-permissions",
                    prompt.rstrip("\n"),
                ],
            )

            agy_cmd = build_poteto_command("agy", "gemini-4-neon-high", prompt_file)
            subprocess.run(agy_cmd, cwd=str(tmp_path), env=env, capture_output=True, text=True, check=True)
            payload_agy = json.loads(captured.read_text(encoding="utf-8"))
            self.assertEqual(
                payload_agy["argv"],
                [
                    "--model",
                    "gemini-4-neon-high",
                    "--mode",
                    "auto",
                    "--dangerously-skip-permissions",
                    "-i",
                    prompt.rstrip("\n"),
                ],
            )

            with self.assertRaises(ConfigError):
                build_poteto_command("unknown", "m", prompt_file)

    @mock.patch("baton.tick.MAX_CONCURRENT_LEADS", 2)
    def test_tick_poteto_launches_in_repo_cwd_and_cap_counts_only_live_impl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[lead]\nmode = "poteto"\nmodel = "claude-opus-5-5"\n'
                '[workspace]\nworktrees = "../wt"\nherdr_space = "sandbox"\n',
                encoding="utf-8",
            )
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"
            state_root = root / "state_root"

            issues: list[dict[str, object]] = [
                _make_issue(1, title="ready one", labels=["baton:ready"]),
                _make_issue(2, title="ready two (capped)", labels=["baton:ready"]),
                _make_issue(3, title="active poteto", labels=["baton:impl"]),
                # Dead/exited session with baton:impl still on: must NOT count toward cap and must NOT escalate/relaunch
                _make_issue(4, title="exited poteto", labels=["baton:impl"]),
            ]
            terminals = [
                {
                    "address": "t-live-3",
                    "name": "baton-sandbox-3",
                    "state": "live",
                    "status": {"state": "working"},
                    "labels": {
                        "harness.ticket": "vally/baton-sandbox#3",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                }
            ]
            hc_runs: list[list[str]] = []
            label_edits: list[list[str]] = []
            tab_renames: list[dict[str, object]] = []
            git_calls: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd and cmd[0] == "git":
                    git_calls.append(cmd)
                    return FakeResult(1, "", f"unexpected git call: {cmd}")
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": "t-poteto-1"}))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "spaces": [
                                    {
                                        "id": "sp1",
                                        "name": "sandbox",
                                        "tabs": [{"id": "tb-1", "terminals": [{"terminal": "t-poteto-1"}]}],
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
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [
                        i
                        for i in issues
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    label_edits.append(cmd)
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            # Dry-run makes no side effects
            dry_decisions = run_tick(
                dry_run=True,
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
                tab_rename_sleep_fn=lambda _: None,
            )
            dry_by_num = {d.issue_number: d for d in dry_decisions}
            self.assertEqual(dry_by_num[1].action, "would_launch")
            self.assertEqual(dry_by_num[2].action, "skip")
            self.assertIn("상한", dry_by_num[2].reason)
            self.assertEqual(dry_by_num[3].action, "skip")
            self.assertEqual(dry_by_num[4].action, "skip")
            self.assertEqual(hc_runs, [])
            self.assertEqual(label_edits, [])
            self.assertEqual(git_calls, [])
            self.assertFalse(state_root.exists())

            # Real run launches #1 in repo cwd, skips #2 (cap=2), skips #3 & #4 without intervention
            decisions = run_tick(
                dry_run=False,
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
                tab_rename_sleep_fn=lambda _: None,
            )
            by_num = {d.issue_number: d for d in decisions}
            self.assertEqual(by_num[1].action, "launch")
            self.assertEqual(by_num[2].action, "skip")
            self.assertEqual(by_num[3].action, "skip")
            self.assertEqual(by_num[4].action, "skip")
            self.assertEqual(git_calls, [])

            # Labels: -baton:ready +baton:impl on #1 only (no escalation on #4)
            self.assertEqual(len(label_edits), 1)
            self.assertEqual(label_edits[0][3], "1")
            self.assertEqual(_extract_flag_values(label_edits[0], "--remove-label"), ["baton:ready"])
            self.assertEqual(_extract_flag_values(label_edits[0], "--add-label"), ["baton:impl"])

            # Verify hc.run uses repo checkout as cwd (not worktree), labels, command, tab rename
            self.assertEqual(len(hc_runs), 1)
            hc_cmd = hc_runs[0]
            self.assertEqual(Path(hc_cmd[hc_cmd.index("--cwd") + 1]), repo)
            self.assertEqual(
                set(_extract_flag_values(hc_cmd, "--label")),
                {
                    "harness.ticket=vally/baton-sandbox#1",
                    "harness.role=lead",
                    "harness.mode=poteto",
                    "harness.flow=poteto",
                    "herdr.space=sp1",
                },
            )
            wrapped = hc_cmd[hc_cmd.index("--") + 1 :]
            self.assertEqual(wrapped[0:2], ["sh", "-c"])
            self.assertEqual(wrapped[4], "claude-opus-5-5")
            prompt_file = Path(wrapped[5])
            self.assertTrue(prompt_file.is_file())
            self.assertTrue(prompt_file.read_text(encoding="utf-8").startswith("/pstack:poteto-mode\n"))
            self.assertEqual(tab_renames, [{"id": "tb-1", "name": "#1 ready one"}])

    def test_tick_poteto_waits_for_predecessors_until_they_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\nmodel = "claude-opus-5-5"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")

            def after(*numbers: int) -> str:
                return VALID_FEATURE + "\n## 선행\n" + "".join(f"- #{n}\n" for n in numbers)

            issues = [
                _make_issue(20, body=after(5)),
                _make_issue(21, body=after(6, 7)),
                _make_issue(22, body=after(8)),
                _make_issue(23, body=after(9)),
                _make_issue(24, body=after(24)),
            ]
            predecessors = {
                5: {"state": "OPEN", "stateReason": "", "labels": [{"name": "baton:impl"}]},
                6: {"state": "CLOSED", "stateReason": "COMPLETED", "labels": []},
                7: {"state": "OPEN", "stateReason": "", "labels": [{"name": "baton:merged"}]},
                8: {"state": "CLOSED", "stateReason": "NOT_PLANNED", "labels": []},
            }
            issue_views: list[int] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    return FakeResult(0, json.dumps([i for i in issues if any(x["name"] == lbl for x in i["labels"])]))  # type: ignore[attr-defined]
                if cmd[:3] == ["gh", "issue", "view"]:
                    number = int(cmd[3])
                    issue_views.append(number)
                    if number in predecessors:
                        return FakeResult(0, json.dumps(predecessors[number]))
                    return FakeResult(1, "", "Could not resolve to an issue")
                return FakeResult(1, "", f"unexpected: {cmd}")

            decisions = run_tick(
                dry_run=True,
                projects_path=projects,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
                tab_rename_sleep_fn=lambda _: None,
            )
            by_num = {d.issue_number: d for d in decisions}
            self.assertEqual((by_num[20].action, by_num[20].reason), ("skip", "선행 #5 머지 대기"))
            self.assertEqual(by_num[21].action, "would_launch", "완료로 닫혔거나 baton:merged인 선행만 있으면 받는다")
            self.assertEqual(by_num[22].action, "skip")
            self.assertIn("완료 없이 닫힘", by_num[22].reason)
            self.assertEqual(by_num[23].action, "skip")
            self.assertIn("읽지 못함", by_num[23].reason)
            self.assertEqual(by_num[24].action, "skip")
            self.assertIn("자기 자신", by_num[24].reason)

            status_out = io.StringIO()
            collect_status(projects_path=projects, issues_root=root / "state_root", gh=GitHubClient(runner=runner), hc=HcClient(runner=runner), out=status_out)
            self.assertIn("선행 #5 머지 대기", status_out.getvalue())

    def test_closed_ticket_without_human_notes_is_flagged_once_and_listed_in_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            issues = {
                30: _make_issue(30, title="left notes", labels=["baton:impl"], state="CLOSED"),
                31: _make_issue(31, title="left nothing", labels=["baton:impl"], state="CLOSED"),
            }
            comments = {30: [f"{baton_tick.HUMAN_NOTES_MARKER}\n## 사람이 알 것\n- 배포 때 할 일: 없음"], 31: ["진행 기록"]}

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    return FakeResult(0, json.dumps([
                        i for i in issues.values()
                        if state in ("all", str(i["state"]).lower()) and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    number = int(cmd[3])
                    names = [x["name"] for x in issues[number]["labels"]]  # type: ignore[attr-defined]
                    names = [n for n in names if n not in _extract_flag_values(cmd, "--remove-label")] + _extract_flag_values(cmd, "--add-label")
                    issues[number]["labels"] = [{"name": n} for n in names]
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and cmd[4].endswith("/comments"):
                    number = int(cmd[4].split("/")[-2])
                    if cmd[3] == "POST":
                        comments[number].append(cmd[cmd.index("-f") + 1].removeprefix("body="))
                        return FakeResult(0, json.dumps({"id": 1}))
                    return FakeResult(0, json.dumps([{"id": i, "body": b, "user": {"login": "vally"}} for i, b in enumerate(comments[number])]))
                return FakeResult(1, "", f"unexpected: {cmd}")

            def tick() -> None:
                run_tick(dry_run=False, projects_path=projects, issues_root=root / "state_root", gh=GitHubClient(runner=runner), hc=HcClient(runner=runner), out=io.StringIO(), err=io.StringIO(), tab_rename_sleep_fn=lambda _: None)

            tick()
            self.assertNotIn("baton:notes", [x["name"] for x in issues[30]["labels"]])  # type: ignore[attr-defined]
            self.assertIn("baton:notes", [x["name"] for x in issues[31]["labels"]])  # type: ignore[attr-defined]
            self.assertTrue(comments[31][-1].startswith(baton_tick.NOTES_MISSING_MARKER))
            self.assertEqual(len(comments[30]), 1)

            issues[31]["labels"] = [{"name": "baton:impl"}, {"name": "baton:notes"}]
            tick()
            self.assertEqual(sum(baton_tick.NOTES_MISSING_MARKER in c for c in comments[31]), 1, "같은 이슈에 두 번 알리지 않는다")

            status_out = io.StringIO()
            collect_status(projects_path=projects, issues_root=root / "state_root", gh=GitHubClient(runner=runner), hc=HcClient(runner=runner), out=status_out)
            self.assertIn("사람이 알 것: 1건", status_out.getvalue())
            self.assertNotIn("vally/baton-sandbox#31", status_out.getvalue())

    def test_tick_waits_for_live_session_to_wrap_up_after_issue_closes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")

            now = datetime.now(timezone.utc)
            just_now = now.isoformat()
            long_ago = (now - baton_tick.WRAP_UP_GRACE - timedelta(minutes=1)).isoformat()
            notes = f"{baton_tick.HUMAN_NOTES_MARKER}\n## 사람이 알 것"

            def closed(number: int, closed_at: str, reason: str = "COMPLETED") -> dict[str, object]:
                return {**_make_issue(number, labels=["baton:impl"], state="CLOSED"), "closedAt": closed_at, "stateReason": reason}

            issues = {
                40: closed(40, just_now),
                41: closed(41, just_now),
                42: closed(42, long_ago),
                43: closed(43, just_now, "NOT_PLANNED"),
                44: closed(44, just_now),
                45: closed(45, just_now),
            }
            comments: dict[int, list[str]] = {n: ["진행 기록"] for n in issues}
            comments[41].append(notes)
            unreadable = {45}
            terminals = [
                {
                    "address": f"t-{n}",
                    "name": f"baton-sandbox-{n}",
                    "state": "finished" if n == 44 else "live",
                    "status": {"state": "idle"},
                    "labels": {"harness.ticket": f"vally/baton-sandbox#{n}", "harness.role": "lead", "harness.mode": "poteto"},
                }
                for n in issues
            ]
            killed: list[str] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    for t in terminals:
                        if cmd[3] in (t["address"], t["name"]):
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "kill"]:
                    killed.append(cmd[3])
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "rm"]:
                    terminals[:] = [t for t in terminals if t["address"] != cmd[3]]
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    return FakeResult(0, json.dumps([
                        i for i in issues.values()
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]))
                if cmd[:3] == ["gh", "issue", "view"]:
                    if int(cmd[3]) in unreadable:
                        return FakeResult(1, "", "Something went wrong")
                    return FakeResult(0, json.dumps(issues[int(cmd[3])]))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    number = int(cmd[3])
                    names = [x["name"] for x in issues[number]["labels"]]  # type: ignore[attr-defined]
                    names = [n for n in names if n not in _extract_flag_values(cmd, "--remove-label")] + _extract_flag_values(cmd, "--add-label")
                    issues[number]["labels"] = [{"name": n} for n in names]
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and cmd[4].endswith("/comments"):
                    number = int(cmd[4].split("/")[-2])
                    if cmd[3] == "POST":
                        comments[number].append(cmd[cmd.index("-f") + 1].removeprefix("body="))
                        return FakeResult(0, json.dumps({"id": 1}))
                    return FakeResult(0, json.dumps([{"id": i, "body": b, "user": {"login": "vally"}} for i, b in enumerate(comments[number])]))
                return FakeResult(1, "", f"unexpected: {cmd}")

            def tick(*, dry_run: bool = False) -> dict[int, str]:
                decisions = run_tick(dry_run=dry_run, projects_path=projects, issues_root=root / "state_root", gh=GitHubClient(runner=runner), hc=HcClient(runner=runner), out=io.StringIO(), err=io.StringIO())
                return {d.issue_number: d.action for d in decisions}

            self.assertEqual(
                tick(dry_run=True),
                {40: "skip", 41: "would_cleanup", 42: "would_cleanup", 43: "would_cleanup", 44: "would_cleanup", 45: "skip"},
            )
            self.assertEqual(killed, [])

            self.assertEqual(tick(), {40: "skip", 41: "cleanup", 42: "cleanup", 43: "cleanup", 44: "cleanup", 45: "skip"})
            self.assertEqual(killed, ["t-41", "t-42", "t-43"])
            self.assertEqual(issues[40]["labels"], [{"name": "baton:impl"}])
            self.assertEqual(comments[40], ["진행 기록"], "마무리 중인 세션에는 댓글 누락 알림을 달지 않는다")
            self.assertTrue(comments[42][-1].startswith(baton_tick.NOTES_MISSING_MARKER))

            comments[40].append(notes)
            unreadable.clear()
            self.assertEqual(tick(), {40: "cleanup", 45: "skip"})
            self.assertEqual(killed[-1], "t-40")
            self.assertEqual(issues[40]["labels"], [])

    def test_tick_poteto_closed_issue_cleans_terminal_and_removes_h_impl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"

            issues_state: dict[int, dict[str, object]] = {
                # #8: closed while baton:impl and live terminal remain
                8: _make_issue(8, title="closed with impl", labels=["baton:impl"], state="CLOSED"),
                # #9: closed with baton:impl already gone, but live poteto terminal remains
                9: _make_issue(9, title="closed without impl", labels=[], state="CLOSED"),
            }
            terminals = [
                {
                    "address": "t-poteto-8",
                    "name": "baton-sandbox-8",
                    "state": "live",
                    "status": {"state": "idle"},
                    "labels": {
                        "harness.ticket": "vally/baton-sandbox#8",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
                {
                    "address": "t-poteto-9",
                    "name": "baton-sandbox-9",
                    "state": "live",
                    "status": {"state": "idle"},
                    "labels": {
                        "harness.ticket": "vally/baton-sandbox#9",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
            ]
            killed: list[str] = []
            removed: list[str] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "kill"]:
                    killed.append(cmd[3])
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "rm"]:
                    removed.append(cmd[3])
                    return FakeResult(0, "")
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [
                        i
                        for i in issues_state.values()
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:3] == ["gh", "issue", "view"]:
                    num = int(cmd[3])
                    return FakeResult(0, json.dumps(issues_state[num]))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    num = int(cmd[3])
                    cur_labels: list[dict[str, str]] = issues_state[num]["labels"]  # type: ignore[assignment]
                    to_remove = set(_extract_flag_values(cmd, "--remove-label"))
                    issues_state[num]["labels"] = [x for x in cur_labels if x["name"] not in to_remove]
                    return FakeResult(0, "")
                return FakeResult(1, "", f"unexpected: {cmd}")

            dry = run_tick(
                dry_run=True,
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual({d.issue_number: d.action for d in dry}, {8: "would_cleanup", 9: "would_cleanup"})
            self.assertEqual(killed, [])
            self.assertEqual(removed, [])

            decisions = run_tick(
                dry_run=False,
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual({d.issue_number: d.action for d in decisions}, {8: "cleanup", 9: "cleanup"})
            self.assertEqual(killed, ["t-poteto-8", "t-poteto-9"])
            self.assertEqual(removed, ["t-poteto-8", "t-poteto-9"])
            self.assertEqual(issues_state[8]["labels"], [])

    def test_status_shows_poteto_and_script_mode_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            poteto_repo = root / "poteto-repo"
            script_repo = root / "script-repo"
            poteto_repo.mkdir()
            script_repo.mkdir()
            (poteto_repo / "baton.toml").write_text(
                '[lead]\nmode = "poteto"\nagent = "agy"\n',
                encoding="utf-8",
            )
            (script_repo / "baton.toml").write_text(
                '[verify]\nlocal = []\n[workspace]\nworktrees = "../wt-s"\n',
                encoding="utf-8",
            )
            projects = root / "projects.toml"
            projects.write_text(
                f'[[project]]\npath = "{poteto_repo}"\n[[project]]\npath = "{script_repo}"\n',
                encoding="utf-8",
            )
            state_root = root / "state_root"

            terminals = [
                {
                    "address": "t-p1",
                    "name": "poteto-repo-1",
                    "state": "live",
                    "status": {"state": "working"},
                    "labels": {
                        "harness.ticket": "vally/poteto-repo#1",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                }
            ]
            hc_runs: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": "t-script-2"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    slug = "vally/poteto-repo" if cwd == poteto_repo else "vally/script-repo"
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": slug}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    repo_arg = cmd[cmd.index("-R") + 1]
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    if state == "open" and repo_arg == "vally/poteto-repo" and lbl == "baton:impl":
                        return FakeResult(0, json.dumps([_make_issue(1, title="poteto impl", labels=["baton:impl"])]))
                    if state == "open" and repo_arg == "vally/script-repo" and lbl == "baton:ready":
                        return FakeResult(0, json.dumps([_make_issue(2, title="script ready", labels=["baton:ready"])]))
                    return FakeResult(0, "[]")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            # 1. status and models show poteto agent & model clearly
            status_out = io.StringIO()
            rows = collect_status(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=status_out,
            )
            by_ticket = {r["ticket"]: r for r in rows}
            self.assertIn("vally/poteto-repo#1", by_ticket)
            self.assertEqual(by_ticket["vally/poteto-repo#1"]["lead"], "poteto (agy/gemini-4-neon-high: working)")
            self.assertEqual(by_ticket["vally/script-repo#2"]["lead"], "-")
            self.assertIn("poteto (agy/gemini-4-neon-high: working)", status_out.getvalue())

            models_out = io.StringIO()
            with contextlib.redirect_stdout(models_out):
                self.assertEqual(cli_main(["models", "--repo", str(poteto_repo)]), 0)
            self.assertIn("lead (poteto): agy / gemini-4-neon-high", models_out.getvalue())

            # 2. tick launches agy poteto session for ready issue, or script lead for script-repo
            decisions = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            by_num = {(d.repo_path.name, d.issue_number): d for d in decisions}
            self.assertEqual(by_num[("poteto-repo", 1)].action, "skip")
            self.assertEqual(by_num[("script-repo", 2)].action, "launch")
            self.assertEqual(len(hc_runs), 1)
            script_cmd = hc_runs[0]
            self.assertEqual(Path(script_cmd[script_cmd.index("--cwd") + 1]), script_repo)
            self.assertNotIn("harness.mode=poteto", _extract_flag_values(script_cmd, "--label"))
            sep = script_cmd.index("--")
            self.assertEqual(script_cmd[sep + 2 :], ["lead", "vally/script-repo#2"])

    def test_tick_poteto_agy_launches_agy_command_with_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "agy-repo"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\nagent = "agy"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"
            state_root = root / "state_root"
            hc_runs: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": "t-agy-1"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/agy-repo"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    if state == "open" and lbl == "baton:ready":
                        return FakeResult(0, json.dumps([_make_issue(1, title="agy issue", labels=["baton:ready"])]))
                    return FakeResult(0, "[]")
                if cmd[:3] == ["gh", "issue", "edit"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            decisions = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0].action, "launch")
            self.assertEqual(len(hc_runs), 1)
            wrapped = hc_runs[0][hc_runs[0].index("--") + 1 :]
            self.assertEqual(wrapped[0], "sh")
            self.assertEqual(wrapped[1], "-c")
            self.assertIn("exec agy --model", wrapped[2])
            self.assertIn("--mode auto --dangerously-skip-permissions -i", wrapped[2])
            self.assertEqual(wrapped[4], "gemini-4-neon-high")
            self.assertTrue(Path(wrapped[5]).read_text(encoding="utf-8").startswith("/poteto-mode\n"))

    def test_tick_poteto_launches_terminal_before_label_edit_and_handles_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"
            state_root = root / "state_root"
            lock_path = root / "tick.lock"

            # 1. Success order: hc.run happens BEFORE gh.issue.edit
            events: list[tuple[str, object]] = []

            def runner_ok(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "run"]:
                    events.append(("hc_run", cmd))
                    return FakeResult(0, json.dumps({"address": "t-poteto-1"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    if cmd[cmd.index("--state") + 1] == "open" and lbl == "baton:ready":
                        return FakeResult(0, json.dumps([_make_issue(1, title="order test", labels=["baton:ready"])]))
                    return FakeResult(0, "[]")
                if cmd[:3] == ["gh", "issue", "edit"]:
                    events.append(("gh_edit", cmd))
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            decisions = run_tick(
                projects_path=projects,
                issues_root=state_root,
                lock_path=lock_path,
                gh=GitHubClient(runner=runner_ok),
                hc=HcClient(runner=runner_ok),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0].action, "launch")
            self.assertEqual([e[0] for e in events], ["hc_run", "gh_edit"])

            # 2. hc.run failure: baton:ready must NOT be edited
            events.clear()

            def runner_launch_fail(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "run"]:
                    events.append(("hc_run", cmd))
                    return FakeResult(1, "", "hc launch failed")
                return runner_ok(cmd, cwd)

            with self.assertRaises(ExternalCommandError):
                run_tick(
                    projects_path=projects,
                    issues_root=state_root,
                    lock_path=lock_path,
                    gh=GitHubClient(runner=runner_launch_fail),
                    hc=HcClient(runner=runner_launch_fail),
                    out=io.StringIO(),
                    err=io.StringIO(),
                )
            self.assertEqual([e[0] for e in events], ["hc_run"])

            # 3. gh.issue.edit failure after launch: launched terminal must be killed and removed
            events.clear()

            def runner_edit_fail(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:3] == ["gh", "issue", "edit"]:
                    events.append(("gh_edit", cmd))
                    return FakeResult(1, "", "gh edit failed")
                if cmd[:2] == ["hc", "kill"]:
                    events.append(("hc_kill", cmd[3]))
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "rm"]:
                    events.append(("hc_rm", cmd[3]))
                    return FakeResult(0, "")
                return runner_ok(cmd, cwd)

            with self.assertRaises(ExternalCommandError):
                run_tick(
                    projects_path=projects,
                    issues_root=state_root,
                    lock_path=lock_path,
                    gh=GitHubClient(runner=runner_edit_fail),
                    hc=HcClient(runner=runner_edit_fail),
                    out=io.StringIO(),
                    err=io.StringIO(),
                )
            self.assertEqual(
                [(kind, val if kind != "hc_run" and kind != "gh_edit" else kind) for kind, val in events],
                [("hc_run", "hc_run"), ("gh_edit", "gh_edit"), ("hc_kill", "t-poteto-1"), ("hc_rm", "t-poteto-1")],
            )

    def test_tick_flock_prevents_concurrent_overlap_for_poteto_and_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg_state = root / "state"
            script_repo = root / "script-repo"
            script_repo.mkdir()
            (script_repo / "baton.toml").write_text('[verify]\nlocal = []\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{script_repo}"\n', encoding="utf-8")

            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_state)}, clear=False):
                lock_path = default_tick_lock_path()
                self.assertEqual(lock_path, xdg_state / "baton" / "tick.lock")
                lock_path.parent.mkdir(parents=True, exist_ok=True)

                # Hold lock via open file descriptor -> cli_main(["tick", ...]) exits 0 with one line
                with lock_path.open("a+", encoding="utf-8") as holder:
                    fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        cli_out = io.StringIO()
                        with contextlib.redirect_stdout(cli_out):
                            rc = cli_main(["tick", "--projects", str(projects)])
                        self.assertEqual(rc, 0)
                        self.assertEqual(cli_out.getvalue(), "다른 tick 실행 중\n")
                    finally:
                        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

            # Explicit lock_path with script-mode run_tick: blocked while locked, runs once unlocked
            custom_lock = root / "custom.lock"
            custom_lock.parent.mkdir(parents=True, exist_ok=True)
            calls: list[list[str]] = []
            hc_runs: list[list[str]] = []

            def script_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                calls.append(cmd)
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": "t-s-1"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/script-repo"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    if lbl == "baton:ready":
                        return FakeResult(0, json.dumps([_make_issue(5, title="script ready", labels=["baton:ready"])]))
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            with custom_lock.open("a+", encoding="utf-8") as holder:
                fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    blocked_out = io.StringIO()
                    blocked_decisions = run_tick(
                        projects_path=projects,
                        lock_path=custom_lock,
                        gh=GitHubClient(runner=script_runner),
                        hc=HcClient(runner=script_runner),
                        out=blocked_out,
                        err=io.StringIO(),
                    )
                    self.assertEqual(blocked_decisions, [])
                    self.assertEqual(blocked_out.getvalue(), "다른 tick 실행 중\n")
                    self.assertEqual(calls, [])
                finally:
                    fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

            resumed_decisions = run_tick(
                projects_path=projects,
                lock_path=custom_lock,
                gh=GitHubClient(runner=script_runner),
                hc=HcClient(runner=script_runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual(len(resumed_decisions), 1)
            self.assertEqual(resumed_decisions[0].action, "launch")
            self.assertEqual(len(hc_runs), 1)

    def test_tick_keeps_finished_poteto_terminal_while_open_and_cleans_on_close_or_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            poteto_repo = root / "poteto-repo"
            script_repo = root / "script-repo"
            poteto_repo.mkdir()
            script_repo.mkdir()
            (poteto_repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            (script_repo / "baton.toml").write_text('[verify]\nlocal = []\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(
                f'[[project]]\npath = "{poteto_repo}"\n[[project]]\npath = "{script_repo}"\n',
                encoding="utf-8",
            )
            state_root = root / "state_root"
            lock_path = root / "tick.lock"

            poteto_issues: dict[int, dict[str, object]] = {
                10: _make_issue(10, title="open crashed poteto", labels=["baton:impl"], state="OPEN"),
                11: _make_issue(11, title="closed no label finished poteto", labels=[], state="CLOSED"),
                12: _make_issue(12, title="closed impl finished poteto", labels=["baton:impl"], state="CLOSED"),
                13: _make_issue(13, title="open ready poteto", labels=["baton:ready"], state="OPEN"),
            }
            terminals = [
                {
                    "address": "t-poteto-10",
                    "name": "poteto-repo-10",
                    "state": "finished",
                    "status": None,
                    "labels": {
                        "harness.ticket": "vally/poteto-repo#10",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
                {
                    "address": "t-poteto-11",
                    "name": "poteto-repo-11",
                    "state": "finished",
                    "status": None,
                    "labels": {
                        "harness.ticket": "vally/poteto-repo#11",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
                {
                    "address": "t-poteto-12",
                    "name": "poteto-repo-12",
                    "state": "finished",
                    "status": None,
                    "labels": {
                        "harness.ticket": "vally/poteto-repo#12",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
                {
                    "address": "t-script-99",
                    "name": "script-repo-99",
                    "state": "finished",
                    "status": None,
                    "labels": {
                        "harness.ticket": "vally/script-repo#99",
                        "harness.role": "lead",
                    },
                },
            ]
            removed: list[str] = []
            killed: list[str] = []
            hc_runs: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "kill"]:
                    killed.append(cmd[3])
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "rm"]:
                    removed.append(cmd[3])
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": "t-poteto-13"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    slug = "vally/poteto-repo" if cwd == poteto_repo else "vally/script-repo"
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": slug}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    repo_arg = cmd[cmd.index("-R") + 1]
                    if repo_arg != "vally/poteto-repo":
                        return FakeResult(0, "[]")
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [
                        i
                        for i in poteto_issues.values()
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:3] == ["gh", "issue", "view"]:
                    num = int(cmd[3])
                    return FakeResult(0, json.dumps(poteto_issues[num]))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    num = int(cmd[3])
                    cur_labels: list[dict[str, str]] = poteto_issues[num]["labels"]  # type: ignore[assignment]
                    to_remove = set(_extract_flag_values(cmd, "--remove-label"))
                    to_add = _extract_flag_values(cmd, "--add-label")
                    kept = [x for x in cur_labels if x["name"] not in to_remove]
                    for lbl in to_add:
                        if not any(x["name"] == lbl for x in kept):
                            kept.append({"name": lbl})
                    poteto_issues[num]["labels"] = kept
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            dry_decisions = run_tick(
                dry_run=True,
                projects_path=projects,
                issues_root=state_root,
                lock_path=lock_path,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            dry_by_num = {d.issue_number: d for d in dry_decisions}
            self.assertEqual(dry_by_num[10].action, "skip")
            self.assertEqual(dry_by_num[11].action, "would_cleanup")
            self.assertEqual(dry_by_num[12].action, "would_cleanup")
            self.assertEqual(dry_by_num[13].action, "would_launch")
            self.assertEqual(removed, [])
            self.assertEqual(killed, [])
            self.assertEqual(hc_runs, [])
            self.assertEqual(poteto_issues[12]["labels"], [{"name": "baton:impl"}])

            decisions = run_tick(
                dry_run=False,
                projects_path=projects,
                issues_root=state_root,
                lock_path=lock_path,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            by_num = {d.issue_number: d for d in decisions}
            self.assertEqual(by_num[10].action, "skip")
            self.assertEqual(by_num[11].action, "cleanup")
            self.assertEqual(by_num[12].action, "cleanup")
            self.assertEqual(by_num[13].action, "launch")

            # Open poteto finished terminal #10 MUST NOT be removed; script #99 and closed poteto #11/#12 MUST be removed
            self.assertNotIn("t-poteto-10", removed)
            self.assertIn("t-script-99", removed)
            self.assertIn("t-poteto-11", removed)
            self.assertIn("t-poteto-12", removed)
            self.assertEqual(killed, [])
            self.assertEqual(poteto_issues[12]["labels"], [])
            self.assertEqual(len(hc_runs), 1)

    def test_isolated_tick_lock_uses_temp_xdg_state_home(self) -> None:
        real_default = Path.home() / ".local" / "state" / "baton" / "tick.lock"
        isolated_lock = default_tick_lock_path()
        self.assertEqual(isolated_lock, Path(self._isolated_state_dir.name) / "baton" / "tick.lock")
        self.assertNotEqual(isolated_lock.resolve(), real_default.resolve())

        with tempfile.TemporaryDirectory() as tmp:
            projects = Path(tmp) / "projects.toml"
            projects.write_text("", encoding="utf-8")
            decisions = run_tick(projects_path=projects, out=io.StringIO(), err=io.StringIO())
            self.assertEqual(decisions, [])
            self.assertTrue(isolated_lock.exists())

    def test_prompt_merge_rules_queue_direct_and_required_checks(self) -> None:
        issue = Issue(
            number=42,
            title="규칙 테스트",
            body="## 목표\n테스트\n",
            author="vally",
            labels=["baton:ready"],
            state="OPEN",
            url="https://github.com/vally/baton-sandbox/issues/42",
        )

        # 1. queue without required checks (custom label)
        cfg_queue_no_req = RepoConfig(
            root=Path("/tmp/repo"),
            checks=ChecksConfig(required=[]),
            merge=MergeConfig(method="queue", label="merge-queue"),
        )
        p_queue_no_req = build_poteto_prompt(
            repo_slug="vally/baton-sandbox",
            issue=issue,
            repo_cfg=cfg_queue_no_req,
        )
        self.assertIn(
            "독립 검증·리뷰가 끝나면 PR을 올리고 바로 gh pr edit <PR> --add-label merge-queue로 머지 큐에 올린다. "
            "PR의 필수 검사는 큐가 기다리므로 세션은 기다리지 않는다. "
            "gh pr merge는 쓰지 않는다.",
            p_queue_no_req,
        )
        wait_command = re.search(
            r"python3 (\S+/wait_for_merge\.py) --repo vally/baton-sandbox --pr <PR> --label merge-queue", p_queue_no_req
        )
        self.assertIsNotNone(wait_command)
        self.assertTrue(Path(wait_command.group(1)).is_file())
        self.assertNotIn("필수 검사가 통과하고", p_queue_no_req)
        self.assertNotIn("지켜본다", p_queue_no_req)
        self.assertNotIn("필수 검사:", p_queue_no_req)

        # 2. queue with required checks
        cfg_queue_req = RepoConfig(
            root=Path("/tmp/repo"),
            checks=ChecksConfig(required=["ci-ok", "lint"]),
            merge=MergeConfig(method="queue", label="queue"),
        )
        p_queue_req = build_poteto_prompt(
            repo_slug="vally/baton-sandbox",
            issue=issue,
            repo_cfg=cfg_queue_req,
        )
        self.assertIn("gh pr edit <PR> --add-label queue로 머지 큐에 올린다.", p_queue_req)
        self.assertIn("(필수 검사: ci-ok, lint)", p_queue_req)

        # 3. direct without required checks
        cfg_direct_no_req = RepoConfig(
            root=Path("/tmp/repo"),
            checks=ChecksConfig(required=[]),
            merge=MergeConfig(method="direct", label="queue"),
        )
        p_direct_no_req = build_poteto_prompt(
            repo_slug="vally/baton-sandbox",
            issue=issue,
            repo_cfg=cfg_direct_no_req,
        )
        self.assertIn(
            "필수 검사가 통과하고 독립 검증·리뷰가 끝나면 "
            "gh pr merge <PR> --squash --match-head-commit <검증한 HEAD>로 머지한다.",
            p_direct_no_req,
        )
        self.assertNotIn("gh pr edit <PR> --add-label", p_direct_no_req)
        self.assertNotIn("필수 검사:", p_direct_no_req)

        # 4. direct with required checks
        cfg_direct_req = RepoConfig(
            root=Path("/tmp/repo"),
            checks=ChecksConfig(required=["ci-ok"]),
            merge=MergeConfig(method="direct"),
        )
        p_direct_req = build_poteto_prompt(
            repo_slug="vally/baton-sandbox",
            issue=issue,
            repo_cfg=cfg_direct_req,
        )
        self.assertIn("gh pr merge <PR> --squash --match-head-commit <검증한 HEAD>로 머지한다.", p_direct_req)
        self.assertIn("(필수 검사: ci-ok)", p_direct_req)

    def test_tick_poteto_human_cleared_resumes_live_and_relaunches_dead(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[lead]\nmode = "poteto"\n[checks]\nrequired = ["ci-ok"]\n[merge]\nmethod = "direct"\n',
                encoding="utf-8",
            )
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"
            state_root = root / "state_root"

            issues: dict[int, dict[str, object]] = {
                20: _make_issue(20, title="live human blocked", labels=["baton:impl", "baton:human", "baton:needs-you"]),
                21: _make_issue(21, title="dead human blocked", labels=["baton:impl", "baton:human", "baton:needs-you"]),
                22: _make_issue(22, title="normal impl", labels=["baton:impl"]),
            }
            terminals: list[dict[str, object]] = [
                {
                    "address": "t-poteto-20",
                    "name": "baton-sandbox-20",
                    "state": "live",
                    "status": {"state": "idle"},
                    "labels": {
                        "harness.ticket": "vally/baton-sandbox#20",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
                {
                    "address": "t-poteto-21",
                    "name": "baton-sandbox-21",
                    "state": "finished",
                    "status": None,
                    "labels": {
                        "harness.ticket": "vally/baton-sandbox#21",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
            ]
            hc_sends: list[tuple[str, str]] = []
            hc_runs: list[list[str]] = []
            hc_rms: list[str] = []
            label_edits: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "send"]:
                    hc_sends.append((cmd[-2], cmd[-1]))
                    return FakeResult(0, json.dumps({"sent": True}))
                if cmd[:2] == ["hc", "rm"]:
                    hc_rms.append(cmd[3])
                    terminals[:] = [t for t in terminals if t["address"] != cmd[3] and t["name"] != cmd[3]]
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    terminals.append(
                        {
                            "address": "t-poteto-21-new",
                            "name": "baton-sandbox-21",
                            "state": "live",
                            "status": {"state": "working"},
                            "labels": {
                                "harness.ticket": "vally/baton-sandbox#21",
                                "harness.role": "lead",
                                "harness.mode": "poteto",
                            },
                        }
                    )
                    return FakeResult(0, json.dumps({"address": "t-poteto-21-new"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [
                        i
                        for i in issues.values()
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    label_edits.append(cmd)
                    num = int(cmd[3])
                    cur_labels: list[dict[str, str]] = issues[num]["labels"]  # type: ignore[assignment]
                    to_remove = set(_extract_flag_values(cmd, "--remove-label"))
                    issues[num]["labels"] = [x for x in cur_labels if x["name"] not in to_remove]
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            # Tick 1: baton:human present -> records blocked state and skips without sending/launching
            d1 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual({d.issue_number: d.action for d in d1}, {20: "skip", 21: "skip", 22: "skip"})
            self.assertEqual(hc_sends, [])
            self.assertEqual(hc_runs, [])

            # Human answers and removes baton:human (leaving baton:needs-you on #20, removing both on #21)
            issues[20]["labels"] = [{"name": "baton:impl"}, {"name": "baton:needs-you"}]
            issues[21]["labels"] = [{"name": "baton:impl"}]

            # Dry-run shows would_resume / would_launch with no side effects
            d_dry = run_tick(
                dry_run=True,
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual(
                {d.issue_number: d.action for d in d_dry},
                {20: "would_resume", 21: "would_launch", 22: "skip"},
            )
            self.assertEqual(hc_sends, [])
            self.assertEqual(hc_runs, [])
            self.assertEqual(hc_rms, [])
            self.assertEqual(label_edits, [])

            # Real tick: #20 gets hc.send + baton:needs-you removed, #21 removes dead terminal & relaunches with resume note
            d2 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual(
                {d.issue_number: d.action for d in d2},
                {20: "resume", 21: "launch", 22: "skip"},
            )
            self.assertEqual(hc_sends, [("t-poteto-20", POTETO_HUMAN_ANSWERED_MESSAGE)])
            self.assertEqual(issues[20]["labels"], [{"name": "baton:impl"}])
            self.assertEqual(hc_rms, ["t-poteto-21"])
            self.assertEqual(len(hc_runs), 1)
            prompt_file = Path(hc_runs[0][hc_runs[0].index("--") + 1 + 5])
            prompt_text = prompt_file.read_text(encoding="utf-8")
            self.assertIn("gh pr merge <PR> --squash --match-head-commit <검증한 HEAD>로 머지한다.", prompt_text)
            self.assertIn("(필수 검사: ci-ok)", prompt_text)
            self.assertIn(POTETO_RESUME_NOTE, prompt_text)

            # Tick 3: state cleared, both live -> skipped without duplicate send or launch
            hc_sends.clear()
            hc_runs.clear()
            d3 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual({d.issue_number: d.action for d in d3}, {20: "skip", 21: "skip", 22: "skip"})
            self.assertEqual(hc_sends, [])
            self.assertEqual(hc_runs, [])

    @mock.patch("baton.tick.MAX_CONCURRENT_LEADS", 2)
    def test_tick_poteto_human_cleared_dead_respects_concurrency_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"
            state_root = root / "state_root"

            issues: dict[int, dict[str, object]] = {
                1: _make_issue(1, title="active 1", labels=["baton:impl"]),
                2: _make_issue(2, title="active 2", labels=["baton:impl"]),
                3: _make_issue(3, title="dead human", labels=["baton:impl", "baton:human"]),
            }
            terminals = [
                {
                    "address": "t-1",
                    "name": "baton-sandbox-1",
                    "state": "live",
                    "status": {"state": "working"},
                    "labels": {"harness.ticket": "vally/baton-sandbox#1", "harness.role": "lead", "harness.mode": "poteto"},
                },
                {
                    "address": "t-2",
                    "name": "baton-sandbox-2",
                    "state": "live",
                    "status": {"state": "working"},
                    "labels": {"harness.ticket": "vally/baton-sandbox#2", "harness.role": "lead", "harness.mode": "poteto"},
                },
            ]
            hc_runs: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": "t-3-new"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [
                        i
                        for i in issues.values()
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            # Tick 1: record baton:human on #3
            run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            issues[3]["labels"] = [{"name": "baton:impl"}]

            # Tick 2: cap=2 reached -> #3 cannot relaunch yet, state preserved
            d2 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            by_num2 = {d.issue_number: d for d in d2}
            self.assertEqual(by_num2[3].action, "skip")
            self.assertIn("상한", by_num2[3].reason)
            self.assertEqual(hc_runs, [])

            # Slot opens (#2 exits) -> Tick 3 relaunches #3 with resume note
            terminals[1]["state"] = "finished"
            d3 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            by_num3 = {d.issue_number: d for d in d3}
            self.assertEqual(by_num3[3].action, "launch")
            self.assertEqual(len(hc_runs), 1)

    def test_isolated_tick_issue_dirs_isolated_when_issues_root_omitted(self) -> None:
        expected_isolated = Path(self._isolated_state_dir.name) / "baton" / "issues"
        self.assertEqual(baton_config.default_issues_root(), expected_isolated)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")

            issues = [_make_issue(8, title="human blocked", labels=["baton:impl", "baton:human"])]

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [
                        i
                        for i in issues
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                return FakeResult(1, "", f"unexpected: {cmd}")

            run_tick(
                projects_path=projects,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            created_states = list((expected_isolated / "baton-sandbox").glob("8/poteto-state.json"))
            self.assertEqual(len(created_states), 1)
            self.assertEqual(json.loads(created_states[0].read_text(encoding="utf-8")), {"was_human_blocked": True})

    def test_tick_poteto_human_attached_and_detached_between_ticks_resumes_via_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            poteto_repo = root / "poteto-repo"
            script_repo = root / "script-repo"
            poteto_repo.mkdir()
            script_repo.mkdir()
            (poteto_repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            (script_repo / "baton.toml").write_text('[verify]\nlocal = []\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(
                f'[[project]]\npath = "{poteto_repo}"\n[[project]]\npath = "{script_repo}"\n',
                encoding="utf-8",
            )
            state_root = root / "state_root"

            # #30: live poteto baton:impl, #31: dead poteto baton:impl, #32: poteto baton:impl + baton:human, #33: poteto baton:ready (blocked by owner)
            # #50: script baton:impl (must never trigger timeline call)
            poteto_issues: dict[int, dict[str, object]] = {
                30: _make_issue(30, title="live quick toggle", labels=["baton:impl", "baton:needs-you"]),
                31: _make_issue(31, title="dead quick toggle", labels=["baton:impl"]),
                32: _make_issue(32, title="still blocked", labels=["baton:impl", "baton:human"]),
                33: _make_issue(33, title="ready other author", labels=["baton:ready"], author="other"),
            }
            script_issues: dict[int, dict[str, object]] = {
                50: _make_issue(50, title="script ship-wait", labels=["baton:ship-wait"]),
                51: _make_issue(51, title="script impl human", labels=["baton:impl", "baton:human"]),
            }
            # Multi-page (--paginate --slurp) style events for #30, flat list for #31
            timelines: dict[int, object] = {
                30: [
                    [
                        {"event": "labeled", "created_at": "2026-12-14T01:00:00Z", "label": {"name": "baton:human"}},
                        {"event": "unlabeled", "created_at": "2026-12-14T01:00:10Z", "label": {"name": "bug"}},
                    ],
                    [
                        {"event": "unlabeled", "created_at": "2026-12-14T01:01:00Z", "label": {"name": "baton:human"}},
                    ],
                ],
                31: [
                    {"event": "labeled", "created_at": "2026-12-14T01:00:00Z", "label": {"name": "baton:human"}},
                    {"event": "unlabeled", "created_at": "2026-12-14T01:02:00Z", "label": {"name": "baton:human"}},
                ],
            }
            terminals: list[dict[str, object]] = [
                {
                    "address": "t-p30",
                    "name": "poteto-repo-30",
                    "state": "live",
                    "status": {"state": "idle"},
                    "labels": {
                        "harness.ticket": "vally/poteto-repo#30",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
                {
                    "address": "t-p31",
                    "name": "poteto-repo-31",
                    "state": "finished",
                    "status": None,
                    "labels": {
                        "harness.ticket": "vally/poteto-repo#31",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                },
                {
                    "address": "t-s50",
                    "name": "script-repo-50",
                    "state": "live",
                    "status": {"state": "working"},
                    "labels": {
                        "harness.ticket": "vally/script-repo#50",
                        "harness.role": "lead",
                    },
                },
            ]
            timeline_calls: list[tuple[str, int]] = []
            hc_sends: list[tuple[str, str]] = []
            hc_runs: list[list[str]] = []
            hc_rms: list[str] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "send"]:
                    hc_sends.append((cmd[-2], cmd[-1]))
                    return FakeResult(0, json.dumps({"sent": True}))
                if cmd[:2] == ["hc", "rm"]:
                    hc_rms.append(cmd[3])
                    terminals[:] = [t for t in terminals if t["address"] != cmd[3] and t["name"] != cmd[3]]
                    return FakeResult(0, "")
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    terminals.append(
                        {
                            "address": "t-p31-new",
                            "name": "poteto-repo-31",
                            "state": "live",
                            "status": {"state": "working"},
                            "labels": {
                                "harness.ticket": "vally/poteto-repo#31",
                                "harness.role": "lead",
                                "harness.mode": "poteto",
                            },
                        }
                    )
                    return FakeResult(0, json.dumps({"address": "t-p31-new"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    slug = "vally/poteto-repo" if cwd == poteto_repo else "vally/script-repo"
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": slug}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    repo_arg = cmd[cmd.index("-R") + 1]
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    src = poteto_issues if repo_arg == "vally/poteto-repo" else script_issues
                    matched = [
                        i
                        for i in src.values()
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    num = int(cmd[3])
                    cur_labels: list[dict[str, str]] = poteto_issues[num]["labels"]  # type: ignore[assignment]
                    to_remove = set(_extract_flag_values(cmd, "--remove-label"))
                    poteto_issues[num]["labels"] = [x for x in cur_labels if x["name"] not in to_remove]
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"]:
                    endpoint = next((tok for tok in cmd if "/timeline" in tok), "")
                    if endpoint:
                        parts = endpoint.split("/")
                        repo_slug = f"{parts[1]}/{parts[2]}"
                        issue_num = int(parts[4])
                        timeline_calls.append((repo_slug, issue_num))
                        return FakeResult(0, json.dumps(timelines.get(issue_num, [])))
                return FakeResult(1, "", f"unexpected: {cmd}")

            # 1. Dry-run detects #30 (would_resume) and #31 (would_launch) without writing state
            dry_err = io.StringIO()
            d_dry = run_tick(
                dry_run=True,
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=dry_err,
            )
            self.assertEqual(dry_err.getvalue(), "")
            self.assertEqual(
                {(d.repo_path.name, d.issue_number): d.action for d in d_dry},
                {
                    ("poteto-repo", 30): "would_resume",
                    ("poteto-repo", 31): "would_launch",
                    ("poteto-repo", 32): "skip",
                    ("poteto-repo", 33): "skip",
                    ("script-repo", 50): "skip",
                    ("script-repo", 51): "skip",
                },
            )
            self.assertFalse(state_root.exists())
            # Timeline queried ONLY for poteto baton:impl without baton:human (#30, #31)
            self.assertEqual(timeline_calls, [("vally/poteto-repo", 30), ("vally/poteto-repo", 31)])

            # 2. Real tick resumes #30 and relaunches #31, recording last_human_unlabeled_at
            timeline_calls.clear()
            real_err = io.StringIO()
            d_real = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=real_err,
            )
            self.assertEqual(real_err.getvalue(), "")
            self.assertEqual(
                {(d.repo_path.name, d.issue_number): d.action for d in d_real},
                {
                    ("poteto-repo", 30): "resume",
                    ("poteto-repo", 31): "launch",
                    ("poteto-repo", 32): "skip",
                    ("poteto-repo", 33): "skip",
                    ("script-repo", 50): "skip",
                    ("script-repo", 51): "skip",
                },
            )
            self.assertEqual(hc_sends, [("t-p30", POTETO_HUMAN_ANSWERED_MESSAGE)])
            self.assertEqual(poteto_issues[30]["labels"], [{"name": "baton:impl"}])
            self.assertEqual(hc_rms, ["t-p31"])
            self.assertEqual(len(hc_runs), 1)
            state_30 = json.loads(
                next((state_root / "poteto-repo").glob("30/poteto-state.json")).read_text(encoding="utf-8")
            )
            state_31 = json.loads(
                next((state_root / "poteto-repo").glob("31/poteto-state.json")).read_text(encoding="utf-8")
            )
            self.assertEqual(state_30, {"was_human_blocked": False, "last_human_unlabeled_at": "2026-12-14T01:01:00Z"})
            self.assertEqual(state_31, {"was_human_blocked": False, "last_human_unlabeled_at": "2026-12-14T01:02:00Z"})

            # 3. Next tick with unchanged timeline does NOT duplicate resume/launch
            hc_sends.clear()
            hc_runs.clear()
            d_next = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual({d.action for d in d_next}, {"skip"})
            self.assertEqual(hc_sends, [])
            self.assertEqual(hc_runs, [])

            # 4. Second attach+detach cycle between ticks on #30 -> resumes again and updates timestamp
            timelines[30][1].append(  # type: ignore[index]
                {"event": "unlabeled", "created_at": "2026-12-14T01:05:00Z", "label": {"name": "baton:human"}}
            )
            d_cycle2 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            by_30 = next(d for d in d_cycle2 if d.issue_number == 30)
            self.assertEqual(by_30.action, "resume")
            self.assertEqual(hc_sends, [("t-p30", POTETO_HUMAN_ANSWERED_MESSAGE)])
            state_30_after = json.loads(
                next((state_root / "poteto-repo").glob("30/poteto-state.json")).read_text(encoding="utf-8")
            )
            self.assertEqual(
                state_30_after,
                {"was_human_blocked": False, "last_human_unlabeled_at": "2026-12-14T01:05:00Z"},
            )

    def test_tick_poteto_ready_relaunch_resets_human_resume_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"

            issues: dict[int, dict[str, object]] = {
                5: _make_issue(5, title="reopened ready", labels=["baton:impl", "baton:human"]),
            }
            timeline_events: list[dict[str, object]] = []
            terminals: list[dict[str, object]] = []
            hc_sends: list[tuple[str, str]] = []
            hc_runs: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    target = cmd[3]
                    for t in terminals:
                        if t["address"] == target or t["name"] == target:
                            return FakeResult(0, json.dumps(_hc_get_item(t)))
                    return FakeResult(3, "", "not_found")
                if cmd[:2] == ["hc", "send"]:
                    hc_sends.append((cmd[-2], cmd[-1]))
                    return FakeResult(0, json.dumps({"sent": True}))
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    addr = f"t-5-{len(hc_runs)}"
                    terminals.append(
                        {
                            "address": addr,
                            "name": "baton-sandbox-5",
                            "state": "live",
                            "status": {"state": "working"},
                            "labels": {
                                "harness.ticket": "vally/baton-sandbox#5",
                                "harness.role": "lead",
                                "harness.mode": "poteto",
                            },
                        }
                    )
                    return FakeResult(0, json.dumps({"address": addr}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [
                        i
                        for i in issues.values()
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:3] == ["gh", "issue", "edit"]:
                    num = int(cmd[3])
                    cur_labels: list[dict[str, str]] = issues[num]["labels"]  # type: ignore[assignment]
                    to_remove = set(_extract_flag_values(cmd, "--remove-label"))
                    to_add = _extract_flag_values(cmd, "--add-label")
                    kept = [x for x in cur_labels if x["name"] not in to_remove]
                    for lbl in to_add:
                        if not any(x["name"] == lbl for x in kept):
                            kept.append({"name": lbl})
                    issues[num]["labels"] = kept
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, json.dumps(timeline_events))
                return FakeResult(1, "", f"unexpected: {cmd}")

            # Tick 1: baton:human sets was_human_blocked=True
            run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            state_file = next((state_root / "baton-sandbox").glob("5/poteto-state.json"))
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), {"was_human_blocked": True})

            # Human manually removes baton:human (creating unlabeled event at T1) and moves #5 back to baton:ready
            timeline_events.append(
                {"event": "unlabeled", "created_at": "2026-12-14T02:00:00Z", "label": {"name": "baton:human"}}
            )
            issues[5]["labels"] = [{"name": "baton:ready"}]

            # Tick 2: fresh baton:ready launch resets was_human_blocked=False and records T1
            err_buf = io.StringIO()
            d2 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=err_buf,
            )
            self.assertEqual(err_buf.getvalue(), "")
            self.assertEqual([d.action for d in d2], ["launch"])
            self.assertEqual(
                json.loads(state_file.read_text(encoding="utf-8")),
                {"was_human_blocked": False, "last_human_unlabeled_at": "2026-12-14T02:00:00Z"},
            )

            # Tick 3: newly launched live baton:impl session must NOT get spurious hc.send
            d3 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual([d.action for d in d3], ["skip"])
            self.assertEqual(hc_sends, [])

            # Tick 4: a NEW baton:human unlabeled event after relaunch DOES resume the session
            timeline_events.append(
                {"event": "unlabeled", "created_at": "2026-12-14T02:05:00Z", "label": {"name": "baton:human"}}
            )
            d4 = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            self.assertEqual([d.action for d in d4], ["resume"])
            self.assertEqual(hc_sends, [("t-5-1", POTETO_HUMAN_ANSWERED_MESSAGE)])

    def test_tick_poteto_timeline_error_warns_and_falls_back_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "baton-sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            state_root = root / "state_root"

            issues: dict[int, dict[str, object]] = {
                7: _make_issue(7, title="fallback blocked", labels=["baton:impl", "baton:human"]),
            }
            terminals = [
                {
                    "address": "t-7",
                    "name": "baton-sandbox-7",
                    "state": "live",
                    "status": {"state": "idle"},
                    "labels": {
                        "harness.ticket": "vally/baton-sandbox#7",
                        "harness.role": "lead",
                        "harness.mode": "poteto",
                    },
                }
            ]
            hc_sends: list[tuple[str, str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(t) for t in terminals]}))
                if cmd[:2] == ["hc", "get"]:
                    return FakeResult(0, json.dumps(_hc_get_item(terminals[0])))
                if cmd[:2] == ["hc", "send"]:
                    hc_sends.append((cmd[-2], cmd[-1]))
                    return FakeResult(0, json.dumps({"sent": True}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    matched = [
                        i
                        for i in issues.values()
                        if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                    ]
                    return FakeResult(0, json.dumps(matched))
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(1, "", "API rate limit")
                return FakeResult(1, "", f"unexpected: {cmd}")

            run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            issues[7]["labels"] = [{"name": "baton:impl"}]
            err_buf = io.StringIO()
            decisions = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=err_buf,
            )
            self.assertIn("timeline 조회 실패", err_buf.getvalue())
            self.assertEqual([d.action for d in decisions], ["resume"])
            self.assertEqual(hc_sends, [("t-7", POTETO_HUMAN_ANSWERED_MESSAGE)])

    def test_tick_poteto_agy_and_claude_launch_skip_permissions_without_settings_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agy_repo = root / "agy-repo"
            agy_repo.mkdir()
            (agy_repo / "baton.toml").write_text(
                '[lead]\nmode = "poteto"\nagent = "agy"\nmodel = "gemini-custom"\n'
                '[workspace]\nworktrees = "../agy-wt"\nherdr_space = "sp-agy"\n',
                encoding="utf-8",
            )
            claude_repo = root / "claude-repo"
            claude_repo.mkdir()
            (claude_repo / "baton.toml").write_text(
                '[lead]\nmode = "poteto"\nagent = "claude"\nmodel = "claude-custom"\n'
                '[workspace]\nworktrees = "../claude-wt"\nherdr_space = "sp-claude"\n',
                encoding="utf-8",
            )
            deprecated_repo = root / "deprecated-repo"
            deprecated_repo.mkdir()
            (deprecated_repo / "baton.toml").write_text(
                '[lead]\nmode = "poteto"\npermission_mode = "skip"\nallow = ["gh"]\n',
                encoding="utf-8",
            )
            projects = root / "projects.toml"
            projects.write_text(
                f'[[project]]\npath = "{agy_repo}"\n'
                f'[[project]]\npath = "{claude_repo}"\n'
                f'[[project]]\npath = "{deprecated_repo}"\n',
                encoding="utf-8",
            )
            state_root = root / "state_root"
            hc_runs: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": f"t-{len(hc_runs)}"}))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "spaces": [
                                    {
                                        "id": "sp1",
                                        "name": "sp-agy",
                                        "tabs": [{"id": "tb-1", "terminals": [{"terminal": "t-1"}]}],
                                    },
                                    {
                                        "id": "sp2",
                                        "name": "sp-claude",
                                        "tabs": [{"id": "tb-2", "terminals": [{"terminal": "t-2"}]}],
                                    },
                                ]
                            }
                        ),
                    )
                if cmd[:2] == ["herdr-app", "do"]:
                    return FakeResult(0, json.dumps({"ok": True}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    slug = "vally/agy-repo" if cwd == agy_repo else "vally/claude-repo"
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": slug}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    if lbl == "baton:ready":
                        return FakeResult(0, json.dumps([_make_issue(1, title="go", labels=["baton:ready"])]))
                    return FakeResult(0, "[]")
                if cmd[:3] == ["gh", "issue", "edit"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            err_buf = io.StringIO()
            decisions = run_tick(
                projects_path=projects,
                issues_root=state_root,
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=err_buf,
                tab_rename_sleep_fn=lambda _: None,
            )

            self.assertEqual([d.action for d in decisions], ["launch", "launch"])
            self.assertIn("더는 쓰지 않는 설정", err_buf.getvalue())
            self.assertEqual(len(hc_runs), 2)
            self.assertEqual(list(state_root.rglob("poteto-agy-settings.json")), [])

            bin_dir = root / "bin"
            bin_dir.mkdir()
            captured = root / "argv.json"
            for tool in ("claude", "agy"):
                fake_bin = bin_dir / tool
                fake_bin.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, sys\n"
                    f"with open({str(captured)!r}, 'w', encoding='utf-8') as f:\n"
                    "    json.dump({'bin': sys.argv[0].rsplit('/', 1)[-1], 'argv': sys.argv[1:]}, f, ensure_ascii=False)\n",
                    encoding="utf-8",
                )
                fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

            agy_wrapped = hc_runs[0][hc_runs[0].index("--") + 1 :]
            subprocess.run(agy_wrapped, env=env, check=True, capture_output=True)
            agy_exec = json.loads(captured.read_text(encoding="utf-8"))
            self.assertEqual(agy_exec["bin"], "agy")
            self.assertEqual(
                agy_exec["argv"][:-1],
                ["--model", "gemini-custom", "--mode", "auto", "--dangerously-skip-permissions", "-i"],
            )
            self.assertTrue(agy_exec["argv"][-1].startswith("/poteto-mode\n"))

            claude_wrapped = hc_runs[1][hc_runs[1].index("--") + 1 :]
            subprocess.run(claude_wrapped, env=env, check=True, capture_output=True)
            claude_exec = json.loads(captured.read_text(encoding="utf-8"))
            self.assertEqual(claude_exec["bin"], "claude")
            self.assertEqual(
                claude_exec["argv"][:-1],
                ["--model", "claude-custom", "--dangerously-skip-permissions"],
            )
            self.assertTrue(claude_exec["argv"][-1].startswith("/pstack:poteto-mode\n"))

class LeadLabelTest(IsolatedTickTestCase):
    def _launch_with_labels(self, baton_toml: str, labels: list[str]) -> tuple[list[object], list[list[str]]]:
        decisions, runs, _ = self._launch_with_prompts(baton_toml, labels)
        return decisions, runs

    def _launch_with_prompts(
        self, baton_toml: str, labels: list[str], body: str = VALID_FEATURE
    ) -> tuple[list[object], list[list[str]], list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "lead-repo"
            repo.mkdir()
            (repo / "baton.toml").write_text(baton_toml, encoding="utf-8")
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
            hc_runs: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:2] == ["hc", "run"]:
                    hc_runs.append(cmd)
                    return FakeResult(0, json.dumps({"address": "t-lead-1"}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    if "nameWithOwner" in cmd:
                        return FakeResult(0, json.dumps({"nameWithOwner": "vally/lead-repo"}))
                    return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    state = cmd[cmd.index("--state") + 1]
                    lbl = cmd[cmd.index("--label") + 1]
                    if state == "open" and lbl == "baton:ready":
                        return FakeResult(0, json.dumps([_make_issue(1, labels=labels, body=body)]))
                    return FakeResult(0, "[]")
                if cmd[:3] == ["gh", "issue", "edit"]:
                    return FakeResult(0, "")
                if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            decisions = run_tick(
                projects_path=projects,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            runs = [cmd[cmd.index("--") + 1 :] for cmd in hc_runs]
            prompts = [Path(run[5]).read_text(encoding="utf-8") for run in runs]
            return list(decisions), runs, prompts

    def test_agy_label_overrides_claude_default_with_agy_default_model(self) -> None:
        decisions, runs = self._launch_with_labels('[lead]\nmode = "poteto"\n', ["baton:ready", "lead:agy"])
        self.assertEqual([d.action for d in decisions], ["launch"])
        self.assertIn("exec agy --model", runs[0][2])
        self.assertEqual(runs[0][4], "gemini-4-neon-high")

    def test_claude_label_on_agy_repo_uses_claude_default_model(self) -> None:
        toml = '[lead]\nmode = "poteto"\nagent = "agy"\nmodel = "gemini-4-hydrogen-high"\n'
        decisions, runs = self._launch_with_labels(toml, ["baton:ready", "lead:claude"])
        self.assertEqual([d.action for d in decisions], ["launch"])
        self.assertIn("exec claude --model", runs[0][2])
        self.assertEqual(runs[0][4], "claude-opus-5-5")

    def test_label_matching_repo_agent_keeps_repo_model(self) -> None:
        toml = '[lead]\nmode = "poteto"\nagent = "agy"\nmodel = "gemini-4-hydrogen-high"\n'
        decisions, runs = self._launch_with_labels(toml, ["baton:ready", "lead:agy"])
        self.assertEqual([d.action for d in decisions], ["launch"])
        self.assertEqual(runs[0][4], "gemini-4-hydrogen-high")

    def test_no_label_uses_repo_lead(self) -> None:
        toml = '[lead]\nmode = "poteto"\nagent = "agy"\nmodel = "gemini-4-hydrogen-high"\n'
        decisions, runs = self._launch_with_labels(toml, ["baton:ready"])
        self.assertEqual([d.action for d in decisions], ["launch"])
        self.assertIn("exec agy --model", runs[0][2])
        self.assertEqual(runs[0][4], "gemini-4-hydrogen-high")

    def test_two_lead_labels_skip_without_launching(self) -> None:
        decisions, runs = self._launch_with_labels('[lead]\nmode = "poteto"\n', ["baton:ready", "lead:claude", "lead:agy"])
        self.assertEqual([d.action for d in decisions], ["skip"])
        self.assertIn("리드 라벨이 둘 이상", decisions[0].reason)
        self.assertEqual(runs, [])

    def test_issue_create_adds_lead_label(self) -> None:
        created: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:3] == ["gh", "issue", "create"]:
                created.append(cmd)
                return FakeResult(0, "https://github.com/o/r/issues/7\n")
            return FakeResult(1, "", f"unexpected: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "issue.md"
            draft.write_text(VALID_FEATURE, encoding="utf-8")
            ref, result = create_issue_from_file(GitHubClient(runner=runner), "o/r", draft, lead=["agy"])
            ref_plain, _ = create_issue_from_file(GitHubClient(runner=runner), "o/r", draft)
        self.assertTrue(result.ok)
        self.assertEqual(ref.number, 7)
        self.assertEqual(_extract_flag_values(created[0], "--label"), ["baton:ready", "lead:agy"])
        self.assertEqual(_extract_flag_values(created[1], "--label"), ["baton:ready"])


    def test_matt_label_launches_matt_flow_prompt_on_repo_agent(self) -> None:
        decisions, runs, prompts = self._launch_with_prompts('[lead]\nmode = "poteto"\n', ["baton:ready", "lead:matt"])
        self.assertEqual([d.action for d in decisions], ["launch"])
        self.assertIn("exec claude --model", runs[0][2])
        self.assertTrue(prompts[0].startswith("Matt Pocock 스킬(mattpocock-skills)로"))
        self.assertNotIn("/pstack:poteto-mode", prompts[0])
        self.assertIn("ask-matt", prompts[0])
        self.assertIn("diagnosing-bugs", prompts[0])
        self.assertIn("code-review", prompts[0])
        self.assertIn("wayfinder", prompts[0])
        self.assertIn("gh issue comment", prompts[0])

    def test_matt_and_agy_labels_combine(self) -> None:
        decisions, runs, prompts = self._launch_with_prompts('[lead]\nmode = "poteto"\n', ["baton:ready", "lead:matt", "lead:agy"])
        self.assertEqual([d.action for d in decisions], ["launch"])
        self.assertIn("exec agy --model", runs[0][2])
        self.assertEqual(runs[0][4], "gemini-4-neon-high")
        self.assertTrue(prompts[0].startswith("Matt Pocock 스킬"))

    def test_repo_matt_mode_runs_session_without_label(self) -> None:
        decisions, runs, prompts = self._launch_with_prompts('[lead]\nmode = "matt"\n', ["baton:ready"])
        self.assertEqual([d.action for d in decisions], ["launch"])
        self.assertTrue(prompts[0].startswith("Matt Pocock 스킬"))

    def test_poteto_prompt_unchanged_without_matt_label(self) -> None:
        _, _, prompts = self._launch_with_prompts('[lead]\nmode = "poteto"\n', ["baton:ready"])
        self.assertTrue(prompts[0].startswith("/pstack:poteto-mode\n"))
        self.assertNotIn("diagnosing-bugs", prompts[0])

    def test_issue_create_combines_matt_and_agent_and_rejects_two_agents(self) -> None:
        created: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:3] == ["gh", "issue", "create"]:
                created.append(cmd)
                return FakeResult(0, "https://github.com/o/r/issues/8\n")
            return FakeResult(1, "", f"unexpected: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "issue.md"
            draft.write_text(VALID_FEATURE, encoding="utf-8")
            _, ok = create_issue_from_file(GitHubClient(runner=runner), "o/r", draft, lead=["matt", "agy"])
            _, bad = create_issue_from_file(GitHubClient(runner=runner), "o/r", draft, lead=["claude", "agy"])
        self.assertTrue(ok.ok)
        self.assertEqual(_extract_flag_values(created[0], "--label"), ["baton:ready", "lead:matt", "lead:agy"])
        self.assertFalse(bad.ok)
        self.assertIn("리드 라벨이 둘 이상", bad.errors[0])
        self.assertEqual(len(created), 1)

    def test_plain_label_launches_plain_prompt_for_chore(self) -> None:
        decisions, runs, prompts = self._launch_with_prompts(
            '[lead]\nmode = "poteto"\n', ["baton:ready", "lead:plain"], body=VALID_CHORE
        )
        self.assertEqual([d.action for d in decisions], ["launch"])
        self.assertIn("exec claude --model", runs[0][2])
        self.assertTrue(prompts[0].startswith("이 이슈를 끝까지 처리한다."))
        self.assertNotIn("/pstack:poteto-mode", prompts[0])
        self.assertNotIn("Matt Pocock", prompts[0])
        self.assertIn("수락 기준의 증거를 확인하면 PR을 올리고 바로", prompts[0])
        self.assertNotIn("독립 검증·리뷰", prompts[0])
        self.assertIn("gh issue comment", prompts[0])

    def test_plain_label_launches_any_kind_and_size(self) -> None:
        bug = VALID_FEATURE.replace("## 종류\nfeature", "## 종류\nbug").replace("## 재현\n", "## 재현\n재현 불필요: 시험용 이슈\n")
        large = VALID_FEATURE.replace("## 크기\nS", "## 크기\nL")
        self.assertIn("## 크기\nL", large)
        for body in (bug, large):
            with self.subTest(body=body):
                decisions, runs, prompts = self._launch_with_prompts(
                    '[lead]\nmode = "poteto"\n', ["baton:ready", "lead:plain"], body=body
                )
                self.assertEqual([d.action for d in decisions], ["launch"])
                self.assertEqual(len(runs), 1)
                self.assertTrue(prompts[0].startswith("이 이슈를 끝까지 처리한다."))

    def test_matt_and_plain_labels_skip_without_launching(self) -> None:
        decisions, runs, _ = self._launch_with_prompts(
            '[lead]\nmode = "poteto"\n', ["baton:ready", "lead:matt", "lead:plain"], body=VALID_CHORE
        )
        self.assertEqual([d.action for d in decisions], ["skip"])
        self.assertIn("흐름 라벨이 둘 이상", decisions[0].reason)
        self.assertEqual(runs, [])

    def test_issue_create_plain_accepts_any_kind(self) -> None:
        created: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:3] == ["gh", "issue", "create"]:
                created.append(cmd)
                return FakeResult(0, "https://github.com/o/r/issues/10\n")
            return FakeResult(1, "", f"unexpected: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            chore = Path(tmp) / "chore.md"
            chore.write_text(VALID_CHORE, encoding="utf-8")
            feature = Path(tmp) / "feature.md"
            feature.write_text(VALID_FEATURE, encoding="utf-8")
            _, ok = create_issue_from_file(GitHubClient(runner=runner), "o/r", chore, lead=["plain", "claude"])
            _, other = create_issue_from_file(GitHubClient(runner=runner), "o/r", feature, lead=["plain"])
        self.assertTrue(ok.ok)
        self.assertEqual(_extract_flag_values(created[0], "--label"), ["baton:ready", "lead:plain", "lead:claude"])
        self.assertTrue(other.ok)
        self.assertEqual(_extract_flag_values(created[1], "--label"), ["baton:ready", "lead:plain"])

    def test_issue_create_hold_uses_followup_instead_of_ready(self) -> None:
        created: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:3] == ["gh", "issue", "create"]:
                created.append(cmd)
                return FakeResult(0, "https://github.com/o/r/issues/9\n")
            return FakeResult(1, "", f"unexpected: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "issue.md"
            draft.write_text(VALID_FEATURE, encoding="utf-8")
            _, result = create_issue_from_file(GitHubClient(runner=runner), "o/r", draft, lead=["matt"], hold=True)
        self.assertTrue(result.ok)
        self.assertEqual(_extract_flag_values(created[0], "--label"), ["baton:followup", "lead:matt"])

    def test_poteto_rules_tell_session_to_file_followups_from_this_issue(self) -> None:
        issue = Issue(number=5, title="t", body=VALID_FEATURE, author="o", labels=["baton:ready"], state="OPEN", url="")
        prompt = build_poteto_prompt(repo_slug="o/r", issue=issue)
        baton_bin = str(baton_tick.BATON_ROOT / "bin" / "baton")
        self.assertIn(f"{baton_bin} issue create --repo o/r --file <파일> --from 5로 올리면 바로 실행된다", prompt)
        self.assertIn("--hold를 붙여 보류로 올린다", prompt)
        self.assertIn("정책·제품 결정이 필요한 일은 보류하지 않는다", prompt)
        self.assertIn("후속 이슈에서 대신 정한 정책·제품 결정", prompt)
        self.assertIn("같은 원인이 있는 곳을 저장소 전체에서 찾아", prompt)
        self.assertIn("같은 원인을 위치별 후속 이슈로 나누지 않는다", prompt)
        self.assertIn("코드와 시험으로 확인할 수 있는 일은 할 가치가 불확실해도 보류하지 않는다", prompt)
        self.assertNotIn("{baton}", prompt)


    def test_status_lists_followups_waiting_for_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            projects = root / "projects.toml"
            projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd[:2] == ["hc", "ls"]:
                    return FakeResult(0, json.dumps({"terminals": []}))
                if cmd[:3] == ["gh", "repo", "view"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "o/r"}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    lbl = cmd[cmd.index("--label") + 1]
                    if lbl == "baton:followup":
                        return FakeResult(0, json.dumps([
                            _make_issue(7, title="후속 대기", labels=["baton:followup"]),
                            _make_issue(8, title="후속 실행 중", labels=["baton:followup", "baton:impl"]),
                        ]))
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            out = io.StringIO()
            rows = collect_status(
                projects_path=projects,
                issues_root=root / "state_root",
                gh=GitHubClient(runner=runner),
                hc=HcClient(runner=runner),
                out=out,
            )
        text = out.getvalue()
        self.assertEqual(rows, [])
        self.assertIn("진행 중인 티켓이 없습니다.", text)
        self.assertIn("기다리는 후속 이슈", text)
        self.assertIn("o/r#7", text)
        self.assertNotIn("o/r#8", text)

    def test_poteto_rules_tell_session_to_close_issue_after_merge(self) -> None:
        issue = Issue(number=5, title="t", body=VALID_FEATURE, author="o", labels=["baton:ready"], state="OPEN", url="")
        self.assertIn("gh issue close 5 -R o/r", build_poteto_prompt(repo_slug="o/r", issue=issue))


    def test_issue_template_fails_lint_until_placeholders_are_filled(self) -> None:
        from baton.issue import REQUIRED_SECTIONS, lint_issue, render_issue_template

        template = render_issue_template()
        for name in (*REQUIRED_SECTIONS, "재현", "아는 정보와 제약"):
            self.assertIn(f"## {name}\n", template)
        errors = lint_issue(template).errors
        self.assertTrue(any("'종류'" in e for e in errors))
        self.assertTrue(any("'크기'" in e for e in errors))
        filled = (
            template.replace("bug | feature | chore", "bug")
            .replace("S | M | L", "S")
        )
        self.assertIn("'## 재현' 절이 비어 있으면 안 됩니다", lint_issue(filled).errors[0])
        self.assertTrue(lint_issue(filled.replace(baton_issue_mod.REPRO_PLACEHOLDER, "재현 전: 코드 추적")).ok)

    def test_cli_issue_template_prints_template(self) -> None:
        from baton.issue import render_issue_template

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli_main(["issue", "template"]), 0)
        self.assertEqual(out.getvalue(), render_issue_template())

    def test_poteto_rules_point_followups_at_issue_template(self) -> None:
        issue = Issue(number=5, title="t", body=VALID_FEATURE, author="o", labels=["baton:ready"], state="OPEN", url="")
        baton_bin = str(baton_tick.BATON_ROOT / "bin" / "baton")
        self.assertIn(f"{baton_bin} issue template", build_poteto_prompt(repo_slug="o/r", issue=issue))


class PlaybookRulesTest(unittest.TestCase):
    def _issue(self) -> Issue:
        return Issue(number=7, title="t", body="b", author="o", labels=["baton:ready"], state="OPEN", url="")

    def test_poteto_prompt_carries_playbook_rules(self) -> None:
        prompt = build_poteto_prompt(repo_slug="o/r", issue=self._issue())
        self.assertIn("플레이북 규칙:", prompt)
        self.assertIn("크기가 작다는 것", prompt)

    def test_matt_and_plain_prompts_leave_out_playbook_rules(self) -> None:
        for mode in ("matt", "plain"):
            self.assertNotIn("플레이북 규칙:", build_poteto_prompt(repo_slug="o/r", issue=self._issue(), mode=mode))

    def test_plain_prompt_asks_for_review_only_when_large(self) -> None:
        def prompt(size: str) -> str:
            body = VALID_FEATURE.replace("## 크기\nS", f"## 크기\n{size}")
            return build_poteto_prompt(repo_slug="o/r", issue=replace(self._issue(), body=body), mode="plain")

        for size in ("S", "M"):
            self.assertNotIn("독립 리뷰", prompt(size))
        self.assertIn("독립 리뷰가 끝나면", prompt("L"))
        self.assertIn("크기 L 규칙:", prompt("L"))


if __name__ == "__main__":
    unittest.main()


class TicketSpaceTest(IsolatedTickTestCase):
    def _run_ticket_space_tick(
        self, existing_spaces: list[dict[str, object]]
    ) -> tuple[list[list[str]], list[dict[str, object]], list[dict[str, object]], list[dict[str, object]], Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "baton-sandbox"
        repo.mkdir()
        (repo / "baton.toml").write_text(
            '[lead]\nmode = "poteto"\nmodel = "claude-opus-5-5"\n'
            '[workspace]\nworktrees = "../wt"\nticket_space = "vally #{number} {title}"\n',
            encoding="utf-8",
        )
        projects = root / "projects.toml"
        projects.write_text(f'[[project]]\npath = "{repo}"\n', encoding="utf-8")
        issues = [_make_issue(7, title="e2e: win-ranking 폭 시험들이 열 배치가 폭에 맞춰지기 전에", labels=["baton:ready"])]
        spaces = [dict(s) for s in existing_spaces]
        hc_runs: list[list[str]] = []
        space_news: list[dict[str, object]] = []
        tab_renames: list[dict[str, object]] = []
        tab_closes: list[dict[str, object]] = []

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:2] == ["hc", "ls"]:
                return FakeResult(0, json.dumps({"terminals": []}))
            if cmd[:2] == ["hc", "get"]:
                return FakeResult(3, "", "not_found")
            if cmd[:2] == ["hc", "run"]:
                hc_runs.append(cmd)
                space_label = next(v for v in _extract_flag_values(cmd, "--label") if v.startswith("herdr.space="))
                target = space_label.split("=", 1)[1]
                for space in spaces:
                    if space["id"] == target:
                        space["tabs"] = [*space["tabs"], {"id": "tb-lead", "terminals": [{"terminal": "t-lead"}]}]  # type: ignore[misc]
                return FakeResult(0, json.dumps({"address": "t-lead"}))
            if cmd[:2] == ["herdr-app", "ls"]:
                return FakeResult(0, json.dumps({"spaces": spaces}))
            if cmd[:3] == ["herdr-app", "do", "space.new"]:
                payload = json.loads(cmd[3])
                space_news.append(payload)
                spaces.append(
                    {
                        "id": "sp-new",
                        "name": payload["name"],
                        "tabs": [{"id": "tb-placeholder", "name": "1", "terminals": [{"terminal": "t-shell"}]}],
                    }
                )
                return FakeResult(0, json.dumps({"space": "sp-new", "tab": "tb-placeholder", "terminal": "t-shell"}))
            if cmd[:3] == ["herdr-app", "do", "tab.rename"]:
                tab_renames.append(json.loads(cmd[3]))
                return FakeResult(0, json.dumps({"ok": True}))
            if cmd[:3] == ["herdr-app", "do", "tab.close"]:
                tab_closes.append(json.loads(cmd[3]))
                return FakeResult(0, json.dumps({"ok": True}))
            if cmd[:3] == ["gh", "repo", "view"]:
                if "nameWithOwner" in cmd:
                    return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
                return FakeResult(0, json.dumps({"owner": {"login": "vally"}}))
            if cmd[:3] == ["gh", "issue", "list"]:
                state = cmd[cmd.index("--state") + 1]
                lbl = cmd[cmd.index("--label") + 1]
                matched = [
                    i
                    for i in issues
                    if str(i["state"]).lower() == state and any(x["name"] == lbl for x in i["labels"])  # type: ignore[attr-defined]
                ]
                return FakeResult(0, json.dumps(matched))
            if cmd[:3] == ["gh", "issue", "edit"]:
                return FakeResult(0, "")
            if cmd[:2] == ["gh", "api"] and any("/timeline" in tok for tok in cmd):
                return FakeResult(0, "[]")
            return FakeResult(1, "", f"unexpected: {cmd}")

        decisions = run_tick(
            dry_run=False,
            projects_path=projects,
            issues_root=root / "state_root",
            gh=GitHubClient(runner=runner),
            hc=HcClient(runner=runner),
            out=io.StringIO(),
            err=io.StringIO(),
            tab_rename_sleep_fn=lambda _: None,
        )
        self.assertEqual([(d.issue_number, d.action) for d in decisions], [(7, "launch")])
        return hc_runs, space_news, tab_renames, tab_closes, repo

    def test_tick_makes_a_space_per_ticket_and_closes_its_empty_first_tab(self) -> None:
        hc_runs, space_news, tab_renames, tab_closes, repo = self._run_ticket_space_tick([])
        self.assertEqual(
            space_news,
            [{"name": "vally #7 e2e: win-ranking 폭…", "folder": str(repo), "focus": False}],
        )
        self.assertIn("herdr.space=sp-new", _extract_flag_values(hc_runs[0], "--label"))
        self.assertEqual(tab_renames, [{"id": "tb-lead", "name": "e2e: win-ranking 폭…"}], "티켓 space의 리드 탭 이름은 20자 이내 제목")
        self.assertEqual(tab_closes, [{"id": "tb-placeholder", "confirmed": True}])

    def test_tick_reuses_the_ticket_space_found_by_number_even_after_a_title_change(self) -> None:
        hc_runs, space_news, tab_renames, tab_closes, _ = self._run_ticket_space_tick(
            [
                {"id": "sp-70", "name": "vally #70 다른 티켓", "tabs": []},
                {"id": "sp-7", "name": "vally #7 옛 제목", "tabs": []},
            ]
        )
        self.assertEqual(space_news, [])
        self.assertIn("herdr.space=sp-7", _extract_flag_values(hc_runs[0], "--label"))
        self.assertEqual(tab_renames, [{"id": "tb-lead", "name": "e2e: win-ranking 폭…"}])
        self.assertEqual(tab_closes, [])

    def test_ticket_space_name_cuts_long_titles_at_a_word(self) -> None:
        name = baton_tick.ticket_space_name
        self.assertEqual(name("vally #{number} {title}", 1820, "dev.py가 띄운 sccache 데몬이 TMPDIR을 붙잡는다"), "vally #1820 dev.py가 띄운 sccache…")
        self.assertEqual(name("#{number} {title}", 5, "짧은 제목"), "#5 짧은 제목")
        self.assertEqual(name("vally #{number}", 5, "제목은 안 씀"), "vally #5")
        self.assertEqual(name("{number} {title}", 9, "가" * 30), f"9 {'가' * 20}…")

    def test_worker_tabs_drop_the_issue_number_inside_a_ticket_space(self) -> None:
        def tab_names(ticket_space: str | None) -> list[str | None]:
            lead = SimpleNamespace(issue_number=9, repo_cfg=RepoConfig(root=Path("/r"), ticket_space=ticket_space))
            return [
                baton_lead.TicketLead._worker_tab_name(lead, "implementer"),  # type: ignore[arg-type]
                baton_lead.TicketLead._worker_tab_name(lead, "reviewer"),  # type: ignore[arg-type]
                baton_lead.TicketLead._worker_tab_name(lead, "implementer", action_kind="update_base"),  # type: ignore[arg-type]
                baton_lead.TicketLead._worker_tab_name(lead, "verify"),  # type: ignore[arg-type]
            ]

        self.assertEqual(tab_names("vally #{number} {title}"), ["구현", "리뷰", "고치기", None])
        self.assertEqual(tab_names(None), ["#9 구현", "#9 리뷰", "#9 고치기", None])

    def test_ticket_space_template_is_validated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for bad in ("vally {title}", "{title} #{number}", "#{number} {foo}", "#{number} {"):
                (repo / "baton.toml").write_text(
                    f'[workspace]\nworktrees = "../wt"\nticket_space = "{bad}"\n', encoding="utf-8"
                )
                with self.subTest(template=bad), self.assertRaises(ConfigError):
                    baton_config.load_repo_config(repo)
            (repo / "baton.toml").write_text(
                '[workspace]\nworktrees = "../wt"\nticket_space = "vally #{number} {title}"\n', encoding="utf-8"
            )
            self.assertEqual(baton_config.load_repo_config(repo).ticket_space, "vally #{number} {title}")

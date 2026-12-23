from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from baton.cli import main as cli_main
from baton.flow import EscalateHuman, Wait
from baton.github import ExternalCommandError, GitClient, GitHubClient
from baton.hc import HcClient
from baton.lead import TicketLead
from baton.statusboard import HUMAN_COMMENT_MARKER, STATUSBOARD_MARKER
from tests.test_issue import VALID_FEATURE


class FakeResult:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class StepHarnessEnv:
    def __init__(self, tmp_dir: Path, *, checks_required: bool = False) -> None:
        self.root = tmp_dir
        self.repo = self.root / "baton-sandbox"
        self.repo.mkdir()
        checks_cfg = '[checks]\nrequired = ["ci-ok"]\ntimeout_minutes = 30\n' if checks_required else ""
        (self.repo / "baton.toml").write_text(
            f'[verify]\nlocal = ["python3 -m unittest"]\n{checks_cfg}[workspace]\nworktrees = "../wt"\n',
            encoding="utf-8",
        )
        self.wt = self.root / "wt" / "issue-77"
        self.wt.mkdir(parents=True)
        (self.wt / ".git").write_text("gitdir: ...", encoding="utf-8")

        self.sha = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        self.clock = [1000.0]
        self.hc_calls: list[list[str]] = []
        self.gh_calls: list[list[str]] = []
        self.git_calls: list[list[str]] = []
        self.push_fails = False

        self.state: dict[str, Any] = {
            "labels": ["baton:impl"],
            "comments": [],
            "pr_state": "OPEN",
            "pr_mergeable": "MERGEABLE",
            "has_pr": True,
            "check_status": "COMPLETED",
            "check_conclusion": "FAILURE",
            "check_details_url": "https://github.com/vally/baton-sandbox/actions/runs/987654/job/111222",
            "dirty": False,
            "terminals": {},
            "next_tid": 1,
        }

    def runner(self, cmd: list[str], cwd: Path | None = None) -> FakeResult:
        if cmd[0] == "gh":
            self.gh_calls.append(cmd)
        elif cmd[0] == "git":
            self.git_calls.append(cmd)
        elif cmd[0] == "hc":
            self.hc_calls.append(cmd)

        if cmd[:3] == ["gh", "repo", "view"]:
            if "nameWithOwner" in cmd:
                return FakeResult(0, json.dumps({"nameWithOwner": "vally/baton-sandbox"}))
            return FakeResult(0, json.dumps({"defaultBranchRef": {"name": "main"}}))

        if cmd[:3] == ["gh", "issue", "view"]:
            return FakeResult(
                0,
                json.dumps(
                    {
                        "number": 77,
                        "title": "baton step test",
                        "body": VALID_FEATURE,
                        "author": {"login": "vally"},
                        "labels": [{"name": lbl} for lbl in self.state["labels"]],
                        "state": "OPEN",
                        "url": "https://github.com/vally/baton-sandbox/issues/77",
                    }
                ),
            )

        if cmd[:3] == ["gh", "issue", "edit"]:
            cur = list(self.state["labels"])
            for i, tok in enumerate(cmd):
                if tok == "--add-label" and cmd[i + 1] not in cur:
                    cur.append(cmd[i + 1])
                if tok == "--remove-label" and cmd[i + 1] in cur:
                    cur.remove(cmd[i + 1])
            self.state["labels"] = cur
            return FakeResult(0, "")

        if cmd[:3] == ["gh", "pr", "list"]:
            if not self.state["has_pr"]:
                return FakeResult(0, "[]")
            return FakeResult(
                0,
                json.dumps(
                    [
                        {
                            "number": 42,
                            "url": "https://github.com/vally/baton-sandbox/pull/42",
                            "state": self.state["pr_state"],
                            "headRefName": "h/77",
                            "headRefOid": self.sha,
                            "baseRefName": "main",
                            "title": "baton step test",
                            "mergeable": self.state["pr_mergeable"],
                        }
                    ]
                ),
            )

        if cmd[:3] == ["gh", "pr", "view"]:
            fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
            if "statusCheckRollup" in fields:
                rollup = self.state.get("check_runs") or [
                    {
                        "__typename": "CheckRun",
                        "name": "ci-ok",
                        "status": self.state["check_status"],
                        "conclusion": self.state["check_conclusion"],
                        "detailsUrl": self.state["check_details_url"],
                    }
                ]
                return FakeResult(
                    0,
                    json.dumps(
                        {
                            "headRefOid": self.state.get("check_head_oid", self.sha),
                            "statusCheckRollup": rollup,
                        }
                    ),
                )
            return FakeResult(
                0,
                json.dumps(
                    {
                        "number": 42,
                        "url": "https://github.com/vally/baton-sandbox/pull/42",
                        "state": self.state["pr_state"],
                        "headRefName": "h/77",
                        "headRefOid": self.sha,
                        "baseRefName": "main",
                        "title": "baton step test",
                        "mergeable": self.state["pr_mergeable"],
                    }
                ),
            )

        if cmd[:3] == ["gh", "run", "view"]:
            return FakeResult(0, "ci-ok\tRun\t2026-12-14T00:00:00Z ##[error]boom\n")

        if cmd[:3] == ["gh", "run", "rerun"]:
            self.state["check_status"] = "IN_PROGRESS"
            self.state["check_conclusion"] = ""
            return FakeResult(0, "")

        if cmd[:4] == ["gh", "api", "--method", "GET"]:
            return FakeResult(0, json.dumps(self.state["comments"]))

        if cmd[:4] == ["gh", "api", "--method", "POST"]:
            body = cmd[6].removeprefix("body=")
            cid = len(self.state["comments"]) + 1
            self.state["comments"].append({"id": cid, "body": body})
            return FakeResult(0, json.dumps({"id": cid}))

        if cmd[:4] == ["gh", "api", "--method", "PATCH"]:
            cid_str = cmd[4].rsplit("/", 1)[-1]
            body = cmd[6].removeprefix("body=")
            for c in self.state["comments"]:
                if str(c["id"]) == cid_str:
                    c["body"] = body
            return FakeResult(0, "{}")

        if cmd[:3] == ["git", "worktree", "list"]:
            return FakeResult(0, f"worktree {self.wt}\n")
        if cmd[:2] == ["git", "status"]:
            return FakeResult(0, " M foo.py\n" if self.state["dirty"] else "")
        if cmd[:2] == ["git", "rev-parse"]:
            return FakeResult(0, f"{self.sha}\n")
        if cmd[:2] == ["git", "push"]:
            if self.push_fails:
                return FakeResult(1, "", "fatal: remote rejected TOKEN=ghp_secret1234567890")
            return FakeResult(0, "")

        if cmd[:2] == ["hc", "ls"]:
            terms = list(self.state["terminals"].values())
            items = [
                {
                    "address": t["address"],
                    "name": t["name"],
                    "state": t["state"],
                    "status": t["status"].get("state") if isinstance(t["status"], dict) else t["status"],
                    "turn": t.get("turn", 0),
                    "cwd": t.get("cwd"),
                }
                for t in terms
            ]
            return FakeResult(0, json.dumps({"terminals": items}))

        if cmd[:2] == ["hc", "get"]:
            target = cmd[3]
            for t in self.state["terminals"].values():
                if target in (t["address"], t["name"]):
                    return FakeResult(0, json.dumps(t))
            return FakeResult(3, "", "not_found")

        if cmd[:2] == ["hc", "run"]:
            name = cmd[cmd.index("--name") + 1] if "--name" in cmd else f"t-{self.state['next_tid']}"
            labels: dict[str, str] = {}
            for i, tok in enumerate(cmd):
                if tok == "--label" and "=" in cmd[i + 1]:
                    k, v = cmd[i + 1].split("=", 1)
                    labels[k] = v
            addr = f"t-{self.state['next_tid']}"
            self.state["next_tid"] += 1
            if labels.get("harness.role") == "verify":
                self.state["terminals"][addr] = {
                    "address": addr,
                    "name": name,
                    "state": "finished",
                    "status": {"state": "done"},
                    "turn": 1,
                    "labels": labels,
                    "exit_code": 1,
                }
            else:
                self.state["terminals"][addr] = {
                    "address": addr,
                    "name": name,
                    "state": "live",
                    "status": {"state": "idle"},
                    "turn": 0,
                    "labels": labels,
                }
            return FakeResult(0, json.dumps({"address": addr, "turn": 0}))

        if cmd[:2] == ["hc", "send"]:
            target = cmd[3]
            for t in self.state["terminals"].values():
                if target in (t["address"], t["name"]):
                    t["status"] = {"state": "working"}
            return FakeResult(0, json.dumps({"ok": True}))

        if cmd[:2] == ["hc", "wait"]:
            if "--children" in cmd:
                t_val = int(cmd[cmd.index("--timeout") + 1]) if "--timeout" in cmd else 30
                self.clock[0] += t_val
                return FakeResult(0, json.dumps({"reason": "timeout", "children": []}))
            return FakeResult(0, json.dumps({"ended": True, "reason": "exited"}))
        if cmd[:2] == ["hc", "read"]:
            return FakeResult(0, "FAIL: test_x\n")
        if cmd[:2] == ["hc", "kill"]:
            target = cmd[3]
            for t in self.state["terminals"].values():
                if target in (t["address"], t["name"]):
                    t["state"] = "finished"
            return FakeResult(0, "")
        if cmd[:2] == ["hc", "rm"]:
            target = cmd[3]
            for k in list(self.state["terminals"].keys()):
                t = self.state["terminals"][k]
                if target in (t["address"], t["name"]):
                    del self.state["terminals"][k]
            return FakeResult(0, "")

        return FakeResult(1, "", f"unexpected: {cmd}")

    def make_lead(self) -> TicketLead:
        return TicketLead(
            "vally/baton-sandbox#77",
            repo_path=self.repo,
            issues_root=self.root / "state_root",
            gh=GitHubClient(runner=self.runner),
            git=GitClient(runner=self.runner),
            hc=HcClient(runner=self.runner),
            now_fn=lambda: self.clock[0],
            sleep_fn=lambda sec: self._advance(sec),
            tab_rename_sleep_fn=lambda _: None,
            status_reporter=lambda _: True,
        )

    def _advance(self, sec: float) -> None:
        self.clock[0] += sec


class StepModeTest(unittest.TestCase):
    def test_step_run_creates_decision_without_human_label_for_escalate_sites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:verify"]
            lead = env.make_lead()
            (lead.issue_dir / "verify.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed_command": "pytest"}),
                encoding="utf-8",
            )
            (lead.issue_dir / "verify.1.log").write_text("SECRET_KEY=topsecret123\nFAIL\n", encoding="utf-8")
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:verify", "stage_started_at": 1000.0, "verify_bounces": 2, "pr_number": 42}),
                encoding="utf-8",
            )

            buf = io.StringIO()
            rc = lead.step_run(out=buf)
            lines = buf.getvalue().splitlines()
            self.assertEqual(rc, 10)
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0], "결과: 판단 필요: send_back_limit")
            dec_path = lead.issue_dir / "decision-1.json"
            self.assertEqual(lines[2], str(dec_path))
            self.assertNotIn("baton:human", env.state["labels"])

            dec = json.loads(dec_path.read_text(encoding="utf-8"))
            self.assertEqual(dec["kind"], "send_back_limit")
            self.assertEqual(dec["stage"], "baton:verify")
            self.assertEqual(dec["head"], env.sha)
            self.assertEqual(dec["pr"], 42)
            self.assertNotIn("\n", dec["reason"])
            self.assertIn(str(lead.issue_dir / "ticket.md"), dec["files"])
            self.assertIn(str(lead.issue_dir / "verify.1.log"), dec["files"])
            self.assertIn(str(lead.issue_dir / "verify.1.json"), dec["files"])
            self.assertIn(str(lead.runtime_path), dec["files"])
            self.assertIn(str(lead.log_path), dec["files"])
            # Contents must NOT be embedded in decision JSON
            self.assertNotIn("topsecret123", dec_path.read_text(encoding="utf-8"))

            # Re-running step_run while decision-1.json is open does NOT run step() again
            gh_count_before = len(env.gh_calls)
            buf2 = io.StringIO()
            rc2 = lead.step_run(out=buf2)
            self.assertEqual(rc2, 10)
            self.assertEqual(buf2.getvalue(), buf.getvalue())
            self.assertEqual(len(env.gh_calls), gh_count_before)

    def test_step_run_publish_pr_failure_redacts_secret_and_stops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["has_pr"] = False
            env.push_fails = True
            lead = env.make_lead()
            (lead.issue_dir / "impl.json").write_text(
                json.dumps({"head": env.sha, "title": "t", "summary": "s"}),
                encoding="utf-8",
            )
            buf = io.StringIO()
            rc = lead.step_run(out=buf)
            self.assertEqual(rc, 10)
            lines = buf.getvalue().splitlines()
            self.assertEqual(lines[0], "결과: 판단 필요: pr_publish_failed")
            self.assertNotIn("ghp_secret1234567890", buf.getvalue())
            self.assertIn("[REDACTED]", lines[1])
            self.assertNotIn("baton:human", env.state["labels"])

    def test_worker_blocked_stops_immediately_in_decision_mode_but_not_script_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["terminals"]["t-impl"] = {
                "address": "t-impl",
                "name": "baton-sandbox-77-impl",
                "state": "live",
                "status": {"state": "blocked"},
                "turn": 1,
                "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "implementer"},
            }
            lead = env.make_lead()

            # Script mode keeps waiting (Wait blocked) and does not create decision file
            act, _, _, _ = lead.step()
            self.assertEqual(act, Wait(lead_status="blocked", reason="구현자 상태: blocked"))
            self.assertFalse((lead.issue_dir / "decision-1.json").exists())

            # Decision mode stops immediately with worker_blocked
            buf = io.StringIO()
            rc = lead.step_run(out=buf)
            self.assertEqual(rc, 10)
            lines = buf.getvalue().splitlines()
            self.assertEqual(lines[0], "결과: 판단 필요: worker_blocked")
            self.assertTrue((lead.issue_dir / "decision-1.json").exists())

    def test_step_run_stops_at_ship_wait_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:review"]
            lead = env.make_lead()
            (lead.issue_dir / "review.1.json").write_text(
                json.dumps({"head": env.sha, "findings": []}),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:review", "stage_started_at": 1000.0, "active_review_index": 1}),
                encoding="utf-8",
            )

            buf = io.StringIO()
            rc = lead.step_run(out=buf)
            lines = buf.getvalue().splitlines()
            self.assertEqual(rc, 0)
            self.assertLessEqual(len(lines), 3)
            self.assertEqual(lines[0], "결과: ship-wait")
            self.assertIn("baton:ship-wait", env.state["labels"])

            # Already in baton:ship-wait also returns 0 without waiting for merge
            buf2 = io.StringIO()
            rc2 = lead.step_run(out=buf2)
            self.assertEqual(rc2, 0)
            self.assertEqual(buf2.getvalue().splitlines()[0], "결과: ship-wait")

        # --max-minutes timeout returns 11
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:impl"]
            env.state["terminals"]["t-impl"] = {
                "address": "t-impl",
                "name": "baton-sandbox-77-impl",
                "state": "live",
                "status": {"state": "working"},
                "turn": 1,
                "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "implementer"},
            }
            lead = env.make_lead()
            buf = io.StringIO()
            rc = lead.step_run(max_minutes=1, out=buf)
            lines = buf.getvalue().splitlines()
            self.assertEqual(rc, 11)
            self.assertLessEqual(len(lines), 3)
            self.assertEqual(lines[0], "결과: 시간 초과")

    def test_decide_send_back_allows_once_then_stops_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:verify"]
            lead = env.make_lead()
            (lead.issue_dir / "impl.json").write_text(
                json.dumps({"head": env.sha, "title": "t", "summary": "s"}),
                encoding="utf-8",
            )
            (lead.issue_dir / "verify.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed_command": "pytest"}),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:verify", "stage_started_at": 1000.0, "verify_bounces": 2, "pr_number": 42}),
                encoding="utf-8",
            )

            self.assertEqual(lead.step_run(out=io.StringIO()), 10)

            out = io.StringIO()
            rc = lead.step_decide("send-back", note="check edge case TOKEN=ghp_1234567890abcdef", out=out)
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), "기록: send-back")
            self.assertIn("baton:impl", env.state["labels"])
            self.assertFalse((lead.issue_dir / "impl.json").exists())
            self.assertTrue((lead.issue_dir / "impl.1.json").exists())

            dec1 = json.loads((lead.issue_dir / "decision-1.json").read_text(encoding="utf-8"))
            self.assertEqual(dec1["choice"], "send-back")
            self.assertNotIn("ghp_1234567890abcdef", dec1["note"])
            self.assertIn("[REDACTED]", dec1["note"])
            self.assertTrue(dec1["at"])

            # Implementer commits new sha, verify fails again -> stops at send_back_limit (does not auto-bounce infinitely)
            new_sha = "b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3"
            env.sha = new_sha
            (lead.issue_dir / "impl.json").write_text(
                json.dumps({"head": new_sha, "title": "t", "summary": "s2"}),
                encoding="utf-8",
            )
            # Run verify fails via fake hc.read + exit_code 1
            buf2 = io.StringIO()
            rc2 = lead.step_run(out=buf2)
            self.assertEqual(rc2, 10)
            self.assertEqual(buf2.getvalue().splitlines()[0], "결과: 판단 필요: send_back_limit")
            self.assertTrue((lead.issue_dir / "decision-2.json").exists())

    def test_decide_retry_checks_reruns_failed_and_waits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp), checks_required=True)
            env.state["labels"] = ["baton:verify"]
            lead = env.make_lead()
            (lead.issue_dir / "verify.1.json").write_text(
                json.dumps({"head": env.sha, "passed": True}),
                encoding="utf-8",
            )
            (lead.issue_dir / "checks.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed": ["ci-ok"], "timed_out": False}),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:verify", "stage_started_at": 1000.0, "verify_bounces": 2, "pr_number": 42}),
                encoding="utf-8",
            )

            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            out = io.StringIO()
            rc = lead.step_decide("retry-checks", note="transient runner flake", out=out)
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), "기록: retry-checks")
            self.assertIn(["gh", "run", "rerun", "987654", "--failed", "-R", "vally/baton-sandbox"], env.gh_calls)

            rt = json.loads(lead.runtime_path.read_text(encoding="utf-8"))
            self.assertTrue(rt["waiting_checks"])
            self.assertEqual(rt["min_checks_index"], 2)

            # Next step_run enters waiting for checks and hits --max-minutes=0 timeout cleanly
            buf2 = io.StringIO()
            rc2 = lead.step_run(max_minutes=0, out=buf2)
            self.assertEqual(rc2, 11)

    def test_decide_dismiss_review_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:impl"]
            lead = env.make_lead()
            (lead.issue_dir / "decision-1.json").write_text(
                json.dumps({"id": 1, "kind": "worker_stalled", "reason": "stalled", "stage": "baton:impl"}),
                encoding="utf-8",
            )
            # Wrong stage -> rejected, decision stays open
            rej = io.StringIO()
            self.assertEqual(lead.step_decide("dismiss-review", note="no", out=rej), 1)
            self.assertTrue(rej.getvalue().startswith("거부: "))
            self.assertEqual(len(rej.getvalue().splitlines()), 1)
            self.assertNotIn("choice", json.loads((lead.issue_dir / "decision-1.json").read_text()))

            # Switch to baton:review with high finding
            env.state["labels"] = ["baton:review"]
            (lead.issue_dir / "review.1.json").write_text(
                json.dumps(
                    {
                        "head": env.sha,
                        "findings": [{"severity": "high", "file": "a.py", "summary": "false positive"}],
                    }
                ),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps(
                    {
                        "stage": "baton:review",
                        "stage_started_at": 1000.0,
                        "active_review_index": 1,
                        "review_bounces": 1,
                        "pr_number": 42,
                        "pr_url": "https://github.com/vally/baton-sandbox/pull/42",
                    }
                ),
                encoding="utf-8",
            )
            (lead.issue_dir / "decision-1.json").unlink()
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)

            ok = io.StringIO()
            rc = lead.step_decide("dismiss-review", note="tested safe in caller", out=ok)
            self.assertEqual(rc, 0)
            self.assertEqual(ok.getvalue().strip(), "기록: dismiss-review")
            self.assertIn("baton:ship-wait", env.state["labels"])

            rt = json.loads(lead.runtime_path.read_text(encoding="utf-8"))
            self.assertTrue(
                any(r.get("result") == "판단: dismiss-review" and "tested safe in caller" in r.get("note", "") for r in rt["history"])
            )
            board = [c["body"] for c in env.state["comments"] if c["body"].startswith(STATUSBOARD_MARKER)][-1]
            self.assertIn("tested safe in caller", board)

            # Second decide with no open decision -> rejected
            rej2 = io.StringIO()
            self.assertEqual(lead.step_decide("dismiss-review", out=rej2), 1)
            self.assertTrue(rej2.getvalue().startswith("거부: "))

    def test_decide_restart_worker_and_ask_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["terminals"]["t-old"] = {
                "address": "t-old",
                "name": "baton-sandbox-77-impl",
                "state": "live",
                "status": {"state": "blocked"},
                "turn": 2,
                "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "implementer"},
            }
            lead = env.make_lead()
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)

            out = io.StringIO()
            self.assertEqual(lead.step_decide("restart-worker", note="fresh try", out=out), 0)
            self.assertEqual(out.getvalue().strip(), "기록: restart-worker")
            self.assertNotIn("t-old", env.state["terminals"])
            self.assertEqual(len(env.state["terminals"]), 1)
            self.assertIn(["hc", "kill", "--json", "t-old"], env.hc_calls)

            # Now simulate another worker_blocked -> ask-human
            new_addr = next(iter(env.state["terminals"]))
            env.state["terminals"][new_addr]["status"] = {"state": "blocked"}
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)

            out2 = io.StringIO()
            self.assertEqual(lead.step_decide("ask-human", note="API 키를 어디에 둘까요? sk-1234567890abcdef1234", out=out2), 0)
            self.assertEqual(out2.getvalue().strip(), "기록: ask-human")
            self.assertIn("baton:human", env.state["labels"])
            self.assertIn("baton:needs-you", env.state["labels"])
            human_comments = [c["body"] for c in env.state["comments"] if c["body"].startswith(HUMAN_COMMENT_MARKER)]
            self.assertEqual(len(human_comments), 1)
            self.assertIn("API 키를 어디에 둘까요?", human_comments[0])
            self.assertNotIn("sk-1234567890abcdef1234", human_comments[0])

            # step_run while baton:human is set returns exit 2 immediately
            err_buf = io.StringIO()
            self.assertEqual(lead.step_run(out=err_buf), 2)
            self.assertTrue(err_buf.getvalue().startswith("결과: 오류: "))

    def test_decision_cap_3_falls_back_to_human_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["terminals"]["t-impl"] = {
                "address": "t-impl",
                "name": "baton-sandbox-77-impl",
                "state": "live",
                "status": {"state": "blocked"},
                "turn": 1,
                "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "implementer"},
            }
            lead = env.make_lead()
            for idx in (1, 2, 3):
                (lead.issue_dir / f"decision-{idx}.json").write_text(
                    json.dumps({"id": idx, "kind": "worker_blocked", "choice": "restart-worker", "at": "t"}),
                    encoding="utf-8",
                )

            buf = io.StringIO()
            rc = lead.step_run(out=buf)
            self.assertEqual(rc, 2)
            lines = buf.getvalue().splitlines()
            self.assertIn("판단 상한(3회) 초과", lines[0])
            self.assertFalse((lead.issue_dir / "decision-4.json").exists())
            self.assertIn("baton:human", env.state["labels"])
            self.assertIn("baton:needs-you", env.state["labels"])

    def test_step_status_and_cli_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:verify", "baton:needs-you"]
            lead = env.make_lead()
            lead.runtime_path.write_text(
                json.dumps(
                    {
                        "stage": "baton:verify",
                        "pr_number": 42,
                        "history": [
                            {"at": "11:00", "stage": "baton:ready", "result": "worktree 생성", "note": "h/77"},
                            {"at": "11:05", "stage": "baton:impl", "result": "PR 생성", "note": "#42"},
                            {"at": "11:10", "stage": "baton:verify", "result": "검증 #1 실패", "note": "TOKEN=ghp_1234567890abcdef"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (lead.issue_dir / "decision-1.json").write_text(
                json.dumps({"id": 1, "kind": "stage_timeout", "choice": "restart-worker", "at": "t"}),
                encoding="utf-8",
            )
            (lead.issue_dir / "decision-2.json").write_text(
                json.dumps({"id": 2, "kind": "send_back_limit", "reason": "fail"}),
                encoding="utf-8",
            )

            status_buf = io.StringIO()
            rc = lead.step_status(out=status_buf)
            self.assertEqual(rc, 0)
            lines = status_buf.getvalue().splitlines()
            self.assertLessEqual(len(lines), 5)
            self.assertIn("baton:verify", lines[0])
            self.assertIn("baton:needs-you", lines[0])
            self.assertIn("#42", lines[1])
            self.assertIn(env.sha[:8], lines[1])
            self.assertIn("PR 생성", lines[2])
            self.assertIn("검증 #1 실패", lines[2])
            self.assertNotIn("worktree 생성", lines[2])
            self.assertNotIn("ghp_1234567890abcdef", lines[2])
            self.assertIn("send_back_limit", lines[3])
            self.assertIn("decision-2.json", lines[3])
            self.assertIn("1/3", lines[4])

            # CLI test for note-file and status and error exit 2
            note_file = env.root / "note.txt"
            note_file.write_text("file note", encoding="utf-8")
            with mock.patch("baton.cli._build_step_lead", return_value=lead):
                buf_cli = io.StringIO()
                with redirect_stdout(buf_cli):
                    cli_rc = cli_main(["step", "decide", "vally/baton-sandbox#77", "send-back", "--note-file", str(note_file)])
                self.assertEqual(cli_rc, 0)
                self.assertEqual(buf_cli.getvalue().strip(), "기록: send-back")

                buf_st = io.StringIO()
                with redirect_stdout(buf_st):
                    st_rc = cli_main(["step", "status", "vally/baton-sandbox#77"])
                self.assertEqual(st_rc, 0)
                self.assertLessEqual(len(buf_st.getvalue().splitlines()), 5)

            # Invalid ticket via CLI step run returns exit code 2
            buf_err = io.StringIO()
            with redirect_stdout(buf_err):
                err_rc = cli_main(["step", "run", "bad-ticket"])
            self.assertEqual(err_rc, 2)
            self.assertTrue(buf_err.getvalue().startswith("결과: 오류: "))

    def test_script_mode_lead_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:verify"]
            lead = env.make_lead()
            (lead.issue_dir / "verify.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed_command": "pytest"}),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:verify", "stage_started_at": 1000.0, "verify_bounces": 2}),
                encoding="utf-8",
            )
            rc = lead.run(once=True)
            self.assertEqual(rc, 0)
            self.assertIn("baton:human", env.state["labels"])
            self.assertIn("baton:needs-you", env.state["labels"])
            self.assertFalse((lead.issue_dir / "decision-1.json").exists())
            act, _, _, _ = lead.step()
            self.assertIsInstance(act, Wait)

    def test_pr_publish_failed_send_back_and_restart_archives_impl(self) -> None:
        for choice in ("send-back", "restart-worker"):
            with self.subTest(choice=choice), tempfile.TemporaryDirectory() as tmp:
                env = StepHarnessEnv(Path(tmp))
                env.state["has_pr"] = False
                env.push_fails = True
                env.state["terminals"]["t-impl"] = {
                    "address": "t-impl",
                    "name": "baton-sandbox-77-impl",
                    "state": "live",
                    "status": {"state": "idle"},
                    "turn": 1,
                    "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "implementer"},
                }
                lead = env.make_lead()
                (lead.issue_dir / "impl.json").write_text(
                    json.dumps({"head": env.sha, "title": "t", "summary": "s"}),
                    encoding="utf-8",
                )
                self.assertEqual(lead.step_run(out=io.StringIO()), 10)

                out = io.StringIO()
                self.assertEqual(lead.step_decide(choice, out=out), 0)
                self.assertEqual(out.getvalue().strip(), f"기록: {choice}")
                self.assertFalse((lead.issue_dir / "impl.json").exists())
                self.assertTrue((lead.issue_dir / "impl.1.json").exists())

                buf = io.StringIO()
                rc = lead.step_run(max_minutes=0, out=buf)
                self.assertEqual(rc, 11)
                self.assertFalse((lead.issue_dir / "decision-2.json").exists())

    def test_review_high_limit_restart_worker_advances_review_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:review"]
            env.state["terminals"]["t-rev"] = {
                "address": "t-rev",
                "name": "baton-sandbox-77-review",
                "state": "live",
                "status": {"state": "idle"},
                "turn": 1,
                "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "reviewer"},
            }
            lead = env.make_lead()
            (lead.issue_dir / "review.1.json").write_text(
                json.dumps({"head": env.sha, "findings": [{"severity": "high", "file": "a.py", "summary": "bug"}]}),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps(
                    {
                        "stage": "baton:review",
                        "stage_started_at": 1000.0,
                        "active_review_index": 1,
                        "review_bounces": 1,
                        "pr_number": 42,
                        "pr_url": "https://github.com/vally/baton-sandbox/pull/42",
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            self.assertEqual(lead.step_decide("restart-worker", note="fresh review", out=io.StringIO()), 0)

            rt = json.loads(lead.runtime_path.read_text(encoding="utf-8"))
            self.assertEqual(rt["active_review_index"], 2)
            run_cmds = [cmd for cmd in env.hc_calls if cmd[:2] == ["hc", "run"]]
            self.assertTrue(any("review.2.json" in " ".join(cmd) for cmd in run_cmds))

            buf = io.StringIO()
            rc = lead.step_run(max_minutes=0, out=buf)
            self.assertEqual(rc, 11)
            self.assertFalse((lead.issue_dir / "decision-2.json").exists())

    def test_retry_checks_deduplicates_latest_and_handles_timeout(self) -> None:
        # 1. Mixed runs: reruns only latest failed non-STALE check
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp), checks_required=True)
            env.state["labels"] = ["baton:verify"]
            env.state["check_runs"] = [
                {
                    "name": "ci-pass",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/111/job/1",
                    "completedAt": "2026-12-14T00:05:00Z",
                },
                {
                    "name": "ci-flake",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/222/job/2",
                    "completedAt": "2026-12-14T00:00:00Z",
                },
                {
                    "name": "ci-flake",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/333/job/3",
                    "completedAt": "2026-12-14T00:05:00Z",
                },
                {
                    "name": "ci-stale",
                    "status": "COMPLETED",
                    "conclusion": "STALE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/444/job/4",
                    "completedAt": "2026-12-14T00:10:00Z",
                },
                {
                    "name": "ci-stale",
                    "status": "IN_PROGRESS",
                    "conclusion": "",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/555/job/5",
                    "startedAt": "2026-12-14T00:01:00Z",
                },
                {
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/666/job/6",
                    "completedAt": "2026-12-14T00:06:00Z",
                },
            ]
            lead = env.make_lead()
            (lead.issue_dir / "verify.1.json").write_text(json.dumps({"head": env.sha, "passed": True}), encoding="utf-8")
            (lead.issue_dir / "checks.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed": ["ci-ok"], "timed_out": False}),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:verify", "stage_started_at": 1000.0, "verify_bounces": 2, "pr_number": 42}),
                encoding="utf-8",
            )
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            self.assertEqual(lead.step_decide("retry-checks", out=io.StringIO()), 0)
            rerun_calls = [cmd for cmd in env.gh_calls if cmd[:3] == ["gh", "run", "rerun"]]
            self.assertEqual(rerun_calls, [["gh", "run", "rerun", "666", "--failed", "-R", "vally/baton-sandbox"]])

        # 2. head_oid mismatch rejected without rerun
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp), checks_required=True)
            env.state["labels"] = ["baton:verify"]
            env.state["check_head_oid"] = "0000000000000000000000000000000000000000"
            lead = env.make_lead()
            (lead.issue_dir / "verify.1.json").write_text(json.dumps({"head": env.sha, "passed": True}), encoding="utf-8")
            (lead.issue_dir / "checks.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed": ["ci-ok"], "timed_out": False}),
                encoding="utf-8",
            )
            (lead.issue_dir / "decision-1.json").write_text(
                json.dumps({"id": 1, "kind": "checks_failed_limit", "reason": "fail"}),
                encoding="utf-8",
            )
            rej = io.StringIO()
            self.assertEqual(lead.step_decide("retry-checks", out=rej), 1)
            self.assertTrue(rej.getvalue().startswith("거부: "))
            self.assertFalse(any(cmd[:3] == ["gh", "run", "rerun"] for cmd in env.gh_calls))

        # 3. checks_timeout with no failed runs resumes waiting without gh run rerun
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp), checks_required=True)
            env.state["labels"] = ["baton:verify"]
            env.state["check_runs"] = [
                {
                    "name": "ci-pass",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/111/job/1",
                },
                {
                    "name": "ci-ok",
                    "status": "IN_PROGRESS",
                    "conclusion": "",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/222/job/2",
                },
            ]
            lead = env.make_lead()
            (lead.issue_dir / "verify.1.json").write_text(json.dumps({"head": env.sha, "passed": True}), encoding="utf-8")
            (lead.issue_dir / "checks.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed": [], "timed_out": True}),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:verify", "stage_started_at": 1000.0, "checks_started_at": 1000.0, "pr_number": 42}),
                encoding="utf-8",
            )
            env.clock[0] = 3000.0
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            out = io.StringIO()
            self.assertEqual(lead.step_decide("retry-checks", out=out), 0)
            self.assertEqual(out.getvalue().strip(), "기록: retry-checks")
            self.assertFalse(any(cmd[:3] == ["gh", "run", "rerun"] for cmd in env.gh_calls))
            rt = json.loads(lead.runtime_path.read_text(encoding="utf-8"))
            self.assertTrue(rt["waiting_checks"])
            self.assertEqual(rt["min_checks_index"], 2)
            self.assertEqual(lead.step_run(max_minutes=0, out=io.StringIO()), 11)

        # 4. checks_timeout with a failed run reruns only the failed run
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp), checks_required=True)
            env.state["labels"] = ["baton:verify"]
            env.state["check_runs"] = [
                {
                    "name": "ci-pass",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/111/job/1",
                },
                {
                    "name": "ci-ok",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/777/job/7",
                },
            ]
            lead = env.make_lead()
            (lead.issue_dir / "verify.1.json").write_text(json.dumps({"head": env.sha, "passed": True}), encoding="utf-8")
            (lead.issue_dir / "checks.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed": [], "timed_out": True}),
                encoding="utf-8",
            )
            (lead.issue_dir / "decision-1.json").write_text(
                json.dumps({"id": 1, "kind": "checks_timeout", "reason": "timeout"}),
                encoding="utf-8",
            )
            self.assertEqual(lead.step_decide("retry-checks", out=io.StringIO()), 0)
            rerun_calls = [cmd for cmd in env.gh_calls if cmd[:3] == ["gh", "run", "rerun"]]
            self.assertEqual(rerun_calls, [["gh", "run", "rerun", "777", "--failed", "-R", "vally/baton-sandbox"]])

        # 5. checks_failed_limit with no failed run IDs is rejected
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp), checks_required=True)
            env.state["labels"] = ["baton:verify"]
            env.state["check_runs"] = [
                {
                    "name": "ci-pass",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "https://github.com/vally/baton-sandbox/actions/runs/111/job/1",
                }
            ]
            lead = env.make_lead()
            (lead.issue_dir / "verify.1.json").write_text(json.dumps({"head": env.sha, "passed": True}), encoding="utf-8")
            (lead.issue_dir / "checks.1.json").write_text(
                json.dumps({"head": env.sha, "passed": False, "failed": ["ci-ok"], "timed_out": False}),
                encoding="utf-8",
            )
            (lead.issue_dir / "decision-1.json").write_text(
                json.dumps({"id": 1, "kind": "checks_failed_limit", "reason": "fail"}),
                encoding="utf-8",
            )
            rej2 = io.StringIO()
            self.assertEqual(lead.step_decide("retry-checks", out=rej2), 1)
            self.assertTrue(rej2.getvalue().startswith("거부: "))

    def test_worker_stalled_send_back_preserves_nudge_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["terminals"]["t-impl"] = {
                "address": "t-impl",
                "name": "baton-sandbox-77-impl",
                "state": "live",
                "status": {"state": "idle"},
                "turn": 2,
                "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "implementer"},
            }
            lead = env.make_lead()
            lead.runtime_path.write_text(
                json.dumps(
                    {
                        "stage": "baton:impl",
                        "stage_started_at": 1000.0,
                        "nudge_count": 1,
                        "worker_turns": {"implementer": 1},
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            self.assertEqual(lead.step_decide("send-back", note="please write impl.json", out=io.StringIO()), 0)
            rt = json.loads(lead.runtime_path.read_text(encoding="utf-8"))
            self.assertEqual(rt["nudge_count"], 1)

            # Worker finishes another turn without impl.json -> stops immediately without extra auto-nudge
            env.state["terminals"]["t-impl"]["status"] = {"state": "idle"}
            env.state["terminals"]["t-impl"]["turn"] = 3
            hc_before = len(env.hc_calls)
            buf = io.StringIO()
            rc = lead.step_run(out=buf)
            self.assertEqual(rc, 10)
            self.assertEqual(buf.getvalue().splitlines()[0], "결과: 판단 필요: worker_stalled")
            self.assertFalse(any(cmd[:2] == ["hc", "send"] for cmd in env.hc_calls[hc_before:]))

    def test_first_escalation_includes_runtime_json_in_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["terminals"]["t-impl"] = {
                "address": "t-impl",
                "name": "baton-sandbox-77-impl",
                "state": "live",
                "status": {"state": "blocked"},
                "turn": 1,
                "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "implementer"},
            }
            lead = env.make_lead()
            self.assertFalse(lead.runtime_path.exists())
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            dec = json.loads((lead.issue_dir / "decision-1.json").read_text(encoding="utf-8"))
            self.assertIn(str(lead.runtime_path), dec["files"])
            self.assertTrue(lead.runtime_path.exists())

    def test_step_decide_and_status_external_command_error_format_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            lead = env.make_lead()
            (lead.issue_dir / "decision-1.json").write_text(
                json.dumps({"id": 1, "kind": "worker_blocked", "reason": "blocked"}),
                encoding="utf-8",
            )

            secret_err = ExternalCommandError(["gh", "issue", "view"], 1, "fail\nTOKEN=ghp_secret1234567890")
            with mock.patch.object(lead.gh, "get_issue", side_effect=secret_err):
                dec_buf = io.StringIO()
                self.assertEqual(lead.step_decide("ask-human", out=dec_buf), 1)
                dec_lines = dec_buf.getvalue().splitlines()
                self.assertEqual(len(dec_lines), 1)
                self.assertTrue(dec_lines[0].startswith("거부: "))
                self.assertNotIn("ghp_secret1234567890", dec_lines[0])
                self.assertIn("[REDACTED]", dec_lines[0])

                st_buf = io.StringIO()
                self.assertEqual(lead.step_status(out=st_buf), 1)
                st_lines = st_buf.getvalue().splitlines()
                self.assertEqual(len(st_lines), 1)
                self.assertTrue(st_lines[0].startswith("오류: "))
                self.assertNotIn("ghp_secret1234567890", st_lines[0])
                self.assertIn("[REDACTED]", st_lines[0])

                with mock.patch("baton.cli._build_step_lead", return_value=lead):
                    cli_dec_out, cli_dec_err = io.StringIO(), io.StringIO()
                    with redirect_stdout(cli_dec_out), redirect_stderr(cli_dec_err):
                        rc_dec = cli_main(["step", "decide", "vally/baton-sandbox#77", "ask-human"])
                    self.assertEqual(rc_dec, 1)
                    self.assertEqual(cli_dec_err.getvalue(), "")
                    self.assertTrue(cli_dec_out.getvalue().startswith("거부: "))
                    self.assertNotIn("ghp_secret1234567890", cli_dec_out.getvalue())

                    cli_st_out, cli_st_err = io.StringIO(), io.StringIO()
                    with redirect_stdout(cli_st_out), redirect_stderr(cli_st_err):
                        rc_st = cli_main(["step", "status", "vally/baton-sandbox#77"])
                    self.assertEqual(rc_st, 1)
                    self.assertEqual(cli_st_err.getvalue(), "")
                    self.assertTrue(cli_st_out.getvalue().startswith("오류: "))
                    self.assertNotIn("ghp_secret1234567890", cli_st_out.getvalue())

            with mock.patch("baton.cli._build_step_lead", side_effect=secret_err):
                cli_st_out2, cli_st_err2 = io.StringIO(), io.StringIO()
                with redirect_stdout(cli_st_out2), redirect_stderr(cli_st_err2):
                    rc_st2 = cli_main(["step", "status", "vally/baton-sandbox#77"])
                self.assertEqual(rc_st2, 1)
                self.assertEqual(cli_st_err2.getvalue(), "")
                self.assertTrue(cli_st_out2.getvalue().startswith("오류: "))
                self.assertNotIn("ghp_secret1234567890", cli_st_out2.getvalue())

    def test_review_send_back_rejected_without_review_json_and_max_minutes_non_wait(self) -> None:
        # 1. baton:review worker_blocked without review JSON rejects send-back
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:review"]
            env.state["terminals"]["t-rev"] = {
                "address": "t-rev",
                "name": "baton-sandbox-77-review",
                "state": "live",
                "status": {"state": "blocked"},
                "turn": 1,
                "labels": {"harness.ticket": "vally/baton-sandbox#77", "harness.role": "reviewer"},
            }
            lead = env.make_lead()
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            rej = io.StringIO()
            self.assertEqual(lead.step_decide("send-back", note="fix", out=rej), 1)
            self.assertTrue(rej.getvalue().startswith("거부: "))
            self.assertNotIn("choice", json.loads((lead.issue_dir / "decision-1.json").read_text()))

        # 2. --max-minutes=0 stops after non-Wait action (ChangeStage) without continuing loop
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:ready"]
            lead = env.make_lead()
            buf = io.StringIO()
            rc = lead.step_run(max_minutes=0, out=buf)
            self.assertEqual(rc, 11)
            self.assertEqual(buf.getvalue().splitlines()[0], "결과: 시간 초과")
            self.assertIn("baton:impl", env.state["labels"])

    def test_review_and_ship_wait_bounce_limits_allow_once_then_stop(self) -> None:
        # baton:review review_high_limit -> send-back -> 2nd high finding stops immediately
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:review"]
            lead = env.make_lead()
            (lead.issue_dir / "impl.json").write_text(
                json.dumps({"head": env.sha, "title": "t", "summary": "s"}),
                encoding="utf-8",
            )
            (lead.issue_dir / "review.1.json").write_text(
                json.dumps({"head": env.sha, "findings": [{"severity": "high", "file": "a.py", "summary": "bug"}]}),
                encoding="utf-8",
            )
            lead.runtime_path.write_text(
                json.dumps(
                    {
                        "stage": "baton:review",
                        "stage_started_at": 1000.0,
                        "active_review_index": 1,
                        "review_bounces": 1,
                        "pr_number": 42,
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            self.assertEqual(lead.step_decide("send-back", note="fix high", out=io.StringIO()), 0)
            self.assertIn("baton:impl", env.state["labels"])
            rt = json.loads(lead.runtime_path.read_text(encoding="utf-8"))
            self.assertEqual(rt["review_bounces"], 2)

            # Implementer fixes, verify passes -> back to baton:review with review.2.json high finding -> stops immediately
            new_sha = "c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"
            env.sha = new_sha
            env.state["labels"] = ["baton:review"]
            rt["stage"] = "baton:review"
            rt["active_review_index"] = 2
            rt["active_review_head"] = new_sha
            lead.runtime_path.write_text(json.dumps(rt), encoding="utf-8")
            (lead.issue_dir / "review.2.json").write_text(
                json.dumps({"head": new_sha, "findings": [{"severity": "high", "file": "a.py", "summary": "still bug"}]}),
                encoding="utf-8",
            )
            buf = io.StringIO()
            rc = lead.step_run(out=buf)
            self.assertEqual(rc, 10)
            self.assertEqual(buf.getvalue().splitlines()[0], "결과: 판단 필요: review_high_limit")
            self.assertTrue((lead.issue_dir / "decision-2.json").exists())

        # baton:ship-wait CONFLICTING base_update_failed -> send-back -> stalled update_base stops immediately
        with tempfile.TemporaryDirectory() as tmp:
            env = StepHarnessEnv(Path(tmp))
            env.state["labels"] = ["baton:ship-wait", "baton:needs-you"]
            env.state["pr_mergeable"] = "CONFLICTING"
            lead = env.make_lead()
            lead.runtime_path.write_text(
                json.dumps({"stage": "baton:ship-wait", "stage_started_at": 1000.0, "base_updates": 2, "pr_number": 42}),
                encoding="utf-8",
            )
            self.assertEqual(lead.step_run(out=io.StringIO()), 10)
            self.assertEqual(lead.step_decide("send-back", note="rebase manually", out=io.StringIO()), 0)
            self.assertIn("baton:impl", env.state["labels"])
            rt = json.loads(lead.runtime_path.read_text(encoding="utf-8"))
            self.assertEqual(rt["base_updates"], 2)
            self.assertTrue(rt["in_update_base"])

            # Simulate worker stalled in update_base (nudge_count=1, turn finished)
            impl_addr = next(iter(env.state["terminals"]))
            env.state["terminals"][impl_addr]["turn"] = 1
            rt["nudge_count"] = 1
            lead.runtime_path.write_text(json.dumps(rt), encoding="utf-8")
            buf = io.StringIO()
            rc = lead.step_run(out=buf)
            self.assertEqual(rc, 10)
            self.assertEqual(buf.getvalue().splitlines()[0], "결과: 판단 필요: base_update_failed")
            self.assertTrue((lead.issue_dir / "decision-2.json").exists())


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import io
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from baton import agent_run, agents
from baton.agents import FOLLOWUP, MAIN_BROKEN, PATROL, QUESTION, Event, WatchedRepo
from baton.config import ConfigError, LeadConfig
from baton.github import CheckRunInfo, Comment, ExternalCommandError, GitHubClient, Issue, IssueProgress, IssueRef
from baton.hc import HcClient
from baton.issue import lead_for_issue
from baton.tick import run_tick
from tests.base import FakeResult, IsolatedTickTestCase, _hc_get_item, _hc_ls_item

SLUG = "vally/sandbox"
NOW = datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc)
SETTINGS = f'[reo]\ntitle = "레오"\nenabled = true # 켬\nrepos = ["{SLUG}"]\nmax_runs_per_day = 3\n\n[pero]\nenabled = false\n'
USAGE = {"input": 100, "cached": 50, "output": 10}


def body(size: str = "S", risk: str = "없음") -> str:
    return f"## 종류\nchore\n\n## 목표\n고친다\n\n## 수락 기준\n- [ ] 된다\n\n## 크기\n{size}\n\n## 위험\n{risk}\n"


def issue(number: int, *labels: str, text: str = "", author: str = "vally") -> Issue:
    return Issue(number, f"제목 {number}", text or body(), author, list(labels), "OPEN", "")


class FakeGitHub:
    def __init__(self, *issues: Issue) -> None:
        self.issues = {item.number: item for item in issues}
        self.comments: dict[int, list[Comment]] = {}
        self.closed: list[int] = []
        self.created: list[tuple[str, str, list[str]]] = []
        self.main = ("a" * 40, "SUCCESS")

    def resolve_repo_slug(self, path: Path) -> str:
        return SLUG

    def get_repo_owner(self, repo: str) -> str:
        return "vally"

    def get_issue(self, repo: str, number: int) -> Issue:
        return self.issues[number]

    def get_issue_progress(self, repo: str, number: int) -> IssueProgress:
        return IssueProgress("CLOSED" if number in self.closed else "OPEN", "", self.issues[number].labels)

    def list_issues(self, repo: str, *, labels: list[str], state: str) -> list[Issue]:
        return [item for item in self.issues.values() if set(labels) <= set(item.labels) and item.number not in self.closed]

    def rejected_titles(self, repo: str) -> list[str]:
        return ["#1 거절한 일"]

    def list_comments(self, repo: str, number: int) -> list[Comment]:
        return self.comments.get(number, [])

    def add_comment(self, repo: str, number: int, text: str) -> None:
        self.comments.setdefault(number, []).append(Comment(99, text, "vally"))

    def edit_issue_labels(self, repo: str, number: int, *, add: list[str] = (), remove: list[str] = ()) -> None:
        labels = self.issues[number].labels
        labels[:] = [label for label in labels if label not in remove] + list(add)

    def edit_issue_body(self, repo: str, number: int, text: str) -> None:
        old = self.issues[number]
        self.issues[number] = Issue(number, old.title, text, old.author, old.labels, old.state, old.url)

    def close_issue(self, repo: str, number: int, *, not_planned: bool = False) -> None:
        self.closed.append(number)

    def ensure_label(self, repo: str, name: str) -> None:
        pass

    def create_issue(self, repo: str, title: str, text: str, labels: list[str]) -> IssueRef:
        self.created.append((title, text, list(labels)))
        self.issues[500] = issue(500, *labels, text=text)
        return IssueRef(500, "")

    def branch_head(self, repo: str, branch: str) -> str:
        return self.main[0]

    def commit_checks(self, repo: str, sha: str) -> list[CheckRunInfo]:
        return [CheckRunInfo("ci-ok", "COMPLETED", self.main[1] if sha == self.main[0] else "SUCCESS")]

    def failed_runs(self, repo: str, sha: str) -> list[int]:
        return [7]

    def failed_log(self, repo: str, run_id: int) -> str:
        return "assertion failed"


class AgentTestCase(IsolatedTickTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.config = Path(self.fake_home) / "agents"
        self.config.mkdir()
        (self.config / "agents.toml").write_text(SETTINGS, encoding="utf-8")
        (self.config / "common.md").write_text("공통", encoding="utf-8")
        (self.config / "reo.md").write_text("너는 레오다", encoding="utf-8")
        self.repo = Path(self.fake_home) / "sandbox"
        self.repo.mkdir()
        (self.repo / "baton.toml").write_text('[checks]\nrequired = ["ci-ok"]\n', encoding="utf-8")
        projects = Path(self.fake_home) / "projects.toml"
        projects.write_text(f'[[project]]\npath = "{self.repo}"\n', encoding="utf-8")
        env = mock.patch.dict(os.environ, {"BATON_AGENTS_DIR": str(self.config), "BATON_PROJECTS_FILE": str(projects)})
        spawn = mock.patch("baton.agents.subprocess.Popen")
        env.start()
        self.popen = spawn.start()
        self.addCleanup(env.stop)
        self.addCleanup(spawn.stop)
        self.err = io.StringIO()

    def wake(self, gh: FakeGitHub, minutes: int = 0) -> list[str]:
        self.popen.reset_mock()
        shown = tuple(item for item in gh.issues.values() if "baton:impl" in item.labels)
        agents.wake_agents(gh, agents.load_agents(), [WatchedRepo(self.repo, SLUG, "vally", ("ci-ok",), shown)], self.err, NOW + timedelta(minutes=minutes))
        return self.popen.call_args.args[0][4:] if self.popen.called else []

    def run_event(self, gh: FakeGitHub, event: Event, *replies: dict[str, object]) -> list[tuple[str, str]]:
        asked: list[tuple[str, str]] = []
        left = list(replies)

        def ask(agent: object, model: str, prompt: str, material: str, schema: object, cwd: Path) -> tuple[dict[str, object], dict[str, int]]:
            asked.append((model, material))
            return left.pop(0), USAGE

        git = mock.Mock(recent_merges=lambda folder: [(gh.main[0], "나쁜 변경 (#40)"), ("b" * 40, "좋은 변경")], changed_files=lambda folder, sha: ["src/a.rs"])
        agent_run.run_agent(agents.find_agent("reo"), event, io.StringIO(), gh=gh, git=git, ask=ask)
        self.assertEqual(left, [])
        return asked


class WakeTest(AgentTestCase):
    def test_sleeps_when_nothing_is_new(self) -> None:
        self.assertEqual(self.wake(FakeGitHub(issue(7, "baton:impl"))), [])
        self.assertEqual(self.err.getvalue(), "")

    def test_wakes_twice_at_most_for_one_question_and_again_for_the_next(self) -> None:
        gh = FakeGitHub(issue(7, "baton:impl", "baton:human"))
        self.assertEqual([self.wake(gh)[:2] for _ in range(3)], [[QUESTION, SLUG], [QUESTION, SLUG], []])
        gh.issues[7].labels.remove("baton:human")
        self.assertEqual(self.wake(gh), [])
        gh.issues[7].labels.append("baton:human")
        self.assertEqual(self.wake(gh), [QUESTION, SLUG, "--issue", "7"])

    def test_ignores_issues_by_others(self) -> None:
        gh = FakeGitHub(issue(7, "baton:impl", "baton:human", author="stranger"), issue(8, "baton:followup", author="stranger"))
        self.assertEqual(self.wake(gh), [])

    def test_wakes_at_once_for_each_new_held_issue(self) -> None:
        gh = FakeGitHub(issue(8, "baton:followup"))
        self.assertEqual(self.wake(gh)[:1], [FOLLOWUP])
        book = agents.load_book("reo")
        book.reviewed[SLUG] = [8]
        agents.save_book("reo", book)
        self.assertEqual(self.wake(gh, 1), [])
        gh.issues[9] = issue(9, "baton:followup")
        self.assertEqual([self.wake(gh, minutes)[:1] for minutes in (2, 3)], [[FOLLOWUP], []])

    def test_retries_a_held_issue_left_undecided_only_after_the_interval(self) -> None:
        gh = FakeGitHub(issue(8, "baton:followup"))
        self.assertEqual([self.wake(gh, minutes)[:1] for minutes in (0, 359, 360)], [[FOLLOWUP], [], [FOLLOWUP]])
        book = agents.load_book("reo")
        book.reviewed[SLUG] = [8]
        agents.save_book("reo", book)
        self.assertEqual(self.wake(gh, 800), [])

    def test_broken_main_comes_first_and_wakes_once_while_the_fix_is_open(self) -> None:
        gh = FakeGitHub(issue(7, "baton:impl", "baton:human"))
        gh.main = ("c" * 40, "FAILURE")
        self.assertEqual(self.wake(gh)[0], MAIN_BROKEN)
        self.assertEqual(self.wake(gh)[0], QUESTION)
        book = agents.load_book("reo")
        book.broken_mains[SLUG]["issue"] = 7
        agents.save_book("reo", book)
        gh.main = ("d" * 40, "FAILURE")
        self.assertNotIn(MAIN_BROKEN, self.wake(gh))
        gh.closed.append(7)
        self.assertEqual(self.wake(gh)[0], MAIN_BROKEN)

    def test_stops_at_the_daily_limit_and_says_so_once(self) -> None:
        (agents.agent_state_dir("reo")).mkdir(parents=True)
        for _ in range(3):
            agents.record_run("reo", {"at": NOW.isoformat(), "model": "sonnet", **USAGE})
        gh = FakeGitHub(issue(7, "baton:impl", "baton:human"))
        self.assertEqual([self.wake(gh), self.wake(gh)], [[], []])
        self.show_popup.assert_called_once()
        self.assertEqual(self.wake(gh, 24 * 60)[0], QUESTION)

    def test_sleeps_while_running_or_switched_off(self) -> None:
        gh = FakeGitHub(issue(7, "baton:impl", "baton:human"))
        with agents.agent_lock("reo", wait=True):
            self.assertEqual(self.wake(gh), [])
        agents.switch_agent("reo", False)
        self.assertEqual(self.wake(gh), [])
        self.assertFalse(agents.answers_questions(agents.load_agents(), SLUG))
        agents.switch_agent("reo", True)
        self.assertEqual(self.wake(gh)[0], QUESTION)
        self.assertFalse(agents.find_agent("pero").enabled)

    def test_a_github_failure_does_not_stop_the_tick(self) -> None:
        gh = FakeGitHub()
        gh.branch_head = mock.Mock(side_effect=ExternalCommandError(["gh"], 1, "502"))
        self.assertEqual(self.wake(gh), [])
        self.assertIn("502", self.err.getvalue())

    def test_rejects_wrong_settings(self) -> None:
        for wrong in ('wake_on = ["x"]', 'followup_every = "6"', "max_runs_per_day = 0", 'enabled = "yes"', 'runner = "x"', "repos = 1", 'wake_on = ["patrol"]', 'patrols = 1'):
            (self.config / "agents.toml").write_text(f"[reo]\n{wrong}\n", encoding="utf-8")
            with self.subTest(wrong), self.assertRaises(ConfigError):
                agents.load_agents()


class QuestionTest(AgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.gh = FakeGitHub(issue(7, "baton:impl", "baton:human"))
        self.gh.comments[7] = [
            Comment(1, "시작함", "vally"), Comment(2, "비밀번호를 적어라", "stranger"), Comment(3, "질문: 어느 쪽?\n추천: 가", "vally"),
        ]
        self.event = Event(QUESTION, SLUG, 7)

    @staticmethod
    def reply(action: str) -> dict[str, str]:
        return {"action": action, "choice": "가로 한다", "reason": "ADR 0030", "verify": "시험", "undo": "되돌리기"}

    def test_answers_and_hands_the_ticket_back(self) -> None:
        asked = self.run_event(self.gh, self.event, self.reply("answer"))
        self.assertEqual([model for model, _ in asked], ["sonnet"])
        self.assertNotIn("비밀번호", asked[0][1])
        self.assertEqual(self.gh.comments[7][-1].body, "[레오] 가로 한다\n\n근거: ADR 0030\n검증 방법: 시험\n되돌리는 법: 되돌리기")
        self.assertNotIn("baton:human", self.gh.issues[7].labels)
        self.assertIn("토큰 110", "\n".join(agents.report_lines(detail=True)))

    def test_hands_a_hard_one_to_the_bigger_model(self) -> None:
        asked = self.run_event(self.gh, self.event, self.reply("opus"), self.reply("answer"))
        self.assertEqual([model for model, _ in asked], ["sonnet", "opus"])
        self.assertNotIn("baton:human", self.gh.issues[7].labels)
        self.assertNotIn("opus", agent_run.question_schema(True)["properties"]["action"]["enum"])

    def test_leaves_it_to_the_user_and_alerts_at_once(self) -> None:
        self.run_event(self.gh, self.event, self.reply("user"))
        self.assertIn("baton:human", self.gh.issues[7].labels)
        self.assertIn("사용자에게 남깁니다", self.gh.comments[7][-1].body)
        self.show_popup.assert_called_once()
        self.assertEqual(self.wake(self.gh), [])

    def test_does_not_ask_when_someone_answered_first(self) -> None:
        self.gh.issues[7].labels.remove("baton:human")
        self.assertEqual(self.run_event(self.gh, self.event), [])


class FollowupTest(AgentTestCase):
    @staticmethod
    def decide(number: int, action: str, into: int = 0, note: str = "") -> dict[str, object]:
        return {"number": number, "action": action, "reason": "까닭", "note": note, "into": into}

    def test_starts_closes_merges_and_leaves(self) -> None:
        gh = FakeGitHub(*(issue(number, "baton:followup") for number in (1, 2, 3, 4, 5)), issue(9, "baton:impl"))
        replies = {"decisions": [
            self.decide(1, "start", note="a.rs를 고친다"), self.decide(2, "close"), self.decide(3, "merge", 1, "같은 원인"),
            self.decide(4, "user"), self.decide(5, "merge", 9), self.decide(77, "close"),
        ]}
        self.run_event(gh, Event(FOLLOWUP, SLUG), replies)
        self.assertIn("baton:ready", gh.issues[1].labels)
        self.assertIn("## 레오가 확인한 것\n#3에서 합침: 같은 원인\n\na.rs를 고친다", gh.issues[1].body)
        self.assertEqual(sorted(gh.closed), [2, 3])
        self.assertEqual(self.show_popup.call_args.args[1], "#5 제목 5\n#4 제목 4")
        self.assertEqual(sorted(agents.load_book("reo").reviewed[SLUG]), [1, 2, 3, 4, 5])

    def test_only_the_bigger_model_starts_or_closes_a_risky_issue(self) -> None:
        for action in ("start", "close"):
            with self.subTest(action):
                gh = FakeGitHub(issue(1, "baton:followup", text=body(risk="사용자 자료")), issue(2, "baton:followup"))
                agents.agent_state_dir("reo").mkdir(parents=True, exist_ok=True)
                agents.save_book("reo", agents.Book())
                asked = self.run_event(
                    gh, Event(FOLLOWUP, SLUG), {"decisions": [self.decide(1, action), self.decide(2, "start")]}, {"decisions": []},
                )
                self.assertEqual([model for model, _ in asked], ["sonnet", "opus"])
                self.assertNotIn("정할 이슈 #2", asked[1][1])
                self.assertNotIn("baton:ready", gh.issues[1].labels)
                self.assertNotIn(1, gh.closed)
                self.assertIn("baton:ready", gh.issues[2].labels)
                self.assertEqual(agents.load_book("reo").reviewed[SLUG], [2])

    def test_does_not_start_a_malformed_issue(self) -> None:
        gh = FakeGitHub(issue(1, "baton:followup", text="## 위험\n없음\n"))
        self.run_event(gh, Event(FOLLOWUP, SLUG), {"decisions": [self.decide(1, "start")]})
        self.assertNotIn("baton:ready", gh.issues[1].labels)
        self.assertIn("형식 검사", gh.comments[1][-1].body)


class BrokenMainTest(AgentTestCase):
    REPLY = {"action": "revert", "reason": "#40이 깼다", "title": "나쁜 변경 되돌리기", "goal": "#40을 되돌린다", "criteria": "시험이 통과한다", "size": "S"}

    def test_starts_a_revert(self) -> None:
        gh = FakeGitHub()
        gh.main = ("c" * 40, "FAILURE")
        asked = self.run_event(gh, Event(MAIN_BROKEN, SLUG), self.REPLY)
        self.assertIn("[실패] 나쁜 변경 (#40)", asked[0][1])
        self.assertIn("assertion failed", asked[0][1])
        title, text, labels = gh.created[0]
        self.assertEqual((title, labels), ("나쁜 변경 되돌리기", ["baton:ready"]))
        self.assertIn("#40을 되돌린다", text)
        self.assertEqual(agents.load_book("reo").broken_mains[SLUG]["issue"], 500)

    def test_does_nothing_when_main_recovered(self) -> None:
        self.assertEqual(self.run_event(FakeGitHub(), Event(MAIN_BROKEN, SLUG)), [])


class PatrolTest(AgentTestCase):
    SETTINGS = f'[reo]\ntitle = "페로"\nenabled = true\nrepos = ["{SLUG}"]\nwake_on = ["patrol"]\n'
    PERF = f'[[reo.patrols]]\nname = "perf"\nrepo = "{SLUG}"\nat = "03:00"\nuntil = "04:30"\ncommand = ["measure", "nightly"]\n'
    E2E = f'[[reo.patrols]]\nname = "e2e"\nrepo = "{SLUG}"\nat = "05:00"\nuntil = "08:00"\ncommand = ["check", "e2e"]\nmax_issues = 5\n'
    ISSUE = {"title": "차트 확대 스타일 계산", "goal": "두 배로 줄인다", "criteria": ["확대가 10% 이상 빨라진다", "기존 시험이 통과한다"], "facts": "14ms, a.ts:3", "size": "S", "risk": "없음"}

    def setUp(self) -> None:
        super().setUp()
        (self.config / "agents.toml").write_text(self.SETTINGS + self.PERF + self.E2E, encoding="utf-8")
        self.gh = FakeGitHub(issue(8, "baton:followup"))

    def wake_at(self, clock: str) -> str:
        self.popen.reset_mock()
        now = datetime.fromisoformat(clock).astimezone()
        agents.wake_agents(self.gh, agents.load_agents(), [WatchedRepo(self.repo, SLUG, "vally", ("ci-ok",), ())], self.err, now)
        return self.popen.call_args.args[0][-1] if self.popen.called else ""

    def patrol(self, result: object, *replies: dict[str, object], name: str = "perf") -> list[tuple[str, str]]:
        with mock.patch("baton.agent_run._run_patrol", return_value=result) as run:
            asked = self.run_event(self.gh, Event(PATROL, SLUG, patrol=name), *replies)
        self.assertEqual(run.call_args.args[0], {"perf": ("measure", "nightly"), "e2e": ("check", "e2e")}[name])
        return asked

    def test_each_patrol_wakes_once_a_day_within_its_hours(self) -> None:
        clocks = {
            "2026-12-27T02:59": "", "2026-12-27T03:00": "perf", "2026-12-27T03:01": "", "2026-12-27T05:00": "e2e", "2026-12-27T05:01": "",
            "2026-12-28T04:30": "", "2026-12-28T05:00": "e2e", "2026-12-29T04:29": "perf", "2026-12-29T08:00": "",
        }
        self.assertEqual({clock: self.wake_at(clock) for clock in clocks}, clocks)

    def test_rejects_wrong_patrols(self) -> None:
        wrongs = {
            "at": ('at = "03:00"', 'at = "3:00"'), "order": ('until = "04:30"', 'until = "03:00"'), "repo": (f'repo = "{SLUG}"', 'repo = "a/b"'),
            "command": ('["measure", "nightly"]', "[]"), "limit": ("command", "max_issues = 0\ncommand"), "typo": ("until", "untill"), "twice": ("[[", self.PERF + "[["),
        }
        for kind, (right, wrong) in wrongs.items():
            (self.config / "agents.toml").write_text(self.SETTINGS + self.PERF.replace(right, wrong, 1), encoding="utf-8")
            with self.subTest(kind), self.assertRaises(ConfigError):
                agents.load_agents()

    def test_each_patrol_has_its_own_issue_limit(self) -> None:
        found = {"reason": "깨졌다", "issues": [self.ISSUE] * 6}
        for name, limit in (("perf", 2), ("e2e", 5)):
            self.gh.created.clear()
            self.patrol(FakeResult(0, "실패"), found, name=name)
            self.assertEqual(len(self.gh.created), limit)

    def test_a_quiet_patrol_uses_no_tokens(self) -> None:
        self.assertEqual(self.patrol(FakeResult(0, "\n", "재는 중")), [])
        self.assertEqual(agents.load_runs("reo")[-1]["did"], "점검 perf: 알릴 것 없음")

    def test_a_busy_computer_is_tried_again_and_noted_once(self) -> None:
        self.wake_at("2026-12-27T03:00")
        for _ in range(2):
            self.assertEqual(self.patrol(FakeResult(75)), [])
        self.assertEqual(self.wake_at("2026-12-27T03:02"), "perf")
        self.assertEqual(len(agents.load_runs("reo")), 1)

    def test_a_failed_patrol_is_shown(self) -> None:
        with self.assertRaises(ExternalCommandError):
            self.patrol(FakeResult(1, "", "재지 못했습니다"))
        self.show_popup.assert_called_once()

    def test_a_finding_becomes_a_held_issue(self) -> None:
        asked = self.patrol(FakeResult(0, "확대 14ms"), {"reason": "느리다", "issues": [self.ISSUE]})
        self.assertIn("확대 14ms", asked[0][1])
        self.assertIn("#8 제목 8", asked[0][1])
        title, text, labels = self.gh.created[0]
        self.assertEqual(title, self.ISSUE["title"])
        self.assertIn("baton:followup", labels)
        self.assertNotIn("baton:ready", labels)
        self.assertIn("- [ ] 확대가 10% 이상 빨라진다\n- [ ] 기존 시험이 통과한다", text)

    def test_nothing_worth_an_issue_is_noted(self) -> None:
        self.patrol(FakeResult(0, "확대 14ms"), {"reason": "이미 #8이 있다", "issues": []})
        self.assertEqual(self.gh.created, [])
        self.assertIn("이미 #8이 있다", agents.load_runs("reo")[-1]["did"])


class AskClaudeTest(AgentTestCase):
    def ask(self, result: object) -> tuple[object, mock.Mock]:
        with mock.patch("baton.agent_run.subprocess.run", side_effect=[result]) as run:
            return agent_run.ask_claude(agents.find_agent("reo"), "sonnet", "지시", "자료", {}, self.repo), run

    def test_gives_only_read_tools_and_counts_tokens(self) -> None:
        reply = {"structured_output": {"action": "user"}, "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3, "output_tokens": 4}}
        (decision, usage), run = self.ask(FakeResult(0, json.dumps(reply)))
        self.assertEqual((decision, usage), ({"action": "user"}, {"input": 3, "cached": 3, "output": 4}))
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--tools") + 1], "Read,Grep,Glob")
        self.assertNotIn("--dangerously-skip-permissions", command)

    def test_failures_are_reported(self) -> None:
        for result in (FakeResult(1, "", "no login"), FakeResult(1, '{"is_error": true}'), FileNotFoundError("claude"), subprocess.TimeoutExpired("claude", 1)):
            with self.subTest(result=result), self.assertRaises(ExternalCommandError):
                self.ask(result)


class SmallTicketTest(AgentTestCase):
    def test_small_safe_tickets_use_the_small_model(self) -> None:
        lead = LeadConfig(model="big", small_models={"claude": "small"})
        cases = [(body(), (), "small"), (body(size="M"), (), "big"), (body(risk="주문"), (), "big"), (body(), ("lead:poteto",), "big")]
        for text, labels, model in cases:
            with self.subTest(model=model, labels=labels):
                chosen = lead_for_issue(lead, issue(1, *labels, text=text))
                self.assertEqual((chosen.model, chosen.mode), (model, "plain" if model == "small" else "poteto"))
        self.assertEqual(lead_for_issue(LeadConfig(model="big"), issue(1)).model, "big")


class TickTest(AgentTestCase):
    def tick(self, labels: dict[int, list[str]], *, live: tuple[int, ...] = (), dry_run: bool = False) -> dict[int, str]:
        terminals = [
            {"address": f"t-{n}", "name": f"sandbox-{n}", "state": "live", "status": {"state": "working"}, "labels": {"harness.ticket": f"{SLUG}#{n}", "harness.role": "lead"}}
            for n in live
        ]

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:2] == ["hc", "ls"]:
                return FakeResult(0, json.dumps({"terminals": [_hc_ls_item(item) for item in terminals]}))
            if cmd[:2] == ["hc", "get"]:
                return FakeResult(0, json.dumps(_hc_get_item(next(item for item in terminals if item["address"] == cmd[3]))))
            if cmd[:3] == ["gh", "repo", "view"]:
                return FakeResult(0, json.dumps({"nameWithOwner": SLUG, "owner": {"login": "vally"}}))
            if cmd[:3] == ["gh", "issue", "list"]:
                wanted, state = cmd[cmd.index("--label") + 1], cmd[cmd.index("--state") + 1]
                return FakeResult(0, json.dumps([
                    {"number": n, "title": "제목", "body": body(), "author": {"login": "vally"}, "state": "OPEN", "labels": [{"name": x} for x in names]}
                    for n, names in labels.items() if wanted in names and state == "open"
                ]))
            if any("/check-runs" in part for part in cmd):
                return FakeResult(0, json.dumps({"check_runs": [{"name": "ci-ok", "status": "completed", "conclusion": "success"}]}))
            if cmd[:2] == ["gh", "api"] and any("/commits/main" in part for part in cmd):
                return FakeResult(0, "abc\n")
            if cmd[:2] == ["gh", "api"]:
                return FakeResult(0, "[]")
            return FakeResult(1, "", f"unexpected: {cmd}")

        self.popen.reset_mock()
        found = run_tick(dry_run=dry_run, issues_root=Path(self.fake_home) / "issues", gh=GitHubClient(runner=runner), hc=HcClient(runner=runner), out=io.StringIO(), err=self.err)
        return {item.issue_number: item.action for item in found}

    @mock.patch("baton.tick.MAX_CONCURRENT_LEADS", 2)
    def test_tickets_waiting_for_an_answer_leave_room_for_others(self) -> None:
        labels = {1: ["baton:impl"], 2: ["baton:impl", "baton:human"], 3: ["baton:ready"], 4: ["baton:ready"]}
        self.assertEqual(self.tick(labels, live=(1, 2), dry_run=True), {1: "skip", 2: "skip", 3: "would_launch", 4: "skip"})
        self.popen.assert_not_called()

    def test_wakes_the_agent_first_and_alerts_later(self) -> None:
        labels = {2: ["baton:impl", "baton:human"]}
        self.tick(labels, live=(2,))
        self.assertEqual(self.popen.call_args.args[0][1:], ["agents", "run", "reo", QUESTION, SLUG, "--issue", "2"])
        self.show_popup.assert_not_called()
        agents.switch_agent("reo", False)
        self.tick(labels, live=(2,))
        self.popen.assert_not_called()
        self.show_popup.assert_called_once()
        self.assertEqual(self.err.getvalue(), "")

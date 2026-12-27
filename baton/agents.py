from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence, TextIO

from baton import alert
from baton.config import BATON_ROOT, RUNNER_CHOICES, ConfigError, read_toml, baton_state_dir
from baton.github import CheckRunInfo, ExternalCommandError, GitHubClient, Issue, parse_iso_utc
from baton.landing import FAILED, IMPL_LABEL, PASSED, latest_checks_by_name
from baton.ticket_state import current_stage, load_json

QUESTION = "question"
MAIN_BROKEN = "main_broken"
FOLLOWUP = "followup"
PATROL = "patrol"
DEFAULT_WAKE_ON = (MAIN_BROKEN, QUESTION, FOLLOWUP)
EVENT_KINDS = (*DEFAULT_WAKE_ON, PATROL)
DEFAULT_PATROL_ISSUES = 2
FOLLOWUP_LABEL = "baton:followup"
HUMAN_LABEL = "baton:human"
MAX_QUESTION_TRIES = 2
RECENT_ACTIONS = 10
_AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_CLOCK_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DURATION_RE = re.compile(r"^(\d+)([mh])$")


@dataclass(frozen=True)
class Patrol:
    name: str
    repo_slug: str
    at: time
    until: time
    command: tuple[str, ...]
    max_issues: int = DEFAULT_PATROL_ISSUES


@dataclass(frozen=True)
class AgentSettings:
    name: str
    title: str
    enabled: bool
    repos: tuple[str, ...]
    model: str
    hard_model: str
    wake_on: tuple[str, ...]
    followup_every: timedelta
    max_runs_per_day: int
    read_dirs: tuple[Path, ...] = ()
    patrols: tuple[Patrol, ...] = ()
    runner: str | None = None


@dataclass(frozen=True)
class WatchedRepo:
    path: Path
    slug: str
    owner: str
    required_checks: tuple[str, ...]
    issues: tuple[Issue, ...]


@dataclass(frozen=True)
class Event:
    kind: str
    repo_slug: str
    number: int = 0
    patrol: str = ""


@dataclass
class Book:
    """What an agent has already been woken for, so a tick wakes it only for something new."""

    questions: dict[str, int] = field(default_factory=dict)
    broken_mains: dict[str, dict[str, Any]] = field(default_factory=dict)
    reviewed: dict[str, list[int]] = field(default_factory=dict)
    offered: dict[str, list[int]] = field(default_factory=dict)
    followup_at: dict[str, str] = field(default_factory=dict)
    patrolled_on: dict[str, str] = field(default_factory=dict)
    limit_alerted_on: str = ""


def agents_config_dir() -> Path:
    env_path = os.environ.get("BATON_AGENTS_DIR")
    return Path(env_path).expanduser() if env_path else Path.home() / ".config" / "baton" / "agents"


def agent_state_dir(name: str) -> Path:
    return baton_state_dir() / "agents" / name


def _is_strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def _parse_patrol(owner: str, raw: object, repos: Sequence[str], path: Path) -> Patrol:
    if not isinstance(raw, dict) or not isinstance(name := raw.get("name"), str) or not _AGENT_NAME_RE.match(name):
        raise ConfigError(f"{owner}.patrols에는 영문소문자 name이 필요합니다: {path}")
    unknown = sorted(set(raw) - {"name", "repo", "at", "until", "command", "max_issues"})
    if unknown:
        raise ConfigError(f"{owner}.patrols의 {name}에 모르는 설정이 있습니다: {', '.join(unknown)}: {path}")
    clocks = [_CLOCK_RE.match(value) if isinstance(value := raw.get(key), str) else None for key in ("at", "until")]
    if None in clocks:
        raise ConfigError(f"{owner}.patrols의 {name}은 at과 until을 '04:30'처럼 적습니다: {path}")
    at, until = (time(int(clock[1]), int(clock[2])) for clock in clocks if clock)
    if at >= until:
        raise ConfigError(f"{owner}.patrols의 {name}은 until이 at보다 늦어야 합니다: {path}")
    if raw.get("repo") not in repos:
        raise ConfigError(f"{owner}.patrols의 {name}은 repo를 {owner}.repos에서 고릅니다: {path}")
    command = raw.get("command")
    if not command or not _is_strings(command):
        raise ConfigError(f"{owner}.patrols의 {name}은 command가 비어 있지 않은 문자열 리스트여야 합니다: {path}")
    limit = raw.get("max_issues", DEFAULT_PATROL_ISSUES)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ConfigError(f"{owner}.patrols의 {name}은 max_issues가 1 이상의 정수여야 합니다: {path}")
    return Patrol(name, raw["repo"], at, until, tuple(command), limit)


def _parse_agent(name: str, raw: object, path: Path) -> AgentSettings:
    if not _AGENT_NAME_RE.match(name) or not isinstance(raw, dict):
        raise ConfigError(f"에이전트는 [영문소문자 이름] 테이블이어야 합니다 (현재: {name!r}): {path}")

    def strings(key: str) -> tuple[str, ...]:
        value = raw.get(key, [])
        if not _is_strings(value):
            raise ConfigError(f"{name}.{key}는 문자열 리스트여야 합니다: {path}")
        return tuple(value)

    texts = {key: raw.get(key, default) for key, default in (("title", name), ("model", "sonnet"), ("hard_model", "opus"), ("followup_every", "6h"))}
    for key, value in texts.items():
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{name}.{key}는 비어 있지 않은 문자열이어야 합니다: {path}")
    every = _DURATION_RE.match(texts["followup_every"])
    if every is None:
        raise ConfigError(f"{name}.followup_every는 '30m'이나 '6h'처럼 적습니다: {path}")
    wake_on = strings("wake_on") or DEFAULT_WAKE_ON
    unknown = [kind for kind in wake_on if kind not in EVENT_KINDS]
    if unknown:
        raise ConfigError(f"{name}.wake_on은 {', '.join(EVENT_KINDS)} 중에서 고릅니다 (현재: {', '.join(unknown)}): {path}")
    repos = strings("repos")
    raw_patrols = raw.get("patrols", [])
    if not isinstance(raw_patrols, list):
        raise ConfigError(f"{name}의 점검은 [[{name}.patrols]]로 적습니다: {path}")
    patrols = tuple(_parse_patrol(name, item, repos, path) for item in raw_patrols)
    if len({patrol.name for patrol in patrols}) != len(patrols):
        raise ConfigError(f"{name}.patrols의 name이 겹칩니다: {path}")
    if (PATROL in wake_on) != bool(patrols):
        raise ConfigError(f"{name}.wake_on의 {PATROL}과 [[{name}.patrols]]는 함께 적습니다: {path}")
    enabled = raw.get("enabled", False)
    limit = raw.get("max_runs_per_day", 20)
    if not isinstance(enabled, bool) or not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ConfigError(f"{name}.enabled는 true/false, max_runs_per_day는 1 이상의 정수여야 합니다: {path}")
    runner = raw.get("runner")
    if runner is not None and runner not in RUNNER_CHOICES:
        raise ConfigError(f"{name}.runner는 {', '.join(RUNNER_CHOICES)} 중 하나여야 합니다: {path}")
    return AgentSettings(
        name=name,
        title=texts["title"],
        enabled=enabled,
        repos=repos,
        model=texts["model"],
        hard_model=texts["hard_model"],
        wake_on=wake_on,
        followup_every=timedelta(minutes=int(every[1]) * (60 if every[2] == "h" else 1)),
        max_runs_per_day=limit,
        read_dirs=tuple(Path(item).expanduser() for item in strings("read_dirs")),
        patrols=patrols,
        runner=runner,
    )


def load_agents() -> list[AgentSettings]:
    path = agents_config_dir() / "agents.toml"
    if not path.exists():
        return []
    return [_parse_agent(name, raw, path) for name, raw in read_toml(path).items()]


def find_agent(name: str) -> AgentSettings:
    found = next((agent for agent in load_agents() if agent.name == name), None)
    if found is None:
        raise ConfigError(f"등록되지 않은 에이전트입니다: {name} ({agents_config_dir() / 'agents.toml'})")
    return found


def switch_agent(name: str, enabled: bool) -> None:
    find_agent(name)
    path = agents_config_dir() / "agents.toml"
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.split("#")[0].strip() == f"[{name}]")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    setting = f"enabled = {'true' if enabled else 'false'}"
    current = next((i for i in range(start + 1, end) if re.match(r"\s*enabled\s*=", lines[i])), None)
    if current is None:
        lines.insert(start + 1, setting)
    else:
        lines[current] = setting
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def answers_questions(agents: Sequence[AgentSettings], repo_slug: str) -> bool:
    return any(agent.enabled and QUESTION in agent.wake_on and repo_slug in agent.repos for agent in agents)


@contextlib.contextmanager
def agent_lock(name: str, *, wait: bool) -> Iterator[bool]:
    path = agent_state_dir(name) / "lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _book_path(name: str) -> Path:
    return agent_state_dir(name) / "book.json"


def load_book(name: str) -> Book:
    path = _book_path(name)
    if not path.exists():
        return Book()
    raw = load_json(path)
    if raw is None:
        raise ConfigError(f"에이전트 기록을 읽을 수 없습니다: {path}")
    return Book(**raw)


def save_book(name: str, book: Book) -> None:
    path = _book_path(name)
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps(book.__dict__, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    draft.replace(path)


def record_run(name: str, entry: dict[str, Any]) -> None:
    with (agent_state_dir(name) / "runs.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_runs(name: str) -> list[dict[str, Any]]:
    path = agent_state_dir(name) / "runs.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _local_day(moment: datetime) -> str:
    return moment.astimezone().date().isoformat()


def runs_on(runs: Sequence[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    today = _local_day(now)
    return [run for run in runs if "model" in run and (at := parse_iso_utc(str(run.get("at", "")))) and _local_day(at) == today]


def held_followups(gh: GitHubClient, repo_slug: str, owner: str) -> list[Issue]:
    held = gh.list_issues(repo_slug, labels=[FOLLOWUP_LABEL], state="open")
    return [
        issue for issue in held
        if issue.author == owner and current_stage(issue.labels) is None and HUMAN_LABEL not in issue.labels and "baton:land" not in issue.labels
    ]


def main_verdict(checks: Sequence[CheckRunInfo], required: Sequence[str]) -> bool | None:
    latest = latest_checks_by_name(checks)
    results = [latest[name].conclusion if name in latest else "" for name in required]
    if any(result in FAILED for result in results):
        return False
    return True if results and all(result in PASSED for result in results) else None


def _broken_main_event(gh: GitHubClient, book: Book, repo: WatchedRepo) -> Event | None:
    if not repo.required_checks:
        return None
    sha = gh.branch_head(repo.slug, "main")
    verdict = main_verdict(gh.commit_checks(repo.slug, sha), repo.required_checks)
    known = book.broken_mains.get(repo.slug)
    if verdict is True:
        book.broken_mains.pop(repo.slug, None)
    if verdict is not False:
        return None
    if known is not None:
        fixing = int(known.get("issue") or 0)
        if known.get("sha") == sha or (fixing and gh.get_issue_progress(repo.slug, fixing).state.upper() == "OPEN"):
            return None
    book.broken_mains[repo.slug] = {"sha": sha, "issue": 0}
    return Event(MAIN_BROKEN, repo.slug)


def _question_event(book: Book, repo: WatchedRepo) -> Event | None:
    prefix = f"{repo.slug}#"
    asking = [issue.number for issue in repo.issues if {IMPL_LABEL, HUMAN_LABEL} <= set(issue.labels) and issue.author == repo.owner]
    for ticket in [key for key in book.questions if key.startswith(prefix)]:
        if int(ticket.removeprefix(prefix)) not in asking:
            del book.questions[ticket]
    for number in sorted(asking):
        tries = book.questions.get(f"{prefix}{number}", 0)
        if tries < MAX_QUESTION_TRIES:
            book.questions[f"{prefix}{number}"] = tries + 1
            return Event(QUESTION, repo.slug, number)
    return None


def _followup_event(gh: GitHubClient, agent: AgentSettings, book: Book, repo: WatchedRepo, now: datetime) -> Event | None:
    held = [issue.number for issue in held_followups(gh, repo.slug, repo.owner)]
    book.reviewed[repo.slug] = [number for number in book.reviewed.get(repo.slug, []) if number in held]
    undecided = [number for number in held if number not in book.reviewed[repo.slug]]
    if not undecided:
        return None
    last = parse_iso_utc(book.followup_at.get(repo.slug, ""))
    nothing_new = set(undecided) <= set(book.offered.get(repo.slug, []))
    if nothing_new and last is not None and now - last < agent.followup_every:
        return None
    book.offered[repo.slug] = undecided
    book.followup_at[repo.slug] = now.isoformat()
    return Event(FOLLOWUP, repo.slug)


def _patrol_event(agent: AgentSettings, book: Book, now: datetime) -> Event | None:
    today, clock = _local_day(now), now.astimezone().time()
    for patrol in agent.patrols:
        if patrol.at <= clock < patrol.until and book.patrolled_on.get(patrol.name) != today:
            book.patrolled_on[patrol.name] = today
            return Event(PATROL, patrol.repo_slug, patrol=patrol.name)
    return None


def _next_event(gh: GitHubClient, agent: AgentSettings, book: Book, repos: Sequence[WatchedRepo], now: datetime) -> Event | None:
    mine = [repo for repo in repos if repo.slug in agent.repos]
    if MAIN_BROKEN in agent.wake_on:
        for repo in mine:
            if event := _broken_main_event(gh, book, repo):
                return event
    if QUESTION in agent.wake_on:
        for repo in mine:
            if event := _question_event(book, repo):
                return event
    if FOLLOWUP in agent.wake_on:
        for repo in mine:
            if event := _followup_event(gh, agent, book, repo, now):
                return event
    return _patrol_event(agent, book, now)


def spawn_agent(agent: AgentSettings, event: Event) -> None:
    command = [str(BATON_ROOT / "bin" / "baton"), "agents", "run", agent.name, event.kind, event.repo_slug, "--issue", str(event.number)]
    if event.patrol:
        command += ["--patrol", event.patrol]
    with (agent_state_dir(agent.name) / "last-run.log").open("w", encoding="utf-8") as log:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def _wake(gh: GitHubClient, agent: AgentSettings, repos: Sequence[WatchedRepo], now: datetime) -> None:
    with agent_lock(agent.name, wait=False) as free:
        if not free:
            return
        book = load_book(agent.name)
        if len(runs_on(load_runs(agent.name), now)) >= agent.max_runs_per_day:
            if book.limit_alerted_on != _local_day(now):
                alert.show_popup(f"{agent.title}가 오늘 {agent.max_runs_per_day}번을 다 썼습니다", "새 질문은 20분 뒤에 화면에 알립니다. 내일 다시 시작합니다.", None)
                book.limit_alerted_on = _local_day(now)
                save_book(agent.name, book)
            return
        event = _next_event(gh, agent, book, repos, now)
        save_book(agent.name, book)
    if event is not None:
        spawn_agent(agent, event)


def wake_agents(gh: GitHubClient, agents: Sequence[AgentSettings], repos: Sequence[WatchedRepo], err: TextIO, now: datetime | None = None) -> None:
    for agent in agents:
        if not agent.enabled:
            continue
        try:
            _wake(gh, agent, repos, now or datetime.now(timezone.utc))
        except (ExternalCommandError, ConfigError, OSError, ValueError) as exc:
            err.write(f"경고: {agent.title}를 깨우지 못했습니다: {exc}\n")


def _token_text(runs: Sequence[dict[str, Any]]) -> str:
    fresh = sum(int(run.get("input", 0)) + int(run.get("output", 0)) for run in runs)
    cached = sum(int(run.get("cached", 0)) for run in runs)
    return f"토큰 {fresh:,} (다시 읽은 것 {cached:,})"


def report_lines(now: datetime | None = None, *, detail: bool = False) -> list[str]:
    try:
        agents = load_agents()
    except ConfigError as exc:
        return [f"경고: {exc}"]
    lines: list[str] = []
    for agent in agents:
        runs = load_runs(agent.name)
        today = runs_on(runs, now or datetime.now(timezone.utc))
        lines.append(f"{agent.title}({agent.name}): {'켜짐' if agent.enabled else '꺼짐'} · 오늘 {len(today)}/{agent.max_runs_per_day}번 · {_token_text(today)}")
        if detail:
            lines.append(f"  맡은 저장소: {', '.join(agent.repos) or '없음'}")
            for run in [run for run in runs if run.get("did")][-RECENT_ACTIONS:]:
                at = parse_iso_utc(str(run.get("at", "")))
                lines.append(f"  {at.astimezone():%m-%d %H:%M} {run['did']}" if at else f"  {run['did']}")
    return lines

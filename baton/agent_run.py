from __future__ import annotations

import json
import subprocess
import textwrap
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence, TextIO

from baton import alert
from baton.agents import (
    FOLLOWUP,
    FOLLOWUP_LABEL,
    HUMAN_LABEL,
    MAIN_BROKEN,
    MAX_QUESTION_TRIES,
    PATROL,
    QUESTION,
    AgentSettings,
    Event,
    Patrol,
    agent_lock,
    agent_state_dir,
    agents_config_dir,
    held_followups,
    load_book,
    main_verdict,
    load_runs,
    record_run,
    save_book,
)
from baton.alert import alert_waiting_question, read_question
from baton.answer import answer_ticket
from baton.config import ConfigError, load_projects, load_repo_config
from baton.github import Comment, ExternalCommandError, GitClient, GitHubClient, Issue
from baton.issue import NO_RISK, VALID_KINDS, VALID_SIZES, create_issue_from_file, lint_issue, risk_of
from baton.landing import IMPL_LABEL, LAND_LABEL
from baton.redact import redact_secrets
from baton.ticket_state import STAGE_LABELS

ASK_TIMEOUT = timedelta(minutes=15)
PATROL_TIMEOUT = timedelta(minutes=90)
PATROL_BUSY_EXIT = 75
PATROL_LIMIT = 30_000
MAX_COST_USD = 3
BODY_LIMIT = 12_000
HELD_BODY_LIMIT = 4_000
COMMENT_LIMIT = 3_000
LOG_LIMIT = 6_000
RECENT_COMMENTS = 5
NOTE_LIMIT = 200
HELD_BATCH = 10
READ_ONLY_TOOLS = "Read,Grep,Glob"
HARD = "opus"
LEAVE = "user"
HARD_PROMPT = "너는 이어받은 더 큰 모델이다. 다시 넘기지 말고 직접 정한다."

Ask = Callable[[AgentSettings, str, str, str, dict[str, Any], Path], tuple[dict[str, Any], dict[str, int]]]


@dataclass(frozen=True)
class Desk:
    gh: GitHubClient
    agent: AgentSettings
    repo_path: Path
    repo_slug: str
    owner: str
    checkout: Path
    ask: Ask
    issues_root: Path | None = None

    def sign(self, text: str) -> str:
        return redact_secrets(f"[{self.agent.title}] {text}")

    def note(self, did: str) -> None:
        record_run(self.agent.name, {"at": datetime.now(timezone.utc).isoformat(), "did": textwrap.shorten(did, NOTE_LIMIT, placeholder="…")})

    def decide(self, event: Event, material: str, schema: dict[str, Any], *, hard: bool = False) -> dict[str, Any]:
        model = self.agent.hard_model if hard else self.agent.model
        prompt = agent_prompt(self.agent.name) + (f"\n\n{HARD_PROMPT}" if hard else "")
        decision, usage = self.ask(self.agent, model, prompt, redact_secrets(material), schema, self.checkout)
        record_run(
            self.agent.name,
            {"at": datetime.now(timezone.utc).isoformat(), "event": f"{event.kind} {event.repo_slug}#{event.number}", "model": model, **usage},
        )
        return decision


def agent_prompt(name: str) -> str:
    paths = [agents_config_dir() / "common.md", agents_config_dir() / f"{name}.md"]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise ConfigError(f"에이전트 지시문이 없습니다: {', '.join(missing)}")
    return "\n\n".join(path.read_text(encoding="utf-8").strip() for path in paths)


def ask_claude(
    agent: AgentSettings, model: str, prompt: str, material: str, schema: dict[str, Any], cwd: Path
) -> tuple[dict[str, Any], dict[str, int]]:
    command = [
        "claude", "-p", "--model", model, "--output-format", "json", "--json-schema", json.dumps(schema, ensure_ascii=False),
        "--system-prompt", prompt, "--tools", READ_ONLY_TOOLS, "--setting-sources", "", "--strict-mcp-config",
        "--disable-slash-commands", "--no-session-persistence", "--max-budget-usd", str(MAX_COST_USD),
    ]
    for folder in agent.read_dirs:
        command += ["--add-dir", str(folder)]
    try:
        done = subprocess.run(command, input=material, cwd=cwd, capture_output=True, text=True, timeout=ASK_TIMEOUT.total_seconds())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExternalCommandError(command[:4], 1, str(exc)) from exc
    try:
        reply = json.loads(done.stdout)
    except json.JSONDecodeError as exc:
        raise ExternalCommandError(command[:4], done.returncode, done.stderr or done.stdout[-500:]) from exc
    decision = reply.get("structured_output") if isinstance(reply, dict) else None
    if not isinstance(decision, dict) or reply.get("is_error"):
        raise ExternalCommandError(command[:4], done.returncode, str(reply)[:500])
    usage = reply.get("usage") or {}
    return decision, {
        "input": int(usage.get("input_tokens", 0)) + int(usage.get("cache_creation_input_tokens", 0)),
        "cached": int(usage.get("cache_read_input_tokens", 0)),
        "output": int(usage.get("output_tokens", 0)),
    }


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _text(description: str) -> dict[str, str]:
    return {"type": "string", "description": description}


def _choice(actions: Sequence[str], hard: bool) -> dict[str, Any]:
    return {"type": "string", "enum": [action for action in actions if not (hard and action == HARD)]}


def question_schema(hard: bool) -> dict[str, Any]:
    return _object({
        "action": _choice(("answer", HARD, LEAVE), hard),
        "choice": _text("answer면 고른 안을 한두 문장으로. 아니면 빈 문자열"),
        "reason": _text("근거. 확인한 파일과 ADR을 적는다. opus나 user면 넘기는 이유"),
        "verify": _text("answer면 세션이 할 검증. 아니면 빈 문자열"),
        "undo": _text("answer면 되돌리는 법. 아니면 빈 문자열"),
    })


def followup_schema(hard: bool) -> dict[str, Any]:
    decision = _object({
        "number": {"type": "integer"},
        "action": _choice(("start", "close", "merge", HARD, LEAVE), hard),
        "reason": _text("이유 한두 문장. user면 사용자가 할 일"),
        "note": _text("start면 원인과 고칠 위치, 정한 것. merge면 합칠 이슈에 더할 내용. 아니면 빈 문자열"),
        "into": {"type": "integer", "description": "merge면 합칠 이슈 번호. 자료에 있는 보류나 대기 이슈만 된다. 아니면 0"},
    })
    return _object({"decisions": {"type": "array", "items": decision}})


def main_schema(hard: bool) -> dict[str, Any]:
    return _object({
        "action": _choice(("revert", "fix", "none", HARD, LEAVE), hard),
        "reason": _text("근거가 된 로그와 커밋. none이면 고칠 것이 없는 이유"),
        "title": _text("revert나 fix면 20자 이내 명사형 이슈 제목"),
        "goal": _text("revert나 fix면 무엇이 깨졌고 무엇을 할지. revert면 되돌릴 PR 번호"),
        "criteria": _text("revert나 fix면 예/아니오로 판정할 수락 기준 한 줄"),
        "size": {"type": "string", "enum": list(VALID_SIZES)},
    })


def patrol_schema(risks: Sequence[str] | None, max_issues: int) -> dict[str, Any]:
    issue = _object({
        "title": _text("20자 이내 명사형 이슈 제목"),
        "goal": _text("무엇이 문제이고 무엇을 할지"),
        "criteria": {"type": "array", "items": _text("예/아니오로 판정할 수락 기준 한 줄")},
        "facts": _text("근거가 된 값, 재는 명령, 원인 파일과 줄, 고칠 방향, 지켜야 할 기능"),
        "size": {"type": "string", "enum": list(VALID_SIZES)},
        "risk": {"type": "string", "enum": [NO_RISK, *(risk for risk in risks or () if risk != NO_RISK)]},
    })
    return _object({
        "reason": _text("이슈를 쓴 이유나 쓰지 않은 이유 한두 문장"),
        "issues": {"type": "array", "items": issue, "maxItems": max_issues},
    })


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}\n(뒤 {len(text) - limit}자 줄임)"


def _question_material(repo_slug: str, issue: Issue, comments: Sequence[Comment]) -> str:
    asked = max((i for i, comment in enumerate(comments) if read_question(comment.body)), default=None)
    earlier = comments[:asked][-RECENT_COMMENTS:] if asked is not None else comments[-RECENT_COMMENTS:]
    parts = [f"세션이 이슈 {repo_slug}#{issue.number}에서 물었다. 답을 정한다.", f"# {issue.title}", _cut(issue.body, BODY_LIMIT)]
    parts += [f"## 앞선 댓글\n{_cut(comment.body, COMMENT_LIMIT)}" for comment in earlier]
    if asked is not None:
        parts += [f"## 질문\n{_cut(comments[asked].body, BODY_LIMIT)}"]
        parts += [f"## 질문 뒤 댓글\n{_cut(comment.body, COMMENT_LIMIT)}" for comment in comments[asked + 1 :]]
    return "\n\n".join(parts)


def answer_question(desk: Desk, event: Event) -> None:
    issue = desk.gh.get_issue(desk.repo_slug, event.number)
    if issue.author != desk.owner or HUMAN_LABEL not in issue.labels or issue.state.upper() != "OPEN":
        return
    comments = [comment for comment in desk.gh.list_comments(desk.repo_slug, event.number) if comment.author == desk.owner]
    material = _question_material(desk.repo_slug, issue, comments)
    decision = desk.decide(event, material, question_schema(False))
    if decision["action"] == HARD:
        decision = desk.decide(event, material, question_schema(True), hard=True)
    if decision["action"] == "answer" and decision["choice"].strip():
        text = desk.sign(f"{decision['choice']}\n\n근거: {decision['reason']}\n검증 방법: {decision['verify']}\n되돌리는 법: {decision['undo']}")
        refused = answer_ticket(desk.gh, desk.repo_slug, event.number, text)
        desk.note(f"#{event.number} 답하지 않음: {refused}" if refused else f"#{event.number} 질문에 답함: {decision['choice']}")
        return
    book = load_book(desk.agent.name)
    book.questions[f"{desk.repo_slug}#{event.number}"] = MAX_QUESTION_TRIES
    save_book(desk.agent.name, book)
    desk.gh.add_comment(desk.repo_slug, event.number, desk.sign(f"사용자에게 남깁니다. {decision['reason']}"))
    desk.note(f"#{event.number} 질문을 사용자에게 남김: {decision['reason']}")
    alert_waiting_question(desk.gh, desk.repo_slug, issue, desk.repo_path.name, issues_root=desk.issues_root)


def _followup_material(desk: Desk, batch: Sequence[Issue], waiting: Sequence[Issue]) -> str:
    parts = [f"{desk.repo_slug}의 보류 이슈를 하나씩 정한다. 아래 '정할 이슈'마다 결정을 하나씩 낸다."]
    if waiting:
        parts.append("## 이미 시작했거나 대기 중인 이슈\n" + "\n".join(f"- #{issue.number} {issue.title} ({', '.join(issue.labels)})" for issue in waiting))
    rejected = desk.gh.rejected_titles(desk.repo_slug)
    if rejected:
        parts.append("## 하지 않기로 하고 닫은 이슈\n" + "\n".join(f"- {title}" for title in rejected))
    parts += [f"## 정할 이슈 #{issue.number} {issue.title}\n{_cut(issue.body, HELD_BODY_LIMIT)}" for issue in batch]
    return "\n\n".join(parts)


def _with_note(body: str, title: str, note: str) -> str:
    if not note.strip():
        return body
    heading = f"## {title}가 확인한 것"
    opening = "" if heading in body.splitlines() else f"{heading}\n"
    return f"{body.rstrip()}\n\n{opening}{note.strip()}\n"


def _apply_followup(desk: Desk, issue: Issue, decision: dict[str, Any], mergeable: dict[int, Issue]) -> str:
    gh, slug, number = desk.gh, desk.repo_slug, issue.number
    action, reason, note = decision["action"], decision["reason"], redact_secrets(decision["note"])
    if action == "start":
        body = _with_note(issue.body, desk.agent.title, note)
        lint = lint_issue(body, allowed_risks=load_repo_config(desk.repo_path).issue_risks)
        if not lint.ok:
            return f"형식 검사에 걸려 시작하지 못했습니다: {'; '.join(lint.errors)}"
        if body != issue.body:
            gh.edit_issue_body(slug, number, body)
        gh.add_comment(slug, number, desk.sign(f"시작합니다. {reason}"))
        gh.edit_issue_labels(slug, number, add=["baton:ready"])
        desk.note(f"#{number} 시작시킴: {reason}")
        return ""
    if action == "close":
        gh.add_comment(slug, number, desk.sign(f"닫습니다. {reason}"))
        gh.close_issue(slug, number, not_planned=True)
        mergeable.pop(number, None)
        desk.note(f"#{number} 닫음: {reason}")
        return ""
    if action == "merge":
        target = mergeable.get(int(decision["into"]))
        if target is None or target.number == number:
            return f"합칠 이슈 #{decision['into']}이 보류나 대기 중이 아닙니다"
        merged = replace(target, body=_with_note(target.body, desk.agent.title, f"#{number}에서 합침: {note or issue.title}"))
        gh.edit_issue_body(slug, target.number, merged.body)
        mergeable[target.number] = merged
        mergeable.pop(number, None)
        gh.add_comment(slug, number, desk.sign(f"#{target.number}에 합치고 닫습니다. {reason}"))
        gh.close_issue(slug, number, not_planned=True)
        desk.note(f"#{number}을 #{target.number}에 합침: {reason}")
        return ""
    return reason


def review_followups(desk: Desk, event: Event) -> None:
    held = held_followups(desk.gh, desk.repo_slug, desk.owner)
    book = load_book(desk.agent.name)
    done = book.reviewed.setdefault(desk.repo_slug, [])
    batch = {issue.number: issue for issue in [issue for issue in held if issue.number not in done][:HELD_BATCH]}
    if not batch:
        return
    waiting = [issue for label in STAGE_LABELS for issue in desk.gh.list_issues(desk.repo_slug, labels=[label], state="open") if issue.author == desk.owner]
    mergeable = {issue.number: issue for issue in [*held, *waiting] if not {IMPL_LABEL, LAND_LABEL} & set(issue.labels)}

    def picked(reply: dict[str, Any], among: dict[int, Issue]) -> dict[int, dict[str, Any]]:
        return {int(item["number"]): item for item in reply["decisions"] if int(item["number"]) in among}

    decisions = picked(desk.decide(event, _followup_material(desk, list(batch.values()), waiting), followup_schema(False)), batch)
    hard = {
        number: batch[number] for number, item in decisions.items()
        if item["action"] == HARD or (item["action"] != LEAVE and risk_of(batch[number].body) != NO_RISK)
    }
    if hard:
        for number in hard:
            del decisions[number]
        decisions.update(picked(desk.decide(event, _followup_material(desk, list(hard.values()), waiting), followup_schema(True), hard=True), hard))
    left: list[str] = []
    merges_first = sorted(decisions.items(), key=lambda item: item[1]["action"] != "merge")
    for number, decision in merges_first:
        issue = mergeable.get(number, batch[number])
        try:
            reason = _apply_followup(desk, issue, decision, mergeable)
            if reason:
                desk.gh.add_comment(desk.repo_slug, number, desk.sign(f"사용자에게 남깁니다. {reason}"))
                desk.note(f"#{number} 사용자에게 남김: {reason}")
                left.append(f"#{number} {batch[number].title}")
        except ExternalCommandError as exc:
            desk.note(f"#{number} 처리 실패: {exc}")
            continue
        done.append(number)
        save_book(desk.agent.name, book)
    if left:
        alert.show_popup(f"{desk.agent.title}가 이슈 {len(left)}건을 남겼습니다", "\n".join(left), None)


def _main_material(desk: Desk, sha: str, required: Sequence[str], git: GitClient) -> str:
    lines: list[str] = []
    for merged_sha, title in git.recent_merges(desk.checkout):
        verdict = main_verdict(desk.gh.commit_checks(desk.repo_slug, merged_sha), required)
        state = {True: "통과", False: "실패", None: "결과 없음"}[verdict]
        lines.append(f"- {merged_sha[:9]} [{state}] {title}")
        if verdict is True:
            break
        lines += [f"  - {path}" for path in git.changed_files(desk.checkout, merged_sha)[:30]]
    logs = [desk.gh.failed_log(desk.repo_slug, run_id)[-LOG_LIMIT:] for run_id in desk.gh.failed_runs(desk.repo_slug, sha)[:2]]
    return "\n\n".join([
        f"{desk.repo_slug} main의 필수 검사({', '.join(required)})가 {sha[:9]}에서 깨졌다. 원인을 가려 할 일을 정한다.",
        "## 최근 머지와 바뀐 파일 (새것부터 마지막 통과까지)\n" + "\n".join(lines),
        *(f"## 실패한 로그의 끝\n{log}" for log in logs),
    ])


def fix_main(desk: Desk, event: Event, git: GitClient) -> None:
    required = load_repo_config(desk.repo_path).checks.required
    sha = desk.gh.branch_head(desk.repo_slug, "main")
    if main_verdict(desk.gh.commit_checks(desk.repo_slug, sha), required) is not False:
        return
    material = _main_material(desk, sha, required, git)
    decision = desk.decide(event, material, main_schema(False))
    if decision["action"] == HARD:
        decision = desk.decide(event, material, main_schema(True), hard=True)
    if decision["action"] == "none":
        desk.note(f"깨진 main {sha[:9]}: 고칠 것 없음. {decision['reason']}")
        return
    if decision["action"] == LEAVE:
        desk.note(f"깨진 main {sha[:9]}을 사용자에게 남김: {decision['reason']}")
        alert.show_popup(f"main이 깨졌습니다 · {desk.repo_slug}", decision["reason"], None)
        return
    draft = agent_state_dir(desk.agent.name) / "issue-draft.md"
    sections = {
        "종류": VALID_KINDS[0],
        "목표": decision["goal"],
        "수락 기준": f"- [ ] {' '.join(decision['criteria'].split())}\n- [ ] 필수 검사({', '.join(required)})가 통과한다 — 증거: 검사 결과",
        "아는 정보와 제약": f"{desk.agent.title}가 올렸다. {decision['reason']}",
        "재현": f"재현함: main {sha}의 필수 검사 실패",
        "크기": decision["size"],
        "위험": "없음",
    }
    draft.write_text(redact_secrets("\n\n".join([f"# {decision['title']}", *(f"## {name}\n{text}" for name, text in sections.items())]) + "\n"), encoding="utf-8")
    ref, lint = create_issue_from_file(desk.gh, str(desk.repo_path), draft, runner=desk.agent.runner)
    if not lint.ok:
        desk.note(f"깨진 main 이슈를 올리지 못함: {'; '.join(lint.errors)}")
        alert.show_popup(f"main이 깨졌습니다 · {desk.repo_slug}", decision["reason"], None)
        return
    book = load_book(desk.agent.name)
    book.broken_mains[desk.repo_slug] = {"sha": sha, "issue": ref.number}
    save_book(desk.agent.name, book)
    desk.note(f"깨진 main {sha[:9]}: #{ref.number} 시작시킴. {decision['reason']}")


def _run_patrol(command: Sequence[str], checkout: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, cwd=checkout, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PATROL_TIMEOUT.total_seconds())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExternalCommandError(list(command), 1, str(exc)) from exc


def _note_once_a_day(desk: Desk, did: str) -> None:
    today = datetime.now().astimezone().date()
    said = [run for run in load_runs(desk.agent.name) if run.get("did") == did]
    if not said or datetime.fromisoformat(said[-1]["at"]).astimezone().date() != today:
        desk.note(did)


def _patrol_material(desk: Desk, patrol: Patrol, found: str) -> str:
    known = {issue.number: issue for label in (FOLLOWUP_LABEL, *STAGE_LABELS) for issue in desk.gh.list_issues(desk.repo_slug, labels=[label], state="open") if issue.author == desk.owner}
    rejected = desk.gh.rejected_titles(desk.repo_slug)
    parts = [f"{desk.repo_slug}의 정기 점검 `{patrol.name}` 결과다. 이슈로 쓸 것이 있는지 정한다. 최대 {patrol.max_issues}건이고 없으면 빈 목록이다.", f"## 점검 결과\n{_cut(found, PATROL_LIMIT)}"]
    if known:
        parts.append("## 이미 열린 이슈 (겹치면 쓰지 않는다)\n" + "\n".join(f"- #{issue.number} {issue.title}" for issue in known.values()))
    if rejected:
        parts.append("## 하지 않기로 하고 닫은 이슈\n" + "\n".join(f"- {title}" for title in rejected))
    return "\n\n".join(parts)


def run_patrol(desk: Desk, event: Event) -> None:
    patrol = next((patrol for patrol in desk.agent.patrols if (patrol.name, patrol.repo_slug) == (event.patrol, event.repo_slug)), None)
    if patrol is None:
        raise ConfigError(f"{desk.agent.name}에 없는 점검입니다: {event.patrol} ({event.repo_slug})")
    done = _run_patrol(patrol.command, desk.checkout)
    if done.returncode == PATROL_BUSY_EXIT:
        book = load_book(desk.agent.name)
        book.patrolled_on.pop(patrol.name, None)
        save_book(desk.agent.name, book)
        _note_once_a_day(desk, f"점검 {patrol.name} 미룸: PC가 바쁩니다")
        return
    if done.returncode != 0:
        alert.show_popup(f"{desk.agent.title}의 점검 {patrol.name}이 실패했습니다", redact_secrets((done.stderr or done.stdout)[-NOTE_LIMIT:]), None)
        raise ExternalCommandError(list(patrol.command), done.returncode, done.stderr[-LOG_LIMIT:])
    if not done.stdout.strip():
        desk.note(f"점검 {patrol.name}: 알릴 것 없음")
        return
    risks = load_repo_config(desk.repo_path).issue_risks
    decision = desk.decide(event, _patrol_material(desk, patrol, done.stdout), patrol_schema(risks, patrol.max_issues))
    for item in decision["issues"][:patrol.max_issues]:
        _hold_patrol_issue(desk, item)
    if not decision["issues"]:
        desk.note(f"점검 {patrol.name}: 이슈 없음. {decision['reason']}")


def _hold_patrol_issue(desk: Desk, item: dict[str, Any]) -> None:
    draft = agent_state_dir(desk.agent.name) / "issue-draft.md"
    sections = {
        "종류": "chore",
        "목표": item["goal"],
        "수락 기준": "\n".join(f"- [ ] {' '.join(line.split())}" for line in item["criteria"]),
        "아는 정보와 제약": f"{desk.agent.title}가 올렸다. {item['facts']}",
        "크기": item["size"],
        "위험": item["risk"],
    }
    draft.write_text(redact_secrets("\n\n".join([f"# {item['title']}", *(f"## {name}\n{text}" for name, text in sections.items())]) + "\n"), encoding="utf-8")
    ref, lint = create_issue_from_file(desk.gh, str(desk.repo_path), draft, hold=True, runner=desk.agent.runner)
    desk.note(f"보류 이슈 #{ref.number} 올림: {item['title']}" if lint.ok else f"이슈를 올리지 못함: {'; '.join(lint.errors)}")


def run_agent(
    agent: AgentSettings, event: Event, out: TextIO, *, gh: GitHubClient | None = None, git: GitClient | None = None, ask: Ask = ask_claude,
    issues_root: Path | None = None,
) -> None:
    gh, git = gh or GitHubClient(), git or GitClient()
    if event.repo_slug not in agent.repos:
        raise ConfigError(f"{agent.name}가 맡은 저장소가 아닙니다: {event.repo_slug}")
    with agent_lock(agent.name, wait=True):
        repo_path = next((entry.path for entry in load_projects() if entry.path.exists() and gh.resolve_repo_slug(entry.path) == event.repo_slug), None)
        if repo_path is None:
            raise ConfigError(f"baton에 등록된 저장소가 아닙니다: {event.repo_slug}")
        checkout = agent_state_dir(agent.name) / "checkout" / event.repo_slug.replace("/", "__")
        desk = Desk(gh, agent, repo_path, event.repo_slug, gh.get_repo_owner(event.repo_slug), checkout, ask, issues_root)
        try:
            git.refresh_checkout(repo_path, checkout)
            if event.kind == QUESTION:
                answer_question(desk, event)
            elif event.kind == FOLLOWUP:
                review_followups(desk, event)
            elif event.kind == MAIN_BROKEN:
                fix_main(desk, event, git)
            elif event.kind == PATROL:
                run_patrol(desk, event)
        except (ExternalCommandError, ConfigError) as exc:
            desk.note(f"{event.kind} 실패: {exc}")
            raise
    out.write("끝\n")

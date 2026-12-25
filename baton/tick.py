from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import re
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence, TextIO

from baton.config import (
    BATON_ROOT,
    ConfigError,
    MATT_MODE,
    ORCA_LABEL,
    PLAIN_MODE,
    SESSION_LEAD_MODES,
    LeadConfig,
    MergeConfig,
    ProjectEntry,
    RepoConfig,
    baton_state_dir,
    lead_for_labels,
    load_effective_repo_config,
    load_projects,
)
from baton.flow import ACTIVE_STAGES, STAGE_LABELS, current_stage
from baton.github import ExternalCommandError, GitClient, GitHubClient, Issue, parse_iso_utc
from baton.hc import HcClient, TerminalInfo, format_lead_tab_name, sanitize_terminal_name
from baton.issue import LARGE_SIZE, lint_issue, size_of
from baton.landing import LAND_LABEL, LandingDesk, load_landing, load_landings, relay_note
from baton.lead import _load_json, cleanup_ticket_terminals, ensure_issue_dir, issue_dir_path
from baton.notes import HUMAN_NOTES_MARKER, NOTES_LABEL, NOTES_MISSING_MARKER
from baton.orca import OrcaClient, OrcaSession, forget_session, load_sessions, save_session
from baton.statusboard import redact_secrets

MAX_CONCURRENT_LEADS = 20
WRAP_UP_GRACE = timedelta(minutes=30)
NOTES_MISSING_MESSAGE = f"{NOTES_MISSING_MARKER}\n세션이 '사람이 알 것' 댓글을 남기지 않고 끝났습니다. 배포 때 할 일, 바뀐 동작, 확인하지 못한 것을 PR과 댓글에서 직접 확인하고 baton:notes를 뗍니다."
TICKET_SPACE_TITLE_LIMIT = 20
TICK_STAGES = ("baton:ready", *ACTIVE_STAGES, "baton:ship-wait")
POTETO_TICK_STAGES = ("baton:ready", "baton:impl")
POTETO_RULES_PATH = BATON_ROOT / "roles" / "poteto-rules.md"
MATT_FLOW_PATH = BATON_ROOT / "roles" / "matt-flow.md"
POTETO_PLAYBOOK_RULES_PATH = BATON_ROOT / "roles" / "poteto-playbook-rules.md"
MATT_HEADER = "Matt Pocock 스킬(mattpocock-skills)로 이 이슈를 끝까지 처리한다."
ORCA_RULES_PATH = BATON_ROOT / "roles" / "orca-rules.md"
PLAIN_REVIEW_RULES_PATH = BATON_ROOT / "roles" / "plain-review-rules.md"
PLAIN_HEADER = "이 이슈를 끝까지 처리한다. 방법론 스킬 없이 이슈 본문과 아래 규칙을 따른다."
SESSION_HEADERS = {MATT_MODE: MATT_HEADER, PLAIN_MODE: PLAIN_HEADER}
POTETO_HEADERS = {"claude": "/pstack:poteto-mode", "agy": "/poteto-mode"}
POTETO_HUMAN_ANSWERED_MESSAGE = "사람이 답했다. 이슈 댓글을 읽고 이어서 진행하라"
POTETO_RESUME_NOTE = "이어서 진행, 이슈 댓글과 PR 상태부터 확인"
_POTETO_PLACEHOLDER_RE = re.compile(r"\{(issue|repo|merge_rule|baton)\}")


@dataclass(frozen=True)
class TickDecision:
    ticket: str
    action: str
    reason: str
    repo_path: Path
    issue_number: int
    stage: str
    herdr_space: str | None = None


def default_tick_lock_path() -> Path:
    return baton_state_dir() / "tick.lock"


@contextlib.contextmanager
def _acquire_tick_lock(lock_path: Path | None = None, *, wait: bool = False) -> Iterator[bool]:
    path = lock_path or default_tick_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                yield False
                return
            raise
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _resolve_baton_bin() -> str:
    on_path = shutil.which("baton")
    if on_path:
        return "baton"
    return str(BATON_ROOT / "bin" / "baton")


def _list_issues_by_labels(gh: GitHubClient, repo_slug: str, stage_labels: tuple[str, ...]) -> list[Issue]:
    seen: set[int] = set()
    issues: list[Issue] = []
    for lbl in stage_labels:
        for issue in gh.list_issues(repo_slug, labels=[lbl], state="open"):
            if issue.number not in seen:
                seen.add(issue.number)
                issues.append(issue)
    return issues


def predecessor_wait_reason(gh: GitHubClient, repo_slug: str, issue_number: int, predecessors: Sequence[int]) -> str | None:
    for number in predecessors:
        if number == issue_number:
            return f"선행에 자기 자신(#{number})이 있음"
        try:
            progress = gh.get_issue_progress(repo_slug, number)
        except ExternalCommandError as exc:
            return f"선행 #{number}을 읽지 못함: {exc}"
        if "baton:merged" in progress.labels or (progress.state == "CLOSED" and progress.state_reason == "COMPLETED"):
            continue
        if progress.state == "CLOSED":
            return f"선행 #{number}이 완료 없이 닫힘: 선행 절을 고치거나 그 이슈를 다시 연다"
        return f"선행 #{number} 머지 대기"
    return None


def _collect_live_lead_details(
    hc: HcClient,
    *,
    cleanup_finished: bool = False,
    finished_poteto_out: dict[str, TerminalInfo] | None = None,
) -> dict[str, TerminalInfo]:
    include_finished = cleanup_finished or finished_poteto_out is not None
    lead_by_ticket: dict[str, TerminalInfo] = {}
    for t in hc.ls(all_terminals=include_finished, labels={"harness.role": "lead"}):
        target = t.id or t.name
        if not t.is_live and not include_finished:
            continue
        detail = hc.get(target) if (target and not t.labels) else t
        if detail is None:
            continue
        if not detail.is_live:
            if detail.labels.get("harness.mode") == "poteto":
                tid = detail.labels.get("harness.ticket")
                if tid and finished_poteto_out is not None:
                    finished_poteto_out[tid] = detail
            elif cleanup_finished and target:
                hc.rm(target)
            continue
        tid = detail.labels.get("harness.ticket")
        if tid:
            lead_by_ticket[tid] = detail
    return lead_by_ticket


def _collect_live_leads(hc: HcClient, *, cleanup_finished: bool = False) -> dict[str, str]:
    details = _collect_live_lead_details(hc, cleanup_finished=cleanup_finished)
    return {tid: (info.status or info.state) for tid, info in details.items()}


def _is_active_impl_issue(issue: Issue) -> bool:
    stage = current_stage(issue.labels)
    return stage in ACTIVE_STAGES and "baton:human" not in issue.labels


def load_poteto_rules_template(rules_path: Path | None = None) -> str:
    path = rules_path or POTETO_RULES_PATH
    if not path.is_file():
        raise ConfigError(f"poteto 규칙 파일을 찾을 수 없습니다: {path}")
    return path.read_text(encoding="utf-8").strip()


def build_poteto_merge_rule(repo_cfg: RepoConfig | None = None, *, mode: str = "poteto", size: str = "") -> str:
    merge_cfg = repo_cfg.merge if repo_cfg is not None else MergeConfig()
    required_checks = repo_cfg.checks.required if repo_cfg is not None else []
    if mode != PLAIN_MODE:
        ready = "독립 검증·리뷰가 끝나면"
    elif size == LARGE_SIZE:
        ready = "수락 기준의 증거를 확인하고 독립 리뷰가 끝나면"
    else:
        ready = "수락 기준의 증거를 확인하면"
    if merge_cfg.method == "queue":
        rule = f"{ready} PR을 올리고 바로 아래 land로 넘긴다. land가 머지 큐에 올리고, 필수 검사와 머지는 큐가 한다."
    elif merge_cfg.method == "direct":
        rule = f"{ready} PR을 올리고 바로 아래 land로 넘긴다. 필수 검사가 통과하면 baton이 머지한다."
    else:
        raise ConfigError(f"지원하지 않는 merge.method입니다: {merge_cfg.method!r}")

    if required_checks:
        checks_text = ", ".join(required_checks)
        rule = f"{rule} (필수 검사: {checks_text})"
    return f"{rule} 큐 라벨을 직접 붙이거나 gh pr merge를 쓰지 않고, 머지를 기다리지 않는다."


def _render_poteto_rules(template: str, *, issue_number: int, repo_slug: str, merge_rule: str) -> str:
    values = {
        "issue": str(issue_number),
        "repo": repo_slug,
        "merge_rule": merge_rule,
        "baton": str(BATON_ROOT / "bin" / "baton"),
    }
    return _POTETO_PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], template)


def build_poteto_prompt(
    *,
    repo_slug: str,
    issue: Issue,
    repo_cfg: RepoConfig | None = None,
    rules_path: Path | None = None,
    resume: bool = False,
    mode: str = "poteto",
    agent: str = "claude",
    on_orca: bool = False,
    relay: str = "",
) -> str:
    safe_title = redact_secrets(issue.title)
    safe_body = redact_secrets(issue.body).strip()
    rules_template = load_poteto_rules_template(rules_path)
    size = size_of(issue.body)
    merge_rule = build_poteto_merge_rule(repo_cfg, mode=mode, size=size)
    rendered_rules = _render_poteto_rules(
        rules_template,
        issue_number=issue.number,
        repo_slug=repo_slug,
        merge_rule=merge_rule,
    )
    flow = [MATT_FLOW_PATH.read_text(encoding="utf-8").strip(), ""] if mode == MATT_MODE else []
    playbook_rules = ["", POTETO_PLAYBOOK_RULES_PATH.read_text(encoding="utf-8").strip()] if mode == "poteto" else []
    review_rules = ["", PLAIN_REVIEW_RULES_PATH.read_text(encoding="utf-8").strip()] if mode == PLAIN_MODE and size == LARGE_SIZE else []
    orca_rules = ["", ORCA_RULES_PATH.read_text(encoding="utf-8").strip()] if on_orca else []
    lines = [
        SESSION_HEADERS.get(mode) or POTETO_HEADERS[agent],
        "",
        f"저장소: {repo_slug}",
        f"이슈: #{issue.number} {safe_title}",
        "",
        safe_body or "(본문 없음)",
        "",
        *flow,
        rendered_rules,
        *playbook_rules,
        *review_rules,
        *orca_rules,
    ]
    if resume:
        lines.extend(["", relay or POTETO_RESUME_NOTE])
    return redact_secrets("\n".join(lines) + "\n")


def _poteto_state_path(
    project_name: str,
    issue_number: int,
    *,
    issues_root: Path | None = None,
    create: bool = False,
) -> Path | None:
    if create:
        issue_dir = ensure_issue_dir(project_name, issue_number, issues_root=issues_root)
        return issue_dir / "poteto-state.json"
    issue_dir = issue_dir_path(project_name, issue_number, issues_root=issues_root)
    return issue_dir / "poteto-state.json" if issue_dir.is_dir() else None


def _load_poteto_state(
    project_name: str,
    issue_number: int,
    *,
    issues_root: Path | None = None,
) -> dict[str, object]:
    path = _poteto_state_path(project_name, issue_number, issues_root=issues_root, create=False)
    if path is None:
        return {}
    return _load_json(path) or {}


def _set_poteto_human_blocked(
    project_name: str,
    issue_number: int,
    blocked: bool,
    *,
    issues_root: Path | None = None,
) -> None:
    path = _poteto_state_path(project_name, issue_number, issues_root=issues_root, create=blocked)
    if path is None:
        return
    if not blocked and not path.exists():
        return
    state = _load_json(path) or {}
    if bool(state.get("was_human_blocked")) == blocked:
        return
    state["was_human_blocked"] = blocked
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _is_after_timestamp(candidate: str | None, baseline: object) -> bool:
    cand_dt = parse_iso_utc(candidate) if candidate else None
    if cand_dt is None:
        return False
    base_dt = parse_iso_utc(baseline) if isinstance(baseline, str) else None
    if base_dt is None:
        return True
    return cand_dt > base_dt


def _should_resume_poteto_human_cleared(
    poteto_state: Mapping[str, object],
    latest_unlabeled_at: str | None,
) -> bool:
    if bool(poteto_state.get("was_human_blocked")):
        return True
    return _is_after_timestamp(latest_unlabeled_at, poteto_state.get("last_human_unlabeled_at"))


def _safe_latest_human_unlabeled_at(
    gh: GitHubClient,
    repo_slug: str,
    issue_number: int,
    ticket_id: str,
    err: TextIO,
) -> str | None:
    try:
        return gh.get_latest_unlabeled_at(repo_slug, issue_number, label="baton:human")
    except ExternalCommandError as exc:
        err.write(f"경고: {ticket_id} timeline 조회 실패: {exc}\n")
        return None


def _record_poteto_human_resumed(
    project_name: str,
    issue_number: int,
    latest_unlabeled_at: str | None,
    *,
    issues_root: Path | None = None,
) -> None:
    create = latest_unlabeled_at is not None
    path = _poteto_state_path(project_name, issue_number, issues_root=issues_root, create=create)
    if path is None or (not create and not path.exists()):
        return
    existed = path.exists()
    state = (_load_json(path) or {}) if existed else {}
    changed = False
    if bool(state.get("was_human_blocked")) or not existed:
        state["was_human_blocked"] = False
        changed = True
    if latest_unlabeled_at is not None and _is_after_timestamp(
        latest_unlabeled_at,
        state.get("last_human_unlabeled_at"),
    ):
        state["last_human_unlabeled_at"] = latest_unlabeled_at
        changed = True
    if changed:
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


_POTETO_EXEC_SH: dict[str, str] = {
    "claude": 'm=$1; p=$(cat "$2"); exec claude --model "$m" --dangerously-skip-permissions "$p"',
    "agy": 'm=$1; p=$(cat "$2"); exec agy --model "$m" --mode auto --dangerously-skip-permissions -i "$p"',
}


def build_poteto_command(
    agent: str,
    model: str,
    prompt_path: Path,
) -> list[str]:
    """Run claude or agy with prompt loaded from file via positional args to avoid shell quoting issues."""
    exec_script = _POTETO_EXEC_SH.get(agent)
    if exec_script is None:
        raise ConfigError(f"지원하지 않는 lead.agent입니다: {agent!r}")

    return [
        "sh",
        "-c",
        exec_script,
        "sh",
        model,
        str(prompt_path),
    ]


@dataclass(frozen=True)
class LeadSpace:
    id: str
    per_ticket: bool = False
    placeholder_tab: str | None = None


def _short_title(title: str, limit: int = TICKET_SPACE_TITLE_LIMIT) -> str:
    clean = " ".join(title.split())
    if len(clean) <= limit:
        return clean
    cut = clean[:limit]
    if clean[limit] != " " and " " in cut:
        word_cut = cut[: cut.rindex(" ")]
        if len(word_cut) >= limit // 2:
            cut = word_cut
    return cut.rstrip() + "…"


def ticket_space_name(template: str, issue_number: int, title: str) -> str:
    return " ".join(template.format(number=issue_number, title=_short_title(title)).split())


def ticket_tab_name(title: str) -> str:
    return _short_title(title, TICKET_SPACE_TITLE_LIMIT)


def _ticket_space_prefix(template: str, issue_number: int) -> str:
    head = template.split("{title}", 1)[0]
    return " ".join(head.format(number=issue_number).split())


def _resolve_lead_space(
    hc: HcClient,
    repo_cfg: RepoConfig,
    repo_path: Path,
    issue: Issue,
    shared_space_id: str | None,
    err: TextIO,
) -> LeadSpace | None:
    shared = LeadSpace(shared_space_id) if shared_space_id else None
    template = repo_cfg.ticket_space
    if template is None:
        return shared
    prefix = _ticket_space_prefix(template, issue.number)
    ok, spaces, ls_err = hc.list_herdr_spaces()
    if not ok:
        err.write(f"경고: Herdr space 목록을 읽지 못해 #{issue.number} 티켓 스페이스를 정하지 못했습니다 ({ls_err}).\n")
        return shared
    for existing in spaces:
        name = str(existing.get("name") or "")
        if existing.get("id") and (name == prefix or name.startswith(prefix + " ")):
            return LeadSpace(str(existing["id"]), per_ticket=True)
    name = ticket_space_name(template, issue.number, issue.title)
    created = hc.create_herdr_space(name, repo_path, focus=False)
    if not created.ok or not created.id:
        reason = created.error or "id 없음"
        err.write(f"경고: 티켓 스페이스 '{name}'를 만들지 못했습니다 ({reason}).\n")
        return shared
    return LeadSpace(created.id, per_ticket=True, placeholder_tab=created.first_tab)


def _start_lead_terminal(
    hc: HcClient,
    cmd: Sequence[str],
    *,
    name: str,
    cwd: Path,
    labels: Mapping[str, str],
    issue: Issue,
    space: LeadSpace | None,
    ticket_id: str,
    err: TextIO,
    sleep_fn: Callable[[float], None] | None,
) -> str:
    run_labels = {**labels, "herdr.space": space.id} if space else dict(labels)
    run_res = hc.run(
        cmd,
        name=name,
        cwd=cwd,
        labels=run_labels,
        bg=True,
        no_parent=True,
        no_notify=True,
    )
    lead_addr = str(run_res.get("address") or run_res.get("id") or "")
    if space is None:
        return lead_addr
    tab_name = ticket_tab_name(issue.title) if space.per_ticket else format_lead_tab_name(issue.number, issue.title)
    renamed = bool(lead_addr) and hc.rename_terminal_tab(lead_addr, tab_name, space_id=space.id, sleep_fn=sleep_fn)
    if not renamed:
        err.write(f"경고: {ticket_id} 리드 탭 이름을 바꾸지 못했습니다.\n")
    elif space.placeholder_tab and not hc.close_herdr_tab(space.placeholder_tab):
        err.write(f"경고: {ticket_id} 티켓 스페이스의 빈 탭을 닫지 못했습니다.\n")
    return lead_addr


def _relay_for(repo_path: Path, issue: Issue, issues_root: Path | None) -> str:
    landing = load_landing(repo_path.name, issue.number, issues_root)
    return relay_note(landing) if landing is not None else ""


def _launch_poteto_session(
    *,
    repo_path: Path,
    repo_cfg: RepoConfig,
    lead: LeadConfig,
    repo_slug: str,
    issue: Issue,
    space: LeadSpace | None,
    hc: HcClient,
    err: TextIO,
    issues_root: Path | None = None,
    tab_rename_sleep_fn: Callable[[float], None] | None = None,
    resume: bool = False,
) -> str:
    ticket_id = f"{repo_slug}#{issue.number}"
    issue_dir = ensure_issue_dir(repo_path.name, issue.number, issues_root=issues_root)
    prompt_text = build_poteto_prompt(repo_slug=repo_slug, issue=issue, repo_cfg=repo_cfg, resume=resume, mode=lead.mode, agent=lead.agent, relay=_relay_for(repo_path, issue, issues_root))
    prompt_path = issue_dir / "poteto-prompt.md"
    prompt_path.write_text(prompt_text, encoding="utf-8")

    term_name = sanitize_terminal_name(repo_path.name, f"-{issue.number}")
    labels = {
        "harness.ticket": ticket_id,
        "harness.role": "lead",
        "harness.mode": "poteto",
        "harness.flow": lead.mode,
    }
    cmd = build_poteto_command(
        lead.agent,
        lead.model,
        prompt_path,
    )
    lead_addr = _start_lead_terminal(
        hc,
        cmd,
        name=term_name,
        cwd=repo_path,
        labels=labels,
        issue=issue,
        space=space,
        ticket_id=ticket_id,
        err=err,
        sleep_fn=tab_rename_sleep_fn,
    )
    return lead_addr or term_name


def _launch_orca_session(
    orca: OrcaClient,
    *,
    repo_path: Path,
    repo_cfg: RepoConfig,
    lead: LeadConfig,
    repo_slug: str,
    issue: Issue,
    issues_root: Path | None,
    resume: bool = False,
) -> OrcaSession:
    prompt = build_poteto_prompt(
        repo_slug=repo_slug, issue=issue, repo_cfg=repo_cfg, resume=resume, mode=lead.mode, agent=lead.agent, on_orca=True,
        relay=_relay_for(repo_path, issue, issues_root),
    )
    session = orca.launch(repo_path, issue, lead, prompt)
    save_session(repo_path.name, issue.number, session, issues_root)
    return session


def _collect_poteto_closed_targets(
    gh: GitHubClient,
    repo_slug: str,
    open_issues: Sequence[Issue],
    live_lead_details: Mapping[str, TerminalInfo],
) -> list[tuple[int, bool]]:
    """Return (issue_number, has_h_impl_label) pairs for closed poteto issues needing cleanup."""
    closed_impl = gh.list_issues(repo_slug, labels=["baton:impl"], state="closed")
    targets: dict[int, bool] = {issue.number: ("baton:impl" in issue.labels) for issue in closed_impl}
    open_numbers = {issue.number for issue in open_issues}

    prefix = f"{repo_slug}#"
    for tid, info in live_lead_details.items():
        if info.labels.get("harness.mode") != "poteto" or not tid.startswith(prefix):
            continue
        num_str = tid[len(prefix) :]
        if not num_str.isdigit():
            continue
        num = int(num_str)
        if num in open_numbers or num in targets:
            continue
        issue = gh.get_issue(repo_slug, num)
        if issue.state.upper() == "CLOSED":
            targets[num] = "baton:impl" in issue.labels

    return sorted(targets.items())


def _is_wrapping_up(gh: GitHubClient, repo_slug: str, issue_number: int, err: TextIO) -> bool:
    """Return whether a live session may still be finishing its work after the merge closed its issue."""
    try:
        progress = gh.get_issue_progress(repo_slug, issue_number)
        closed_at = parse_iso_utc(progress.closed_at)
        if closed_at is None or progress.state_reason == "NOT_PLANNED":
            return False
        if datetime.now(timezone.utc) - closed_at >= WRAP_UP_GRACE:
            return False
        return not any(HUMAN_NOTES_MARKER in comment.body for comment in gh.list_comments(repo_slug, issue_number))
    except ExternalCommandError as exc:
        err.write(f"경고: {repo_slug}#{issue_number}의 마무리 상태 확인 실패: {exc}\n")
        return True


def _flag_missing_human_notes(gh: GitHubClient, repo_slug: str, issue_number: int, err: TextIO) -> None:
    try:
        bodies = [comment.body for comment in gh.list_comments(repo_slug, issue_number)]
        if any(HUMAN_NOTES_MARKER in body or NOTES_MISSING_MARKER in body for body in bodies):
            return
        gh.edit_issue_labels(repo_slug, issue_number, add=[NOTES_LABEL])
        gh.add_comment(repo_slug, issue_number, NOTES_MISSING_MESSAGE)
    except ExternalCommandError as exc:
        err.write(f"경고: {repo_slug}#{issue_number}의 '사람이 알 것' 확인 실패: {exc}\n")


def run_tick(
    *,
    dry_run: bool = False,
    projects_path: Path | None = None,
    projects_override: Sequence[ProjectEntry] | None = None,
    repo_configs_override: Mapping[Path, RepoConfig] | None = None,
    issues_root: Path | None = None,
    lock_path: Path | None = None,
    gh: GitHubClient | None = None,
    hc: HcClient | None = None,
    orca: OrcaClient | None = None,
    git: GitClient | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    tab_rename_sleep_fn: Callable[[float], None] | None = None,
) -> list[TickDecision]:
    out_stream = sys.stdout if out is None else out
    err_stream = sys.stderr if err is None else err
    with _acquire_tick_lock(lock_path) as acquired:
        if not acquired:
            out_stream.write("다른 tick 실행 중\n")
            return []
        return _run_tick_locked(
            dry_run=dry_run,
            projects_path=projects_path,
            projects_override=projects_override,
            repo_configs_override=repo_configs_override,
            issues_root=issues_root,
            gh=gh,
            hc=hc,
            orca=orca,
            git=git,
            out=out_stream,
            err=err_stream,
            tab_rename_sleep_fn=tab_rename_sleep_fn,
        )


def _run_tick_locked(
    *,
    dry_run: bool = False,
    projects_path: Path | None = None,
    projects_override: Sequence[ProjectEntry] | None = None,
    repo_configs_override: Mapping[Path, RepoConfig] | None = None,
    issues_root: Path | None = None,
    gh: GitHubClient | None = None,
    hc: HcClient | None = None,
    orca: OrcaClient | None = None,
    git: GitClient | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    tab_rename_sleep_fn: Callable[[float], None] | None = None,
) -> list[TickDecision]:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    gh = gh or GitHubClient()
    hc = hc or HcClient()
    orca = orca or OrcaClient()
    git = git or GitClient()
    orca_sessions: dict[str, OrcaSession] = {}
    orca_unreachable: dict[str, str] = {}
    projects = list(projects_override) if projects_override is not None else load_projects(projects_path)
    if not projects:
        out.write("등록된 저장소가 없습니다.\n")
        return []

    finished_poteto_details: dict[str, TerminalInfo] = {}
    live_lead_details = _collect_live_lead_details(
        hc,
        cleanup_finished=not dry_run,
        finished_poteto_out=finished_poteto_details,
    )
    live_tickets = set(live_lead_details.keys())
    poteto_lead_details = {**finished_poteto_details, **live_lead_details}

    baton_bin = _resolve_baton_bin()
    decisions: list[TickDecision] = []

    repo_bundles: list[tuple[Path, RepoConfig, str, str, list[Issue], list[tuple[int, bool]], str | None]] = []
    active_impl_tickets: set[str] = set()

    for entry in projects:
        repo_path = entry.path
        if not repo_path.exists():
            err.write(f"경고: 저장소 경로가 없습니다: {repo_path}\n")
            continue

        try:
            if repo_configs_override and repo_path in repo_configs_override:
                repo_cfg = repo_configs_override[repo_path]
            else:
                repo_cfg = load_effective_repo_config(repo_path, project=entry)
        except ConfigError as exc:
            err.write(f"경고: {exc}\n")
            continue

        repo_slug = gh.resolve_repo_slug(repo_path)
        repo_owner = gh.get_repo_owner(repo_slug)
        is_poteto = repo_cfg.lead.mode in SESSION_LEAD_MODES
        issues = _list_issues_by_labels(gh, repo_slug, POTETO_TICK_STAGES if is_poteto else TICK_STAGES)
        if is_poteto:
            recorded = load_sessions(repo_path.name, issues_root)
            orca_sessions.update({f"{repo_slug}#{number}": session for number, session in recorded.items()})
            try:
                orca_leads = orca.leads(repo_slug, recorded)
            except ExternalCommandError as exc:
                orca_unreachable[repo_slug] = exc.stderr.strip()
                err.write(f"경고: {repo_slug}의 Orca 세션을 확인하지 못했습니다: {exc.stderr.strip()}\n")
                orca_leads = {}
            poteto_lead_details.update(orca_leads)
            live_orca_leads = {tid: info for tid, info in orca_leads.items() if info.is_live}
            live_lead_details.update(live_orca_leads)
            live_tickets.update(live_orca_leads)
        closed_targets = (
            _collect_poteto_closed_targets(gh, repo_slug, issues, poteto_lead_details) if is_poteto else []
        )

        for issue in issues:
            tid = f"{repo_slug}#{issue.number}"
            stage = current_stage(issue.labels)
            if is_poteto:
                if stage in POTETO_TICK_STAGES and tid in live_tickets:
                    active_impl_tickets.add(tid)
            elif _is_active_impl_issue(issue) or (stage == "baton:ready" and tid in live_tickets):
                active_impl_tickets.add(tid)

        space_id: str | None = None
        if repo_cfg.herdr_space:
            space_id = hc.find_herdr_space_id(repo_cfg.herdr_space)
            if space_id is None:
                err.write(f"경고: herdr_space '{repo_cfg.herdr_space}'의 id를 찾지 못했습니다. 라벨 없이 띄웁니다.\n")

        repo_bundles.append((repo_path, repo_cfg, repo_slug, repo_owner, issues, closed_targets, space_id))

    active_impl_count = len(active_impl_tickets)
    live_active_leads = len(live_tickets & active_impl_tickets)

    for repo_path, repo_cfg, repo_slug, repo_owner, issues, closed_targets, space_id in repo_bundles:
        if repo_cfg.lead.mode in SESSION_LEAD_MODES:

            def send_to_lead(number: int, text: str) -> bool:
                ticket_id = f"{repo_slug}#{number}"
                info = live_lead_details.get(ticket_id)
                if info is None:
                    return False
                if ticket_id in orca_sessions:
                    orca.send(info.id or info.name, text)
                elif not hc.try_send(info.id or info.name, text):
                    raise ExternalCommandError(["hc", "send", info.id or info.name], 1, "세션이 메시지를 받지 못함")
                return True

            def relaunch(issue: Issue) -> str:
                nonlocal active_impl_count, live_active_leads
                ticket_id = f"{repo_slug}#{issue.number}"
                if active_impl_count >= MAX_CONCURRENT_LEADS:
                    return f"동시 구현 상한({MAX_CONCURRENT_LEADS}) 도달"
                lead = lead_for_labels(repo_cfg.lead, issue.labels)
                if ORCA_LABEL in issue.labels or ticket_id in orca_sessions:
                    _launch_orca_session(
                        orca, repo_path=repo_path, repo_cfg=repo_cfg, lead=lead, repo_slug=repo_slug,
                        issue=issue, issues_root=issues_root, resume=True,
                    )
                else:
                    finished = finished_poteto_details.get(ticket_id)
                    if finished is not None and (finished.id or finished.name):
                        hc.rm(finished.id or finished.name)
                    _launch_poteto_session(
                        repo_path=repo_path, repo_cfg=repo_cfg, lead=lead, repo_slug=repo_slug, issue=issue,
                        space=_resolve_lead_space(hc, repo_cfg, repo_path, issue, space_id, err), hc=hc, err=err,
                        issues_root=issues_root, tab_rename_sleep_fn=tab_rename_sleep_fn, resume=True,
                    )
                live_tickets.add(ticket_id)
                active_impl_count += 1
                live_active_leads += 1
                return ""

            desk = LandingDesk(
                gh=gh, git=git, hc=hc, orca=orca, repo_path=repo_path, repo_cfg=repo_cfg, repo_slug=repo_slug,
                issues_root=issues_root, send_to_lead=send_to_lead, relaunch=relaunch, dry_run=dry_run,
            )
            for number, landing in load_landings(repo_path.name, issues_root).items():
                ticket_id = f"{repo_slug}#{number}"
                on_orca = ticket_id in orca_sessions or bool(landing.orca_worktree)
                if on_orca and repo_slug in orca_unreachable:
                    decisions.append(TickDecision(ticket_id, "skip", "Orca에 연결하지 못함", repo_path, number, LAND_LABEL))
                    continue
                try:
                    step = desk.advance(number, landing)
                except (ExternalCommandError, ConfigError) as exc:
                    err.write(f"경고: {ticket_id}의 머지 뒤 처리를 다음 tick에 다시 합니다: {exc}\n")
                    continue
                if step is not None:
                    decisions.append(TickDecision(ticket_id, step.action, step.reason, repo_path, number, LAND_LABEL))

            for issue_num, has_impl_label in closed_targets:
                ticket_id = f"{repo_slug}#{issue_num}"
                orca_session = orca_sessions.get(ticket_id)
                if orca_session is not None and repo_slug in orca_unreachable:
                    decisions.append(TickDecision(ticket_id, "skip", "Orca에 연결하지 못함", repo_path, issue_num, "baton:impl"))
                    continue
                if ticket_id in live_tickets and _is_wrapping_up(gh, repo_slug, issue_num, err):
                    decisions.append(
                        TickDecision(ticket_id, "skip", "이슈 닫힘, 세션 마무리 대기", repo_path, issue_num, "baton:impl")
                    )
                    continue
                if dry_run:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "would_cleanup",
                            "닫힌 이슈 세션·라벨 정리 예정",
                            repo_path,
                            issue_num,
                            "baton:impl",
                            space_id,
                        )
                    )
                else:
                    if orca_session is None:
                        cleanup_ticket_terminals(hc, ticket_id, skip_terminal=None)
                    else:
                        try:
                            kept_reason = orca.close(orca_session)
                        except ExternalCommandError as exc:
                            err.write(f"경고: {ticket_id}의 Orca 워크스페이스를 정리하지 못했습니다: {exc.stderr.strip()}\n")
                            decisions.append(TickDecision(ticket_id, "skip", "Orca 정리 실패, 다음 tick에 다시 시도", repo_path, issue_num, "baton:impl"))
                            continue
                        if kept_reason:
                            err.write(f"경고: {ticket_id}의 Orca 워크스페이스를 남겼습니다: {kept_reason}\n")
                        forget_session(repo_path.name, issue_num, issues_root)
                    if has_impl_label:
                        gh.edit_issue_labels(repo_slug, issue_num, remove=["baton:impl"])
                    _set_poteto_human_blocked(repo_path.name, issue_num, False, issues_root=issues_root)
                    _flag_missing_human_notes(gh, repo_slug, issue_num, err)
                    live_tickets.discard(ticket_id)
                    live_lead_details.pop(ticket_id, None)
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "cleanup",
                            "닫힌 이슈 세션·라벨 정리",
                            repo_path,
                            issue_num,
                            "baton:impl",
                            space_id,
                        )
                    )

            for issue in issues:
                stage = current_stage(issue.labels)
                ticket_id = f"{repo_slug}#{issue.number}"
                if stage not in POTETO_TICK_STAGES:
                    continue
                on_orca = ORCA_LABEL in issue.labels or ticket_id in orca_sessions
                if on_orca and repo_slug in orca_unreachable:
                    decisions.append(TickDecision(ticket_id, "skip", "Orca에 연결하지 못함", repo_path, issue.number, stage))
                    continue

                if stage == "baton:impl":
                    if "baton:human" in issue.labels:
                        if not dry_run:
                            _set_poteto_human_blocked(
                                repo_path.name,
                                issue.number,
                                True,
                                issues_root=issues_root,
                            )
                        decisions.append(
                            TickDecision(ticket_id, "skip", "baton:human 대기 중", repo_path, issue.number, stage)
                        )
                        continue

                    poteto_state = _load_poteto_state(
                        repo_path.name,
                        issue.number,
                        issues_root=issues_root,
                    )
                    latest_unlabeled_at = _safe_latest_human_unlabeled_at(
                        gh,
                        repo_slug,
                        issue.number,
                        ticket_id,
                        err,
                    )
                    if _should_resume_poteto_human_cleared(poteto_state, latest_unlabeled_at):
                        if ticket_id in live_tickets:
                            if dry_run:
                                decisions.append(
                                    TickDecision(
                                        ticket_id,
                                        "would_resume",
                                        "baton:human 해제 — 세션에 재개 메시지 전송 예정",
                                        repo_path,
                                        issue.number,
                                        stage,
                                        space_id,
                                    )
                                )
                            else:
                                term_info = live_lead_details[ticket_id]
                                target = term_info.id or term_info.name
                                if ticket_id in orca_sessions:
                                    try:
                                        orca.send(target, POTETO_HUMAN_ANSWERED_MESSAGE)
                                    except ExternalCommandError as exc:
                                        decisions.append(TickDecision(ticket_id, "skip", f"Orca 세션에 답을 전하지 못함: {exc.stderr.strip()}", repo_path, issue.number, stage))
                                        continue
                                else:
                                    hc.send(target, POTETO_HUMAN_ANSWERED_MESSAGE)
                                _record_poteto_human_resumed(
                                    repo_path.name,
                                    issue.number,
                                    latest_unlabeled_at,
                                    issues_root=issues_root,
                                )
                                if "baton:needs-you" in issue.labels:
                                    gh.edit_issue_labels(repo_slug, issue.number, remove=["baton:needs-you"])
                                decisions.append(
                                    TickDecision(
                                        ticket_id,
                                        "resume",
                                        "baton:human 해제 — 세션에 재개 메시지 전송",
                                        repo_path,
                                        issue.number,
                                        stage,
                                        space_id,
                                    )
                                )
                            continue

                        if active_impl_count >= MAX_CONCURRENT_LEADS:
                            decisions.append(
                                TickDecision(
                                    ticket_id,
                                    "skip",
                                    f"동시 구현 상한({MAX_CONCURRENT_LEADS}) 도달",
                                    repo_path,
                                    issue.number,
                                    stage,
                                )
                            )
                            continue

                        try:
                            lead = lead_for_labels(repo_cfg.lead, issue.labels)
                        except ConfigError as exc:
                            decisions.append(
                                TickDecision(ticket_id, "skip", str(exc), repo_path, issue.number, stage)
                            )
                            continue

                        if dry_run:
                            decisions.append(
                                TickDecision(
                                    ticket_id,
                                    "would_launch",
                                    "baton:human 해제 — 세션 재시작 예정",
                                    repo_path,
                                    issue.number,
                                    stage,
                                    space_id,
                                )
                            )
                        else:
                            old_term = finished_poteto_details.get(ticket_id)
                            if old_term is not None:
                                old_target = old_term.id or old_term.name
                                if old_target:
                                    hc.rm(old_target)
                            lead_space = None
                            if on_orca:
                                try:
                                    _launch_orca_session(
                                        orca,
                                        repo_path=repo_path,
                                        repo_cfg=repo_cfg,
                                        lead=lead,
                                        repo_slug=repo_slug,
                                        issue=issue,
                                        issues_root=issues_root,
                                        resume=True,
                                    )
                                except ExternalCommandError as exc:
                                    decisions.append(TickDecision(ticket_id, "skip", f"Orca 실행 실패: {exc.stderr.strip()}", repo_path, issue.number, stage))
                                    continue
                            else:
                                lead_space = _resolve_lead_space(hc, repo_cfg, repo_path, issue, space_id, err)
                                _launch_poteto_session(
                                    repo_path=repo_path,
                                    repo_cfg=repo_cfg,
                                    lead=lead,
                                    repo_slug=repo_slug,
                                    issue=issue,
                                    space=lead_space,
                                    hc=hc,
                                    err=err,
                                    issues_root=issues_root,
                                    tab_rename_sleep_fn=tab_rename_sleep_fn,
                                    resume=True,
                                )
                            _record_poteto_human_resumed(
                                repo_path.name,
                                issue.number,
                                latest_unlabeled_at,
                                issues_root=issues_root,
                            )
                            if "baton:needs-you" in issue.labels:
                                gh.edit_issue_labels(repo_slug, issue.number, remove=["baton:needs-you"])
                            decisions.append(
                                TickDecision(
                                    ticket_id,
                                    "launch",
                                    "baton:human 해제 — 세션 재시작",
                                    repo_path,
                                    issue.number,
                                    stage,
                                    lead_space.id if lead_space else None,
                                )
                            )

                        live_tickets.add(ticket_id)
                        active_impl_count += 1
                        live_active_leads += 1
                        continue

                    reason = "poteto 세션 진행 중" if ticket_id in live_tickets else "poteto 세션 없음"
                    decisions.append(TickDecision(ticket_id, "skip", reason, repo_path, issue.number, stage))
                    continue

                if "baton:human" in issue.labels:
                    decisions.append(
                        TickDecision(ticket_id, "skip", "baton:human 대기 중", repo_path, issue.number, stage)
                    )
                    continue

                if ticket_id in live_tickets:
                    decisions.append(
                        TickDecision(ticket_id, "skip", "리드가 이미 살아 있음", repo_path, issue.number, stage)
                    )
                    continue

                if issue.author != repo_owner:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "skip",
                            f"작성자({issue.author})가 저장소 주인({repo_owner})이 아님",
                            repo_path,
                            issue.number,
                            stage,
                        )
                    )
                    continue

                lint = lint_issue(issue.body, allowed_risks=repo_cfg.issue_risks)
                if not lint.ok:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "skip",
                            f"형식 검사 실패: {'; '.join(lint.errors)}",
                            repo_path,
                            issue.number,
                            stage,
                        )
                    )
                    continue

                predecessor_wait = predecessor_wait_reason(gh, repo_slug, issue.number, lint.issue.predecessors if lint.issue else ())
                if predecessor_wait:
                    decisions.append(TickDecision(ticket_id, "skip", predecessor_wait, repo_path, issue.number, stage))
                    continue

                if active_impl_count >= MAX_CONCURRENT_LEADS:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "skip",
                            f"동시 구현 상한({MAX_CONCURRENT_LEADS}) 도달",
                            repo_path,
                            issue.number,
                            stage,
                        )
                    )
                    continue

                try:
                    lead = lead_for_labels(repo_cfg.lead, issue.labels)
                except ConfigError as exc:
                    decisions.append(
                        TickDecision(ticket_id, "skip", str(exc), repo_path, issue.number, stage)
                    )
                    continue

                if dry_run:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "would_launch",
                            "baton:ready 접수 (poteto)",
                            repo_path,
                            issue.number,
                            stage,
                            space_id,
                        )
                    )
                else:
                    lead_space = None
                    launched: OrcaSession | None = None
                    term_target = ""
                    if on_orca:
                        try:
                            launched = _launch_orca_session(
                                orca,
                                repo_path=repo_path,
                                repo_cfg=repo_cfg,
                                lead=lead,
                                repo_slug=repo_slug,
                                issue=issue,
                                issues_root=issues_root,
                            )
                        except ExternalCommandError as exc:
                            decisions.append(TickDecision(ticket_id, "skip", f"Orca 실행 실패: {exc.stderr.strip()}", repo_path, issue.number, stage))
                            continue
                    else:
                        lead_space = _resolve_lead_space(hc, repo_cfg, repo_path, issue, space_id, err)
                        term_target = _launch_poteto_session(
                            repo_path=repo_path,
                            repo_cfg=repo_cfg,
                            lead=lead,
                            repo_slug=repo_slug,
                            issue=issue,
                            space=lead_space,
                            hc=hc,
                            err=err,
                            issues_root=issues_root,
                            tab_rename_sleep_fn=tab_rename_sleep_fn,
                        )
                    try:
                        gh.edit_issue_labels(repo_slug, issue.number, add=["baton:impl"], remove=["baton:ready"])
                    except Exception:
                        if launched is not None:
                            try:
                                orca.close(launched)
                                forget_session(repo_path.name, issue.number, issues_root)
                            except ExternalCommandError as cleanup_exc:
                                err.write(f"경고: {ticket_id} Orca 세션 정리 실패: {cleanup_exc}\n")
                            raise
                        try:
                            hc.kill(term_target)
                        except Exception as cleanup_exc:
                            err.write(f"경고: {ticket_id} 세션 터미널({term_target}) 종료 실패: {cleanup_exc}\n")
                        try:
                            hc.rm(term_target)
                        except Exception as cleanup_exc:
                            err.write(f"경고: {ticket_id} 세션 터미널({term_target}) 삭제 실패: {cleanup_exc}\n")
                        raise
                    latest_unlabeled_at = _safe_latest_human_unlabeled_at(
                        gh,
                        repo_slug,
                        issue.number,
                        ticket_id,
                        err,
                    )
                    _record_poteto_human_resumed(
                        repo_path.name,
                        issue.number,
                        latest_unlabeled_at,
                        issues_root=issues_root,
                    )
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "launch",
                            "baton:ready 접수 (poteto)",
                            repo_path,
                            issue.number,
                            stage,
                            lead_space.id if lead_space else None,
                        )
                    )

                live_tickets.add(ticket_id)
                active_impl_count += 1
                live_active_leads += 1
            continue

        for issue in issues:
            stage = current_stage(issue.labels)
            ticket_id = f"{repo_slug}#{issue.number}"

            if stage not in TICK_STAGES:
                continue

            if "baton:human" in issue.labels:
                decisions.append(
                    TickDecision(ticket_id, "skip", "baton:human 대기 중", repo_path, issue.number, stage)
                )
                continue

            if ticket_id in live_tickets:
                decisions.append(
                    TickDecision(ticket_id, "skip", "리드가 이미 살아 있음", repo_path, issue.number, stage)
                )
                continue

            if stage == "baton:ready":
                if issue.author != repo_owner:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "skip",
                            f"작성자({issue.author})가 저장소 주인({repo_owner})이 아님",
                            repo_path,
                            issue.number,
                            stage,
                        )
                    )
                    continue

                lint = lint_issue(issue.body, allowed_risks=repo_cfg.issue_risks)
                if not lint.ok:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "skip",
                            f"형식 검사 실패: {'; '.join(lint.errors)}",
                            repo_path,
                            issue.number,
                            stage,
                        )
                    )
                    continue

                predecessor_wait = predecessor_wait_reason(gh, repo_slug, issue.number, lint.issue.predecessors if lint.issue else ())
                if predecessor_wait:
                    decisions.append(TickDecision(ticket_id, "skip", predecessor_wait, repo_path, issue.number, stage))
                    continue

                if active_impl_count >= MAX_CONCURRENT_LEADS:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "skip",
                            f"동시 구현 상한({MAX_CONCURRENT_LEADS}) 도달",
                            repo_path,
                            issue.number,
                            stage,
                        )
                    )
                    continue
            elif stage in ACTIVE_STAGES:
                if live_active_leads >= MAX_CONCURRENT_LEADS:
                    decisions.append(
                        TickDecision(
                            ticket_id,
                            "skip",
                            f"동시 구현 상한({MAX_CONCURRENT_LEADS}) 도달",
                            repo_path,
                            issue.number,
                            stage,
                        )
                    )
                    continue

            if ORCA_LABEL in issue.labels:
                decisions.append(TickDecision(ticket_id, "skip", "script 리드는 Orca에서 돌리지 않음", repo_path, issue.number, stage))
                continue

            reason = "baton:ready 접수" if stage == "baton:ready" else f"{stage} 리드 복구"
            term_name = sanitize_terminal_name(repo_path.name, f"-{issue.number}")
            labels = {"harness.ticket": ticket_id, "harness.role": "lead"}

            if dry_run:
                decisions.append(
                    TickDecision(ticket_id, "would_launch", reason, repo_path, issue.number, stage, space_id)
                )
            else:
                lead_space = _resolve_lead_space(hc, repo_cfg, repo_path, issue, space_id, err)
                _start_lead_terminal(
                    hc,
                    [baton_bin, "lead", ticket_id],
                    name=term_name,
                    cwd=repo_path,
                    labels=labels,
                    issue=issue,
                    space=lead_space,
                    ticket_id=ticket_id,
                    err=err,
                    sleep_fn=tab_rename_sleep_fn,
                )
                decisions.append(
                    TickDecision(
                        ticket_id, "launch", reason, repo_path, issue.number, stage, lead_space.id if lead_space else None
                    )
                )

            live_tickets.add(ticket_id)
            if stage == "baton:ready":
                active_impl_count += 1
                live_active_leads += 1
            elif stage in ACTIVE_STAGES:
                live_active_leads += 1

    for d in decisions:
        prefix = "[dry-run] " if dry_run else ""
        out.write(f"{prefix}{d.action}: {d.ticket} ({d.stage}) - {d.reason}\n")
    return decisions


def _find_runtime(project_name: str, issue_number: int, issues_root: Path | None = None) -> dict[str, object] | None:
    return _load_json(issue_dir_path(project_name, issue_number, issues_root=issues_root) / "runtime.json")


def _format_elapsed(issue: Issue, runtime: dict[str, object] | None, now_ts: float) -> str:
    start_ts: float | None = None
    if runtime and isinstance(runtime.get("stage_started_at"), (int, float)):
        start_ts = float(runtime["stage_started_at"])
    elif issue.updated_at or issue.created_at:
        raw = issue.updated_at or issue.created_at
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            start_ts = dt.timestamp()
        except ValueError:
            start_ts = None

    if start_ts is None:
        return "-"
    secs = max(0, int(now_ts - start_ts))
    mins, rem = divmod(secs, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h{mins:02d}m"
    return f"{mins}m{rem:02d}s"


def collect_status(
    *,
    projects_path: Path | None = None,
    issues_root: Path | None = None,
    gh: GitHubClient | None = None,
    hc: HcClient | None = None,
    orca: OrcaClient | None = None,
    out: TextIO = sys.stdout,
    now_ts: float | None = None,
) -> list[dict[str, str]]:
    gh = gh or GitHubClient()
    hc = hc or HcClient()
    orca = orca or OrcaClient()
    now_val = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()

    projects = load_projects(projects_path)
    if not projects:
        out.write("등록된 저장소가 없습니다.\n")
        return []

    lead_details: dict[str, TerminalInfo] = {}
    try:
        lead_details = _collect_live_lead_details(hc, cleanup_finished=False)
    except Exception:
        pass

    rows: list[dict[str, str]] = []
    followups: list[tuple[str, str]] = []
    notes_count = 0
    for entry in projects:
        if not entry.path.exists():
            continue
        repo_cfg: RepoConfig | None = None
        if (entry.path / "baton.toml").exists():
            try:
                repo_cfg = load_effective_repo_config(entry.path, project=entry)
            except ConfigError:
                repo_cfg = None
        repo_slug = gh.resolve_repo_slug(entry.path)
        orca_sessions = load_sessions(entry.path.name, issues_root)
        try:
            lead_details.update({tid: info for tid, info in orca.leads(repo_slug, orca_sessions).items() if info.is_live})
        except ExternalCommandError as exc:
            out.write(f"경고: {repo_slug}의 Orca 세션을 확인하지 못했습니다: {exc.stderr.strip()}\n")
        notes_count += len(gh.list_issues(repo_slug, labels=[NOTES_LABEL], state="all", limit=1000))
        for issue in gh.list_issues(repo_slug, labels=["baton:followup"], state="open"):
            if current_stage(issue.labels) is None and "baton:human" not in issue.labels:
                followups.append((f"{repo_slug}#{issue.number}", issue.title))
        for issue in _list_issues_by_labels(gh, repo_slug, (*STAGE_LABELS, LAND_LABEL, "baton:human")):
            stage = current_stage(issue.labels) or (LAND_LABEL if LAND_LABEL in issue.labels else None)
            if stage is None and "baton:human" not in issue.labels:
                continue
            ticket_id = f"{repo_slug}#{issue.number}"
            runtime = _find_runtime(entry.path.name, issue.number, issues_root=issues_root)
            term_info = lead_details.get(ticket_id)
            raw_lead_status = (term_info.status or term_info.state) if term_info is not None else "-"
            is_poteto = (
                (term_info is not None and term_info.labels.get("harness.mode") == "poteto")
                or (repo_cfg is not None and repo_cfg.lead.mode in SESSION_LEAD_MODES)
            )
            waiting_checks = (
                not is_poteto
                and stage == "baton:verify"
                and "baton:human" not in issue.labels
                and raw_lead_status != "-"
                and runtime is not None
                and bool(runtime.get("waiting_checks"))
            )
            if is_poteto:
                if repo_cfg is not None:
                    try:
                        lead = lead_for_labels(repo_cfg.lead, issue.labels)
                        lead_status = f"{lead.mode} ({lead.agent}/{lead.model}: {raw_lead_status})"
                    except ConfigError as exc:
                        lead_status = f"poteto ({exc}: {raw_lead_status})"
                else:
                    lead_status = f"poteto ({raw_lead_status})"
            elif waiting_checks:
                lead_status = f"{raw_lead_status} checks"
            else:
                lead_status = raw_lead_status
            if ORCA_LABEL in issue.labels or issue.number in orca_sessions:
                lead_status = f"{lead_status} · Orca"
            if stage == "baton:ready":
                ready_lint = lint_issue(issue.body, allowed_risks=repo_cfg.issue_risks if repo_cfg else None)
                waiting = predecessor_wait_reason(gh, repo_slug, issue.number, ready_lint.issue.predecessors) if ready_lint.issue else None
                if waiting:
                    lead_status = f"{lead_status} · {waiting}"
            human_turn = (
                "예"
                if (
                    "baton:needs-you" in issue.labels
                    or "baton:human" in issue.labels
                    or stage == "baton:ship-wait"
                    or raw_lead_status == "blocked"
                )
                else "아니오"
            )
            rows.append(
                {
                    "ticket": ticket_id,
                    "stage": stage or "-",
                    "elapsed": _format_elapsed(issue, runtime, now_val),
                    "human_turn": human_turn,
                    "lead": lead_status,
                }
            )

    if rows:
        out.write(f"{'티켓':<32} {'단계':<16} {'경과':<10} {'사람차례':<8} {'리드'}\n")
        out.write("-" * 74 + "\n")
        for r in rows:
            out.write(f"{r['ticket']:<32} {r['stage']:<16} {r['elapsed']:<10} {r['human_turn']:<8} {r['lead']}\n")
    else:
        out.write("진행 중인 티켓이 없습니다.\n")
    if followups:
        out.write("\n기다리는 후속 이슈 (baton:ready를 붙이면 실행):\n")
        for ticket_id, title in followups:
            out.write(f"{ticket_id:<32} {title}\n")
    if notes_count:
        out.write(f"\n사람이 알 것: {notes_count}건 (baton notes list로 모아 보고, 확인한 뒤 baton notes clear로 뗀다)\n")
    return rows

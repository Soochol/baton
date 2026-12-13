from __future__ import annotations

import shutil
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Sequence, TextIO

from baton.config import (
    BATON_ROOT,
    DEFAULT_HANDOFFS_DIR,
    ConfigError,
    ProjectEntry,
    RepoConfig,
    load_projects,
    load_repo_config,
)
from baton.flow import ACTIVE_STAGES, STAGE_LABELS, current_stage
from baton.github import GitHubClient, Issue
from baton.hc import HcClient, sanitize_terminal_name
from baton.issue import lint_issue
from baton.lead import _load_json

MAX_CONCURRENT_LEADS = 2
TICK_STAGES = ("h:ready", *ACTIVE_STAGES, "h:ship-wait")


@dataclass(frozen=True)
class TickDecision:
    ticket: str
    action: str
    reason: str
    repo_path: Path
    issue_number: int
    stage: str
    herdr_space: str | None = None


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


def _collect_live_leads(hc: HcClient, *, cleanup_finished: bool = False) -> dict[str, str]:
    lead_by_ticket: dict[str, str] = {}
    for t in hc.ls(all_terminals=cleanup_finished, labels={"harness.role": "lead"}):
        if not t.is_live:
            if cleanup_finished:
                target = t.id or t.name
                if target:
                    hc.rm(target)
            continue
        detail = hc.get(t.id or t.name) if not t.labels else t
        if detail is None or not detail.is_live:
            continue
        tid = detail.labels.get("harness.ticket")
        if tid:
            lead_by_ticket[tid] = detail.status or detail.state
    return lead_by_ticket


def _is_active_impl_issue(issue: Issue) -> bool:
    stage = current_stage(issue.labels)
    return stage in ACTIVE_STAGES and "h:human" not in issue.labels


def run_tick(
    *,
    dry_run: bool = False,
    projects_path: Path | None = None,
    projects_override: Sequence[ProjectEntry] | None = None,
    repo_configs_override: Mapping[Path, RepoConfig] | None = None,
    gh: GitHubClient | None = None,
    hc: HcClient | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
    tab_rename_sleep_fn: Callable[[float], None] = time.sleep,
) -> list[TickDecision]:
    gh = gh or GitHubClient()
    hc = hc or HcClient()
    projects = list(projects_override) if projects_override is not None else load_projects(projects_path)
    if not projects:
        out.write("등록된 저장소가 없습니다.\n")
        return []

    live_leads = _collect_live_leads(hc, cleanup_finished=not dry_run)
    live_tickets = set(live_leads.keys())

    baton_bin = _resolve_baton_bin()
    decisions: list[TickDecision] = []

    repo_bundles: list[tuple[Path, object, str, str, list[Issue], str | None]] = []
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
                repo_cfg = load_repo_config(repo_path)
        except ConfigError as exc:
            err.write(f"경고: {exc}\n")
            continue

        repo_slug = gh.resolve_repo_slug(repo_path)
        repo_owner = gh.get_repo_owner(repo_slug)
        issues = _list_issues_by_labels(gh, repo_slug, TICK_STAGES)

        for issue in issues:
            tid = f"{repo_slug}#{issue.number}"
            stage = current_stage(issue.labels)
            if _is_active_impl_issue(issue) or (stage == "h:ready" and tid in live_tickets):
                active_impl_tickets.add(tid)

        space_id: str | None = None
        if repo_cfg.herdr_space:
            space_id = hc.find_herdr_space_id(repo_cfg.herdr_space)
            if space_id is None:
                err.write(f"경고: herdr_space '{repo_cfg.herdr_space}'의 id를 찾지 못했습니다. 라벨 없이 띄웁니다.\n")

        repo_bundles.append((repo_path, repo_cfg, repo_slug, repo_owner, issues, space_id))

    active_impl_count = len(active_impl_tickets)
    live_active_leads = len(live_tickets & active_impl_tickets)

    for repo_path, repo_cfg, repo_slug, repo_owner, issues, space_id in repo_bundles:
        for issue in issues:
            stage = current_stage(issue.labels)
            ticket_id = f"{repo_slug}#{issue.number}"

            if stage not in TICK_STAGES:
                continue

            if "h:human" in issue.labels:
                decisions.append(
                    TickDecision(ticket_id, "skip", "h:human 대기 중", repo_path, issue.number, stage)
                )
                continue

            if ticket_id in live_tickets:
                decisions.append(
                    TickDecision(ticket_id, "skip", "리드가 이미 살아 있음", repo_path, issue.number, stage)
                )
                continue

            if stage == "h:ready":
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

                lint = lint_issue(issue.body, allowed_risks=repo_cfg.issue_risks)  # type: ignore[attr-defined]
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

            reason = "h:ready 접수" if stage == "h:ready" else f"{stage} 리드 복구"
            term_name = sanitize_terminal_name(repo_path.name, f"-{issue.number}")
            labels = {"harness.ticket": ticket_id, "harness.role": "lead"}
            if space_id:
                labels["herdr.space"] = space_id

            if dry_run:
                decisions.append(
                    TickDecision(ticket_id, "would_launch", reason, repo_path, issue.number, stage, space_id)
                )
            else:
                run_res = hc.run(
                    [baton_bin, "lead", ticket_id],
                    name=term_name,
                    cwd=repo_path,
                    labels=labels,
                    bg=True,
                    no_parent=True,
                    no_notify=True,
                )
                if space_id:
                    lead_addr = str(run_res.get("address") or run_res.get("id") or "")
                    if not lead_addr or not hc.rename_lead_tab(
                        lead_addr,
                        issue.number,
                        issue.title,
                        space_id=space_id,
                        sleep_fn=tab_rename_sleep_fn,
                    ):
                        err.write(f"경고: {ticket_id} 리드 탭 이름을 바꾸지 못했습니다.\n")
                decisions.append(
                    TickDecision(ticket_id, "launch", reason, repo_path, issue.number, stage, space_id)
                )

            live_tickets.add(ticket_id)
            if stage == "h:ready":
                active_impl_count += 1
                live_active_leads += 1
            elif stage in ACTIVE_STAGES:
                live_active_leads += 1

    for d in decisions:
        prefix = "[dry-run] " if dry_run else ""
        out.write(f"{prefix}{d.action}: {d.ticket} ({d.stage}) - {d.reason}\n")
    return decisions


def _find_runtime(project_name: str, issue_number: int, handoffs_root: Path | None = None) -> dict[str, object] | None:
    root = (handoffs_root or DEFAULT_HANDOFFS_DIR) / project_name
    if not root.exists():
        return None
    suffix = f"-issue-{issue_number}"
    for child in sorted(root.iterdir()):
        if child.is_dir() and child.name != "_done" and child.name.endswith(suffix):
            return _load_json(child / "runtime.json")
    return None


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
    handoffs_root: Path | None = None,
    gh: GitHubClient | None = None,
    hc: HcClient | None = None,
    out: TextIO = sys.stdout,
    now_ts: float | None = None,
) -> list[dict[str, str]]:
    gh = gh or GitHubClient()
    hc = hc or HcClient()
    now_val = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()

    projects = load_projects(projects_path)
    if not projects:
        out.write("등록된 저장소가 없습니다.\n")
        return []

    lead_by_ticket: dict[str, str] = {}
    try:
        lead_by_ticket = _collect_live_leads(hc, cleanup_finished=False)
    except Exception:
        pass

    rows: list[dict[str, str]] = []
    for entry in projects:
        if not entry.path.exists():
            continue
        repo_slug = gh.resolve_repo_slug(entry.path)
        for issue in _list_issues_by_labels(gh, repo_slug, (*STAGE_LABELS, "h:human")):
            stage = current_stage(issue.labels)
            if stage is None and "h:human" not in issue.labels:
                continue
            ticket_id = f"{repo_slug}#{issue.number}"
            runtime = _find_runtime(entry.path.name, issue.number, handoffs_root=handoffs_root)
            raw_lead_status = lead_by_ticket.get(ticket_id, "-")
            waiting_checks = (
                stage == "h:verify"
                and "h:human" not in issue.labels
                and raw_lead_status != "-"
                and runtime is not None
                and bool(runtime.get("waiting_checks"))
            )
            lead_status = f"{raw_lead_status} checks" if waiting_checks else raw_lead_status
            human_turn = (
                "예"
                if (
                    "h:needs-you" in issue.labels
                    or "h:human" in issue.labels
                    or stage == "h:ship-wait"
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

    if not rows:
        out.write("진행 중인 티켓이 없습니다.\n")
        return rows

    out.write(f"{'티켓':<32} {'단계':<12} {'경과':<10} {'사람차례':<8} {'리드'}\n")
    out.write("-" * 74 + "\n")
    for r in rows:
        out.write(f"{r['ticket']:<32} {r['stage']:<12} {r['elapsed']:<10} {r['human_turn']:<8} {r['lead']}\n")
    return rows

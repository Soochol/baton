from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from baton.config import (
    BATON_ROOT,
    DEFAULT_HANDOFFS_DIR,
    ConfigError,
    ModelsConfig,
    RepoConfig,
    load_models_config,
    load_projects,
    load_repo_config,
    match_glob,
    render_agent_command,
    resolve_models,
)
from baton.flow import (
    STAGE_LABELS,
    Action,
    ChangeStage,
    CheckPRChecks,
    ChecksArtifact,
    CompleteMerged,
    CreateWorktree,
    EnterShipWait,
    EscalateHuman,
    ImplArtifact,
    LaunchWorker,
    PublishPR,
    ReviewArtifact,
    ReviewFinding,
    RunState,
    RunVerify,
    SendToWorker,
    TicketView,
    VerifyArtifact,
    Wait,
    WorkerState,
    current_stage,
    next_action,
    sha_matches,
)
from baton.github import (
    CheckRunInfo,
    ExternalCommandError,
    GitClient,
    GitHubClient,
    Issue,
    PullRequest,
    extract_job_id,
)
from baton.hc import HcClient, TerminalInfo, report_status, sanitize_terminal_name, self_terminal_id
from baton.statusboard import (
    CONFLICT_COMMENT_MARKER,
    HUMAN_COMMENT_MARKER,
    MERGED_COMMENT_MARKER,
    READY_COMMENT_MARKER,
    has_comment_marker,
    redact_secrets,
    render_statusboard,
    upsert_statusboard,
)

WAIT_POLL_SECONDS = 30
HUMAN_WAIT_SECONDS = 60
_CHECK_PASS_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_CHECK_FAIL_CONCLUSIONS = {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
_MAX_JOB_LOG_LINES = 120
_MAX_TOTAL_CHECKS_LOG_LINES = 300
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_GH_LOG_HEADER_RE = re.compile(
    r"^[^\t]+\t([^\t]+)\t\ufeff?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?(?: (.*)|$)"
)
_GH_ERROR_RE = re.compile(r"##\[error\]\s*")


def _clean_gh_job_log_entries(raw_log: str) -> list[tuple[str | None, bool, str]]:
    """Parse raw GitHub Actions job log into (step_name, is_step_header, cleaned_line) entries."""
    if not raw_log:
        return []
    raw_lines = raw_log.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()

    entries: list[tuple[str | None, bool, str]] = []
    current_step: str | None = None
    for raw_line in raw_lines:
        raw_line = raw_line.rstrip("\r")
        match = _GH_LOG_HEADER_RE.match(raw_line)
        if match:
            step_name: str | None = match.group(1)
            content = match.group(2) if match.group(2) is not None else ""
        else:
            step_name = None
            content = raw_line
        content = _ANSI_ESCAPE_RE.sub("", content).rstrip("\r")
        if "\r" in content:
            content = content.rsplit("\r", 1)[-1]
        content = content.lstrip("\ufeff")
        stripped = content.lstrip()
        if stripped.startswith("##[group]") or stripped.startswith("##[endgroup]"):
            continue
        if "##[error]" in content:
            content = _GH_ERROR_RE.sub("오류: ", content).rstrip()
        if step_name is not None and step_name != current_step:
            entries.append((step_name, True, f"## {step_name}"))
            current_step = step_name
        entries.append((step_name, False, content))
    return entries


def _clean_gh_job_log(raw_log: str) -> list[str]:
    """Strip GitHub Actions job/step/timestamp prefixes, ANSI codes, and group markers."""
    return [line for _, _, line in _clean_gh_job_log_entries(raw_log)]


def _tail_cleaned_log(entries: Sequence[tuple[str | None, bool, str]], limit: int) -> list[str]:
    """Return the last `limit` lines, restoring `## <step>` at the top if the slice cut it off."""
    if limit <= 0 or not entries:
        return []
    if len(entries) <= limit:
        return [line for _, _, line in entries]
    tail = entries[-limit:]
    first_step, is_header, _ = tail[0]
    if first_step is not None and not is_header and limit >= 2:
        tail = entries[-(limit - 1) :]
        next_step, next_is_header, _ = tail[0]
        if next_step is not None and not next_is_header:
            return [f"## {next_step}"] + [line for _, _, line in tail]
    return [line for _, _, line in tail]


def _format_checks_failure_log(
    failed_items: Sequence[CheckRunInfo],
    required: Sequence[str],
    fetch_log: Callable[[str], str | None],
) -> str:
    """Format failed GitHub check logs with summary header, filtered job logs, and line limits."""
    required_set = set(required)
    non_required = [item for item in failed_items if item.name not in required_set]
    log_targets = non_required if non_required else list(failed_items)

    header_lines = ["실패한 검사:"]
    for item in failed_items:
        url_str = item.details_url or "(URL 없음)"
        header_lines.append(f"- {item.name} ({item.conclusion}): {url_str}")

    job_entries: list[tuple[str, list[tuple[str | None, bool, str]]]] = []
    for item in log_targets:
        job_id = extract_job_id(item.details_url)
        raw_log = fetch_log(job_id) if job_id else None
        url_str = item.details_url or "(URL 없음)"
        if not job_id:
            entries: list[tuple[str | None, bool, str]] = [(None, False, f"(job ID 없음: {url_str})")]
        elif raw_log is None:
            entries = [(None, False, f"(로그 조회 실패: {url_str})")]
        else:
            parsed = _clean_gh_job_log_entries(raw_log)
            if not parsed or not any(line.strip() for _, _, line in parsed):
                entries = [(None, False, f"(로그 없음: {url_str})")]
            else:
                entries = parsed
        job_entries.append((item.name, entries))

    allocs = [min(len(entries), _MAX_JOB_LOG_LINES) for _, entries in job_entries]
    remaining = _MAX_TOTAL_CHECKS_LOG_LINES - len(header_lines)
    if job_entries and remaining > 0:
        budget = remaining - 2 * len(job_entries)
        if budget >= len(job_entries):
            while sum(allocs) > budget:
                max_val = max(allocs)
                if max_val == 0:
                    break
                for i, val in enumerate(allocs):
                    if val == max_val and sum(allocs) > budget:
                        allocs[i] -= 1
        elif budget >= 0:
            allocs = [min(alloc, 1) for alloc in allocs]
            for i in range(len(allocs)):
                if sum(allocs) <= budget:
                    break
                if allocs[i] > 0:
                    allocs[i] = 0
        else:
            keep_count = remaining // 3
            drop_count = len(job_entries) - keep_count
            job_entries = job_entries[drop_count:]
            allocs = [min(alloc, 1) for alloc in allocs[drop_count:]]
    elif remaining <= 0:
        job_entries = []
        allocs = []

    lines = list(header_lines)
    for (name, entries), alloc in zip(job_entries, allocs):
        lines.append("")
        lines.append(f"# {name}")
        lines.extend(_tail_cleaned_log(entries, alloc))
    if len(lines) > _MAX_TOTAL_CHECKS_LOG_LINES:
        lines = lines[:_MAX_TOTAL_CHECKS_LOG_LINES]
    return "\n".join(lines) + "\n"


def parse_ticket_ref(ticket_ref: str) -> tuple[str, int]:
    if "#" not in ticket_ref:
        raise ValueError(f"티켓 형식이 '<owner/name>#<번호>'가 아닙니다: {ticket_ref!r}")
    repo_slug, num_str = ticket_ref.rsplit("#", 1)
    if "/" not in repo_slug or not num_str.isdigit():
        raise ValueError(f"티켓 형식이 '<owner/name>#<번호>'가 아닙니다: {ticket_ref!r}")
    return repo_slug.strip(), int(num_str)


def resolve_repo_path_for_slug(
    repo_slug: str,
    gh: GitHubClient,
    *,
    explicit_path: Path | None = None,
    projects_path: Path | None = None,
) -> Path:
    if explicit_path is not None:
        return explicit_path.expanduser().resolve()

    cwd = Path.cwd().resolve()
    if (cwd / "baton.toml").exists():
        try:
            if gh.resolve_repo_slug(cwd) == repo_slug:
                return cwd
        except Exception:
            pass

    for entry in load_projects(projects_path):
        if entry.path.exists():
            try:
                if gh.resolve_repo_slug(entry.path) == repo_slug:
                    return entry.path
            except Exception:
                continue

    raise ConfigError(f"'{repo_slug}'에 해당하는 로컬 저장소 경로를 찾을 수 없습니다.")


def find_or_create_handoff_dir(
    project_name: str,
    issue_number: int,
    *,
    handoffs_root: Path | None = None,
    today: str | None = None,
) -> Path:
    root = (handoffs_root or DEFAULT_HANDOFFS_DIR) / project_name
    root.mkdir(parents=True, exist_ok=True)
    suffix = f"-issue-{issue_number}"
    for child in sorted(root.iterdir()):
        if child.is_dir() and child.name != "_done" and child.name.endswith(suffix):
            return child
    date_str = today or datetime.now().strftime("%Y-%m-%d")
    target = root / f"{date_str}{suffix}"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _now_short() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _next_numbered_path(handoff_dir: Path, prefix: str, suffix: str) -> tuple[int, Path]:
    idx = 1
    while (handoff_dir / f"{prefix}.{idx}{suffix}").exists():
        idx += 1
    return idx, handoff_dir / f"{prefix}.{idx}{suffix}"


def _next_artifact_paths(handoff_dir: Path, prefix: str, *, min_index: int = 1) -> tuple[int, Path, Path]:
    idx = max(1, min_index)
    while (handoff_dir / f"{prefix}.{idx}.json").exists() or (handoff_dir / f"{prefix}.{idx}.log").exists():
        idx += 1
    return idx, handoff_dir / f"{prefix}.{idx}.json", handoff_dir / f"{prefix}.{idx}.log"


def _check_sort_key(item: CheckRunInfo) -> tuple[int, float]:
    non_stale = 0 if item.conclusion == "STALE" else 1
    raw_ts = item.completed_at or item.started_at
    ts_val = 0.0
    if raw_ts:
        try:
            ts_val = datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            ts_val = 0.0
    return (non_stale, ts_val)


def _latest_numbered_path(handoff_dir: Path, prefix: str, suffix: str) -> tuple[int, Path] | None:
    best_idx = 0
    best_path: Path | None = None
    for path in handoff_dir.glob(f"{prefix}.*{suffix}"):
        middle = path.name[len(prefix) + 1 : len(path.name) - len(suffix)]
        if middle.isdigit():
            idx = int(middle)
            if idx > best_idx:
                best_idx = idx
                best_path = path
    if best_path is None:
        return None
    return best_idx, best_path


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _parse_impl_artifact(path: Path) -> ImplArtifact | None:
    data = _load_json(path)
    if not data:
        return None
    head = data.get("head")
    title = data.get("title")
    if not isinstance(head, str) or not head.strip():
        return None
    if not isinstance(title, str) or not title.strip():
        return None
    summary = data.get("summary", "")
    if not isinstance(summary, str):
        summary = str(summary)
    return ImplArtifact(head=head.strip(), title=title.strip(), summary=summary.strip())


def _parse_verify_artifact(path: Path) -> VerifyArtifact | None:
    data = _load_json(path)
    if not data:
        return None
    head = data.get("head")
    passed = data.get("passed")
    if not isinstance(head, str) or not isinstance(passed, bool):
        return None
    failed_cmd = data.get("failed_command")
    return VerifyArtifact(
        head=head.strip(),
        passed=passed,
        failed_command=str(failed_cmd) if failed_cmd else None,
        log_tail=str(data.get("log_tail", "")),
        timed_out=bool(data.get("timed_out", False)),
    )


def _parse_checks_artifact(path: Path) -> ChecksArtifact | None:
    data = _load_json(path)
    if not data:
        return None
    head = data.get("head")
    passed = data.get("passed")
    if not isinstance(head, str) or not isinstance(passed, bool):
        return None
    raw_failed = data.get("failed", [])
    failed = [str(item) for item in raw_failed] if isinstance(raw_failed, list) else []
    return ChecksArtifact(
        head=head.strip(),
        passed=passed,
        failed=failed,
        timed_out=bool(data.get("timed_out", False)),
    )


def _parse_review_artifact(
    path: Path,
    *,
    stamp_head: str | None = None,
    require_head: bool = False,
) -> ReviewArtifact | None:
    data = _load_json(path)
    if not data:
        return None
    raw_findings = data.get("findings")
    if not isinstance(raw_findings, list):
        return None
    findings: list[ReviewFinding] = []
    for item in raw_findings:
        if not isinstance(item, dict):
            return None
        sev = str(item.get("severity", "")).lower().strip()
        if sev not in ("high", "medium", "low"):
            return None
        findings.append(
            ReviewFinding(
                severity=sev,
                file=str(item.get("file", "")),
                summary=str(item.get("summary", "")),
            )
        )
    raw_head = data.get("head")
    head = raw_head.strip() if isinstance(raw_head, str) else ""
    if not head:
        if require_head:
            return None
        if stamp_head:
            head = stamp_head.strip()
            data["head"] = head
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return ReviewArtifact(findings=findings, head=head)


def cleanup_ticket_terminals(
    hc: HcClient,
    ticket_ref: str,
    *,
    skip_terminal: Callable[[TerminalInfo], bool] | None = None,
) -> None:
    """Kill and remove hc terminals belonging to `ticket_ref` unless skipped."""
    terminals = hc.ls(all_terminals=True, labels={"harness.ticket": ticket_ref})
    for t in terminals:
        if skip_terminal is not None and skip_terminal(t):
            continue
        target = t.id or t.name
        if not target:
            continue
        detail = hc.get(target)
        info = detail if detail is not None else t
        if "harness.ticket" in info.labels and info.labels["harness.ticket"] != ticket_ref:
            continue
        if skip_terminal is not None and skip_terminal(info):
            continue
        final_target = info.id or info.name or target
        if info.is_live:
            hc.kill(final_target)
        hc.rm(final_target)


class TicketLead:
    def __init__(
        self,
        ticket_ref: str,
        *,
        repo_path: Path | None = None,
        projects_path: Path | None = None,
        models_path: Path | None = None,
        handoffs_root: Path | None = None,
        gh: GitHubClient | None = None,
        git: GitClient | None = None,
        hc: HcClient | None = None,
        status_reporter: Callable[[str], bool] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        tab_rename_sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.ticket_ref = ticket_ref
        self.repo_slug, self.issue_number = parse_ticket_ref(ticket_ref)
        self.gh = gh or GitHubClient()
        self.git = git or GitClient()
        self.hc = hc or HcClient()
        self._report_status = status_reporter or (lambda s: report_status(s))
        self._sleep = sleep_fn
        self._tab_rename_sleep = tab_rename_sleep_fn
        self._now = now_fn
        self._herdr_space_checked = False
        self._herdr_space_id: str | None = None

        self.repo_path = resolve_repo_path_for_slug(
            self.repo_slug,
            self.gh,
            explicit_path=repo_path,
            projects_path=projects_path,
        )
        self.repo_cfg: RepoConfig = load_repo_config(self.repo_path)
        self.models_cfg: ModelsConfig = load_models_config(models_path)
        self.resolved_models, _ = resolve_models(self.models_cfg, self.repo_cfg)
        self.handoff_dir = find_or_create_handoff_dir(
            self.repo_path.name,
            self.issue_number,
            handoffs_root=handoffs_root,
        )
        self.runtime_path = self.handoff_dir / "runtime.json"
        self.log_path = self.handoff_dir / "lead.log"
        self.worktree_path = self.repo_cfg.worktrees / f"issue-{self.issue_number}"
        self.lead_name = sanitize_terminal_name(self.repo_path.name, f"-{self.issue_number}")

    def _log(self, msg: str) -> None:
        line = f"[{_now_iso()}] {msg}\n"
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    def _load_runtime(self, initial_stage: str | None) -> dict[str, Any]:
        data = _load_json(self.runtime_path)
        if data is not None:
            data.setdefault("worker_turns", {})
            data.setdefault("worker_sent_at", {})
            data.setdefault("was_human_blocked", False)
            data.setdefault("ship_announced", False)
            data.setdefault("merged_announced", False)
            data.setdefault("conflict_announced", False)
            data.setdefault("min_verify_index", 1)
            data.setdefault("min_checks_index", 1)
            data.setdefault("checks_started_at", None)
            data.setdefault("waiting_checks", False)
            data.setdefault("base_updates", 0)
            data.setdefault("in_update_base", False)
            data.setdefault("last_bounce_kind", None)
            data.setdefault("pre_update_head", None)
            data.setdefault("reviews", [])
            data.setdefault("followup_issue_number", None)
            data.setdefault("followup_issue_url", None)
            return data
        return {
            "ticket": self.ticket_ref,
            "stage": initial_stage,
            "stage_started_at": self._now(),
            "nudge_count": 0,
            "review_nudge_count": 0,
            "verify_bounces": 0,
            "review_bounces": 0,
            "base_updates": 0,
            "in_update_base": False,
            "last_bounce_kind": None,
            "pre_update_head": None,
            "min_verify_index": 1,
            "min_checks_index": 1,
            "checks_started_at": None,
            "waiting_checks": False,
            "pr_number": None,
            "pr_url": None,
            "active_review_index": None,
            "active_review_head": None,
            "reviews": [],
            "followup_issue_number": None,
            "followup_issue_url": None,
            "terminals": {},
            "worker_turns": {},
            "worker_sent_at": {},
            "was_human_blocked": False,
            "ship_announced": False,
            "merged_announced": False,
            "conflict_announced": False,
            "history": [],
        }

    def _save_runtime(self, runtime: dict[str, Any]) -> None:
        self.runtime_path.write_text(json.dumps(runtime, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _write_ticket_md(self, issue: Issue) -> None:
        ticket_file = self.handoff_dir / "ticket.md"
        content = f"# #{issue.number} {issue.title}\n\n{issue.body}\n"
        ticket_file.write_text(content, encoding="utf-8")

    def _record_history(self, runtime: dict[str, Any], stage: str, result: str, note: str = "") -> None:
        history = runtime.setdefault("history", [])
        history.append({"at": _now_short(), "stage": stage, "result": result, "note": note})

    def _set_stage_labels(
        self,
        issue: Issue,
        target_stage: str,
        *,
        extra_add: list[str] | None = None,
        extra_remove: list[str] | None = None,
    ) -> None:
        to_remove = [lbl for lbl in STAGE_LABELS if lbl in issue.labels and lbl != target_stage]
        for lbl in extra_remove or []:
            if lbl in issue.labels and lbl not in to_remove:
                to_remove.append(lbl)
        to_add: list[str] = []
        if target_stage not in issue.labels:
            to_add.append(target_stage)
        for lbl in extra_add or []:
            if lbl not in issue.labels and lbl not in to_add:
                to_add.append(lbl)
        if to_add or to_remove:
            self.gh.edit_issue_labels(self.repo_slug, issue.number, add=to_add, remove=to_remove)

    def _followup_label_text(self, runtime: dict[str, Any]) -> str | None:
        num = runtime.get("followup_issue_number")
        if not num:
            return None
        url = runtime.get("followup_issue_url")
        return f"#{num} ({url})" if url else f"#{num}"

    def _sync_statusboard(self, runtime: dict[str, Any], stage: str, note: str = "") -> None:
        body = render_statusboard(
            stage,
            pr_url=runtime.get("pr_url"),
            status_note=note,
            reviews=runtime.get("reviews", []),
            followup_issue=self._followup_label_text(runtime),
            history=runtime.get("history", []),
        )
        upsert_statusboard(self.gh, self.repo_slug, self.issue_number, body)

    def _worker_name(self, role: str) -> str:
        short_role = {"implementer": "impl", "reviewer": "review", "verify": "verify"}.get(role, role)
        return sanitize_terminal_name(self.repo_path.name, f"-{self.issue_number}-{short_role}")

    def _is_self_terminal(self, info: TerminalInfo) -> bool:
        self_id = self_terminal_id()
        if self_id and (info.id == self_id or info.name == self_id):
            return True
        if info.name and info.name == self.lead_name:
            return True
        return info.labels.get("harness.role") == "lead"

    def _enrich_terminal(self, info: TerminalInfo) -> TerminalInfo:
        target = info.id or info.name
        if not target:
            return info
        detail = self.hc.get(target)
        return detail if detail is not None else info

    def _find_worker(self, role: str, terminals: list[TerminalInfo], runtime: dict[str, Any]) -> TerminalInfo | None:
        expected_name = self._worker_name(role)
        short_suffix = {"implementer": "-impl", "reviewer": "-review", "verify": "-verify"}.get(role, f"-{role}")
        recorded = runtime.get("terminals", {}).get(role)

        candidates = [t for t in terminals if not self._is_self_terminal(t)]
        for t in candidates:
            if t.labels.get("harness.role") == role:
                return self._enrich_terminal(t)
        for t in candidates:
            if t.name == expected_name or (t.name and t.name.endswith(short_suffix)):
                return self._enrich_terminal(t)
        if recorded:
            for t in candidates:
                if t.id == recorded or t.name == recorded:
                    return self._enrich_terminal(t)
            direct = self.hc.get(str(recorded))
            if direct is not None and not self._is_self_terminal(direct):
                return direct
        for t in candidates:
            detail = self._enrich_terminal(t)
            if detail.labels.get("harness.role") == role:
                return detail
        return None

    def _to_worker_state(self, info: TerminalInfo | None, sent_turn: int | None) -> WorkerState:
        if info is None:
            return WorkerState(exists=False, live=False, status=None, turn=None, sent_turn=sent_turn)
        return WorkerState(
            exists=True,
            live=info.is_live,
            status=info.status,
            turn=info.turn,
            sent_turn=sent_turn,
        )

    def _lookup_pr(self, runtime: dict[str, Any]) -> PullRequest | None:
        recorded_pr: PullRequest | None = None
        if runtime.get("pr_number"):
            recorded_pr = self.gh.get_pr(self.repo_slug, runtime["pr_number"])
            if recorded_pr is not None and recorded_pr.state != "CLOSED":
                return recorded_pr
        branch_pr = self.gh.find_pr_for_branch(self.repo_slug, f"h/{self.issue_number}", state="all")
        if branch_pr is not None and (recorded_pr is None or branch_pr.state == "OPEN"):
            return branch_pr
        return recorded_pr

    def _read_role_prompt(self, role: str) -> str:
        role_path = BATON_ROOT / "roles" / f"{role}.md"
        if not role_path.exists():
            raise ConfigError(f"역할 지시문 파일이 없습니다: {role_path}")
        return role_path.read_text(encoding="utf-8").strip()

    def _build_worker_task(
        self,
        role: str,
        *,
        extra_note: str = "",
        review_path: Path | None = None,
        pr_ref: str | None = None,
    ) -> str:
        worktree_rule = (
            f"모든 편집과 명령은 worktree {self.worktree_path} 안에서 한다"
            f"(cd {self.worktree_path} && ...). 메인 checkout의 파일은 고치지 않는다."
        )
        instructions = self._read_role_prompt(role)
        ticket_path = self.handoff_dir / "ticket.md"
        if role == "implementer":
            impl_path = self.handoff_dir / "impl.json"
            parts = [
                worktree_rule,
                "",
                instructions,
                "",
                f"과제: 이슈 #{self.issue_number}을 구현하고 커밋한 뒤 결과를 기록하시오.",
                f"ticket.md: {ticket_path}",
                f"impl.json: {impl_path}",
                f"worktree: {self.worktree_path}",
            ]
        elif role == "reviewer":
            out_path = review_path or (self.handoff_dir / "review.1.json")
            parts = [
                worktree_rule,
                "",
                instructions,
                "",
                f"과제: 이슈 #{self.issue_number}의 PR diff를 리뷰하고 결과를 기록하시오.",
                f"ticket.md: {ticket_path}",
            ]
            if pr_ref:
                parts.append(f"pr: {pr_ref}")
            parts.append(f"review.json: {out_path}")
        else:
            parts = [worktree_rule, "", instructions, "", f"ticket.md: {ticket_path}"]
        if extra_note:
            parts.extend(["", f"추가 지시: {extra_note}"])
        return "\n".join(parts)

    def _build_update_base_task(self, base_branch: str) -> str:
        ticket_path = self.handoff_dir / "ticket.md"
        impl_path = self.handoff_dir / "impl.json"
        return "\n".join(
            [
                f"모든 편집과 명령은 worktree {self.worktree_path} 안에서 한다"
                f"(cd {self.worktree_path} && ...). 메인 checkout의 파일은 고치지 않는다.",
                "",
                f"worktree {self.worktree_path}에서 `git fetch origin` 후 "
                f"`git merge origin/{base_branch}`로 최신 기본 브랜치를 합친다. "
                "충돌을 풀 때 양쪽의 변경을 모두 살린다. 시험을 돌리고 머지 커밋을 만든다. "
                "`impl.json`을 새 head로 다시 쓰고 턴을 끝낸다.",
                "금지: `git push`하지 않는다. `gh` 명령을 쓰지 않는다. 다른 에이전트를 띄우지 않는다.",
                "",
                f"ticket.md: {ticket_path}",
                f"impl.json: {impl_path}",
                'impl.json 형식: {"head": "<40자리 commit SHA>", "title": "<PR 제목>", "summary": "<요약>"}',
            ]
        )

    def _get_herdr_space_id(self) -> str | None:
        if self._herdr_space_checked:
            return self._herdr_space_id
        self_id = self_terminal_id()
        if not self_id:
            self._herdr_space_checked = True
            return None
        try:
            info = self.hc.get(self_id)
        except (ExternalCommandError, OSError):
            return None
        self._herdr_space_checked = True
        if info is not None:
            sid = info.labels.get("herdr.space", "").strip()
            self._herdr_space_id = sid or None
        return self._herdr_space_id

    def _worker_tab_name(self, role: str, *, action_kind: str = "") -> str | None:
        if action_kind == "update_base" or role == "fixer":
            return f"#{self.issue_number} 고치기"
        if role == "implementer":
            return f"#{self.issue_number} 구현"
        if role == "reviewer":
            return f"#{self.issue_number} 리뷰"
        return None

    def _launch_worker(
        self,
        role: str,
        runtime: dict[str, Any],
        *,
        extra_note: str = "",
        review_path: Path | None = None,
        pr_ref: str | None = None,
        task_override: str | None = None,
        action_kind: str = "",
    ) -> str:
        role_model = self.resolved_models[role]
        agent_spec = self.models_cfg.agents[role_model.agent]
        task = task_override or self._build_worker_task(
            role, extra_note=extra_note, review_path=review_path, pr_ref=pr_ref
        )
        cmd = render_agent_command(agent_spec, role_model.model, task)
        name = self._worker_name(role)

        existing = self.hc.get(name)
        if existing is not None:
            if existing.is_live:
                runtime.setdefault("terminals", {})[role] = existing.id or name
                if role not in runtime.setdefault("worker_turns", {}):
                    runtime["worker_turns"][role] = existing.turn if existing.turn is not None else 0
                runtime.setdefault("worker_sent_at", {}).setdefault(role, self._now())
                return existing.id or name
            self.hc.rm(name)

        labels = {"harness.ticket": self.ticket_ref, "harness.role": role}
        space_id = self._get_herdr_space_id()
        if space_id:
            labels["herdr.space"] = space_id

        res = self.hc.run(
            cmd,
            name=name,
            cwd=self.repo_path,
            labels=labels,
            bg=True,
            no_notify=True,
        )
        term_id = str(res.get("id") or res.get("address") or name)
        info = self.hc.get(term_id)
        raw_turn = info.turn if (info is not None and info.turn is not None) else res.get("turn")
        launch_turn = int(raw_turn) if isinstance(raw_turn, (int, float)) and not isinstance(raw_turn, bool) else 0
        if space_id:
            tab_name = self._worker_tab_name(role, action_kind=action_kind)
            if tab_name and not self.hc.rename_terminal_tab(
                term_id,
                tab_name,
                space_id=space_id,
                sleep_fn=self._tab_rename_sleep,
            ):
                self._log(f"경고: 작업자 탭 이름을 바꾸지 못했습니다 ({term_id}, {tab_name})")

        runtime.setdefault("terminals", {})[role] = term_id
        runtime.setdefault("worker_turns", {})[role] = launch_turn
        runtime.setdefault("worker_sent_at", {})[role] = self._now()
        self._log(
            f"작업자 실행: role={role}, terminal={term_id}, turn={launch_turn}, "
            f"agent={role_model.agent}/{role_model.model}"
        )
        return term_id

    def _archive_impl_json(self) -> Path | None:
        impl_path = self.handoff_dir / "impl.json"
        if not impl_path.exists():
            return None
        _, dest = _next_numbered_path(self.handoff_dir, "impl", ".json")
        shutil.move(str(impl_path), str(dest))
        return dest

    def _select_verify_commands(self) -> tuple[list[str], list[str]]:
        steps = self.repo_cfg.verify_steps
        if not steps:
            return [], []

        changed_files: list[str] | None = None
        if any(step.when for step in steps):
            base_branch = self.gh.get_default_branch(self.repo_slug)
            changed_files = self.git.changed_files_against_base(self.worktree_path, base_branch)

        selected: list[str] = []
        skipped: list[str] = []
        for step in steps:
            if not step.when:
                selected.append(step.run)
                continue
            assert changed_files is not None
            if any(match_glob(pat, path) for path in changed_files for pat in step.when):
                selected.append(step.run)
            else:
                skipped.append(step.run)
        return selected, skipped

    def _run_verify(self, head: str, runtime: dict[str, Any]) -> None:
        idx, json_path, log_path = _next_artifact_paths(
            self.handoff_dir,
            "verify",
            min_index=int(runtime.get("min_verify_index", 1)),
        )
        commands, skipped_commands = self._select_verify_commands()

        if not commands:
            empty_msg = (
                "일치하는 verify 명령 없음 (건너뜀)\n"
                if skipped_commands
                else "verify.local 명령 없음 (통과 처리)\n"
            )
            log_path.write_text(empty_msg, encoding="utf-8")
            result = {
                "passed": True,
                "failed_command": None,
                "log_tail": "",
                "head": head,
                "timed_out": False,
                "ran_commands": [],
                "skipped_commands": skipped_commands,
            }
            json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            msg = f"검증 #{idx} 건너뜀 (돌릴 명령 없음)"
            self._record_history(runtime, "h:verify", msg, "")
            self._log(msg)
            return

        logs: list[str] = []
        ran_commands: list[str] = []
        failed_command: str | None = None
        timed_out = False
        verify_name = self._worker_name("verify")
        verify_timeout_seconds = max(1, int(self.repo_cfg.verify_timeout_minutes)) * 60
        stage_elapsed = max(0.0, self._now() - float(runtime.get("stage_started_at") or self._now()))
        deadline = self._now() + max(1.0, verify_timeout_seconds - stage_elapsed)

        for cmd_str in commands:
            remaining = int(deadline - self._now())
            if remaining <= 0:
                timed_out = True
                failed_command = cmd_str
                break

            ran_commands.append(cmd_str)
            existing = self.hc.get(verify_name)
            if existing is not None:
                if existing.is_live:
                    self.hc.kill(verify_name)
                self.hc.rm(verify_name)

            run_res = self.hc.run(
                ["sh", "-c", cmd_str],
                name=verify_name,
                cwd=self.worktree_path,
                labels={"harness.ticket": self.ticket_ref, "harness.role": "verify"},
                bg=True,
                no_notify=True,
            )
            verify_target = str(run_res.get("id") or run_res.get("address") or verify_name)
            wait_res = self.hc.wait(verify_target, timeout=remaining)
            info = self.hc.get(verify_target)
            cmd_timed_out = wait_res.get("reason") == "timeout" or (info is not None and info.is_live)
            if info is not None and info.is_live:
                self.hc.kill(verify_target)
            output = self.hc.read(verify_target, lines=200)
            self.hc.rm(verify_target)

            logs.append(f"$ {cmd_str}\n{output}\n")
            if cmd_timed_out:
                timed_out = True
                failed_command = cmd_str
                break
            exit_code = info.exit_code if info is not None else 1
            if exit_code != 0:
                failed_command = cmd_str
                break

        full_log = "\n".join(logs)
        log_path.write_text(full_log, encoding="utf-8")
        tail_lines = full_log.splitlines()[-50:]
        log_tail = "\n".join(tail_lines)[-4000:]
        passed = failed_command is None and not timed_out
        payload = {
            "passed": passed,
            "failed_command": failed_command,
            "log_tail": log_tail,
            "head": head,
            "timed_out": timed_out,
            "ran_commands": ran_commands,
            "skipped_commands": skipped_commands,
        }
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        summary_counts = f"{len(ran_commands)}개 실행, {len(skipped_commands)}개 건너뜀"
        if passed:
            result_msg = f"검증 #{idx} 통과 ({summary_counts})"
            history_note = ""
        elif timed_out:
            result_msg = f"검증 #{idx} 시간 초과 ({failed_command})"
            history_note = log_path.name
        else:
            result_msg = f"검증 #{idx} 실패 ({failed_command})"
            history_note = log_path.name
        self._record_history(runtime, "h:verify", result_msg, history_note)
        self._log(result_msg)

    def _write_checks_timeout_artifact(self, head: str, runtime: dict[str, Any]) -> None:
        idx, json_path, _ = _next_artifact_paths(
            self.handoff_dir,
            "checks",
            min_index=int(runtime.get("min_checks_index", 1)),
        )
        payload = {"head": head, "passed": False, "failed": [], "timed_out": True}
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        runtime["waiting_checks"] = False
        runtime["checks_started_at"] = None
        msg = f"GitHub 검사 #{idx} 시간 초과"
        self._record_history(runtime, "h:verify", msg, "")
        self._log(msg)

    def _check_pr_checks(self, head: str, pr: PullRequest | None, runtime: dict[str, Any]) -> bool:
        pr_ref: str | int | None = pr.number if pr is not None else runtime.get("pr_number")
        if pr_ref is None:
            runtime["waiting_checks"] = True
            return False

        checks_res = self.gh.get_pr_checks(self.repo_slug, pr_ref)
        if checks_res is None or not sha_matches(checks_res.head_oid, head):
            runtime["waiting_checks"] = True
            return False

        by_name: dict[str, CheckRunInfo] = {}
        for item in checks_res.checks:
            prev = by_name.get(item.name)
            if prev is None or _check_sort_key(item) >= _check_sort_key(prev):
                by_name[item.name] = item

        required = self.repo_cfg.checks.required
        required_failed = [
            req
            for req in required
            if (c := by_name.get(req)) is not None
            and c.status == "COMPLETED"
            and c.conclusion in _CHECK_FAIL_CONCLUSIONS
        ]
        if required_failed:
            failed_items = [
                c
                for c in by_name.values()
                if c.status == "COMPLETED" and c.conclusion in _CHECK_FAIL_CONCLUSIONS
            ]
            if not failed_items:
                failed_items = [by_name[req] for req in required_failed]

            idx, json_path, log_path = _next_artifact_paths(
                self.handoff_dir,
                "checks",
                min_index=int(runtime.get("min_checks_index", 1)),
            )
            log_text = _format_checks_failure_log(
                failed_items,
                required,
                lambda job_id: self.gh.get_job_failed_log(self.repo_slug, job_id),
            )
            log_path.write_text(log_text, encoding="utf-8")

            failed_names = list(dict.fromkeys(c.name for c in failed_items))
            payload = {"head": head, "passed": False, "failed": failed_names, "timed_out": False}
            json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            runtime["waiting_checks"] = False
            runtime["checks_started_at"] = None
            names_str = ", ".join(failed_names)
            msg = f"GitHub 검사 #{idx} 실패 ({names_str})"
            self._record_history(runtime, "h:verify", msg, log_path.name)
            self._log(msg)
            return True

        all_passed = all(
            (c := by_name.get(req)) is not None
            and c.status == "COMPLETED"
            and c.conclusion in _CHECK_PASS_CONCLUSIONS
            for req in required
        )
        if all_passed:
            idx, json_path, _ = _next_artifact_paths(
                self.handoff_dir,
                "checks",
                min_index=int(runtime.get("min_checks_index", 1)),
            )
            payload = {"head": head, "passed": True, "failed": [], "timed_out": False}
            json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            runtime["waiting_checks"] = False
            runtime["checks_started_at"] = None
            names_str = ", ".join(required)
            msg = f"GitHub 검사 #{idx} 통과 ({names_str})"
            self._record_history(runtime, "h:verify", msg, "")
            self._log(msg)
            return True

        runtime["waiting_checks"] = True
        return False

    def _cleanup_stage_workers(self, roles: Sequence[str], runtime: dict[str, Any]) -> None:
        terminals = self.hc.ls(all_terminals=True, labels={"harness.ticket": self.ticket_ref})
        for role in roles:
            worker = self._find_worker(role, terminals, runtime)
            if worker is not None and not self._is_self_terminal(worker):
                target = worker.id or worker.name
                if target:
                    if worker.is_live:
                        self.hc.kill(target)
                    self.hc.rm(target)
            runtime.get("terminals", {}).pop(role, None)
            runtime.get("worker_turns", {}).pop(role, None)
            runtime.get("worker_sent_at", {}).pop(role, None)

    def _cleanup_workers(self, runtime: dict[str, Any]) -> None:
        cleanup_ticket_terminals(self.hc, self.ticket_ref, skip_terminal=self._is_self_terminal)
        runtime["terminals"] = {}
        runtime["worker_turns"] = {}
        runtime["worker_sent_at"] = {}

    def _record_review_round(self, runtime: dict[str, Any], round_num: int, review_art: ReviewArtifact) -> None:
        reviews: list[dict[str, Any]] = runtime.setdefault("reviews", [])
        if any(r.get("round") == round_num for r in reviews):
            return
        reviews.append(
            {
                "round": round_num,
                "findings": [
                    {"severity": f.severity, "file": f.file, "summary": f.summary}
                    for f in review_art.findings
                ],
            }
        )

    def _ensure_followup_issue(self, runtime: dict[str, Any], issue: Issue, review_art: ReviewArtifact) -> None:
        if runtime.get("followup_issue_number"):
            return
        non_high = [f for f in review_art.findings if f.severity.lower() in ("medium", "low")]
        if not non_high:
            return
        title = f"후속: #{issue.number} 리뷰 지적 {len(non_high)}건"
        pr_num = runtime.get("pr_number")
        pr_line = f"- 원본 PR: #{pr_num}" if pr_num else "- 원본 PR: 없음"
        lines = [
            f"- 원본 이슈: #{issue.number}",
            pr_line,
            "",
            "## 리뷰 지적 목록",
        ]
        for f in non_high:
            lines.append(f"- [{f.severity}] `{redact_secrets(f.file)}`: {redact_secrets(f.summary)}")
        body = "\n".join(lines) + "\n"
        ref = self.gh.create_issue(self.repo_slug, title, body, labels=["h:followup"])
        runtime["followup_issue_number"] = ref.number
        runtime["followup_issue_url"] = ref.url
        self._save_runtime(runtime)
        self._log(f"후속 이슈 생성: #{ref.number} ({ref.url})")

    def _escalate_human(
        self,
        runtime: dict[str, Any],
        issue: Issue,
        stage: str | None,
        reason: str,
        has_live_children: bool,
    ) -> tuple[Action, bool, bool, list[str]]:
        self._report_status("blocked")
        runtime["was_human_blocked"] = True
        to_add = [lbl for lbl in ("h:human", "h:needs-you") if lbl not in issue.labels]
        if to_add:
            self.gh.edit_issue_labels(self.repo_slug, issue.number, add=to_add)
        safe_reason = redact_secrets(reason)
        is_conflict = reason == "기본 브랜치와 충돌합니다"
        if is_conflict:
            already_posted = bool(runtime.get("conflict_announced")) or has_comment_marker(
                self.gh.list_comments(self.repo_slug, issue.number),
                CONFLICT_COMMENT_MARKER,
            )
            if not already_posted:
                self.gh.add_comment(self.repo_slug, issue.number, f"{CONFLICT_COMMENT_MARKER}\n{safe_reason}")
                self._record_history(runtime, stage or "-", "h:human", safe_reason)
            runtime["conflict_announced"] = True
        else:
            self.gh.add_comment(
                self.repo_slug, issue.number, f"{HUMAN_COMMENT_MARKER}\n사람 개입이 필요합니다: {safe_reason}"
            )
            self._record_history(runtime, stage or "-", "h:human", safe_reason)
        self._sync_statusboard(runtime, "h:human", f"사람 확인 필요: {safe_reason}")
        self._save_runtime(runtime)
        updated_labels = list(dict.fromkeys([*issue.labels, "h:human", "h:needs-you"]))
        return EscalateHuman(reason=reason), False, has_live_children, updated_labels

    def _impl_nudge_message(
        self,
        impl_art: ImplArtifact | None,
        worktree_head: str | None,
        worktree_dirty: bool,
    ) -> str:
        impl_path = self.handoff_dir / "impl.json"
        if worktree_dirty:
            return f"worktree에 커밋하지 않은 변경이 남아 있습니다. 커밋한 뒤 {impl_path}를 작성/갱신해 주세요."
        if impl_art is None:
            return f"impl.json 파일이 없거나 형식이 잘못되었습니다(head, title, summary 필요): {impl_path}"
        return (
            f"impl.json의 head({impl_art.head})가 worktree HEAD({worktree_head or '-'})와 다릅니다. "
            f"최신 커밋 SHA로 {impl_path}를 갱신해 주세요."
        )

    def _bump_min_verify_index(self, runtime: dict[str, Any]) -> None:
        latest_verify = _latest_numbered_path(self.handoff_dir, "verify", ".json")
        runtime["min_verify_index"] = (latest_verify[0] + 1) if latest_verify else 1

    def _bump_min_checks_index(self, runtime: dict[str, Any]) -> None:
        latest_checks = _latest_numbered_path(self.handoff_dir, "checks", ".json")
        runtime["min_checks_index"] = (latest_checks[0] + 1) if latest_checks else 1

    def step(self) -> tuple[Action, bool, bool, list[str]]:
        issue = self.gh.get_issue(self.repo_slug, self.issue_number)
        self._write_ticket_md(issue)
        stage = current_stage(issue.labels)
        runtime = self._load_runtime(stage)

        if "h:human" in issue.labels:
            runtime["was_human_blocked"] = True
            runtime["waiting_checks"] = False
        elif runtime.get("was_human_blocked"):
            runtime["was_human_blocked"] = False
            runtime["stage_started_at"] = self._now()
            runtime["nudge_count"] = 0
            runtime["review_nudge_count"] = 0
            runtime["verify_bounces"] = 0
            runtime["review_bounces"] = 0
            runtime["base_updates"] = 0
            runtime["in_update_base"] = False
            runtime["conflict_announced"] = False
            runtime["checks_started_at"] = None
            runtime["waiting_checks"] = False
            self._bump_min_verify_index(runtime)
            self._bump_min_checks_index(runtime)
            if stage == "h:ship-wait":
                if "h:needs-you" not in issue.labels:
                    self.gh.edit_issue_labels(self.repo_slug, issue.number, add=["h:needs-you"])
                    issue = replace(issue, labels=[*issue.labels, "h:needs-you"])
            elif "h:needs-you" in issue.labels:
                self.gh.edit_issue_labels(self.repo_slug, issue.number, remove=["h:needs-you"])
                issue = replace(issue, labels=[lbl for lbl in issue.labels if lbl != "h:needs-you"])
            self._log("h:human 해제 감지 — 단계 타이머와 재촉·반송 횟수 초기화")

        if stage and runtime.get("stage") != stage:
            runtime["stage"] = stage
            runtime["stage_started_at"] = self._now()
            runtime["checks_started_at"] = None
            runtime["waiting_checks"] = False

        worktree_exists = self.git.worktree_exists(self.repo_path, self.worktree_path)
        worktree_head = self.git.head_sha(self.worktree_path) if worktree_exists else None
        worktree_dirty = self.git.is_dirty(self.worktree_path) if worktree_exists else False

        impl_art = _parse_impl_artifact(self.handoff_dir / "impl.json")
        pr = self._lookup_pr(runtime)
        if pr is not None:
            runtime["pr_number"] = pr.number
            runtime["pr_url"] = pr.url
            if pr.mergeable == "MERGEABLE" and not runtime.get("in_update_base"):
                runtime["base_updates"] = 0
                runtime["conflict_announced"] = False

        latest_verify = _latest_numbered_path(self.handoff_dir, "verify", ".json")
        min_verify_idx = int(runtime.get("min_verify_index", 1))
        verify_art = (
            _parse_verify_artifact(latest_verify[1])
            if (latest_verify is not None and latest_verify[0] >= min_verify_idx)
            else None
        )

        checks_required = bool(self.repo_cfg.checks.required)
        latest_checks = _latest_numbered_path(self.handoff_dir, "checks", ".json")
        min_checks_idx = int(runtime.get("min_checks_index", 1))
        checks_art = (
            _parse_checks_artifact(latest_checks[1])
            if (latest_checks is not None and latest_checks[0] >= min_checks_idx)
            else None
        )

        review_art: ReviewArtifact | None = None
        active_review_idx = runtime.get("active_review_index")
        if active_review_idx is not None:
            r_path = self.handoff_dir / f"review.{active_review_idx}.json"
            review_art = _parse_review_artifact(
                r_path,
                stamp_head=str(runtime.get("active_review_head") or worktree_head or ""),
                require_head=False,
            )
        elif stage == "h:review":
            latest_review = _latest_numbered_path(self.handoff_dir, "review", ".json")
            if latest_review is not None:
                candidate = _parse_review_artifact(latest_review[1], require_head=True)
                if candidate is not None and sha_matches(candidate.head, worktree_head):
                    active_review_idx = latest_review[0]
                    runtime["active_review_index"] = active_review_idx
                    runtime["active_review_head"] = worktree_head or ""
                    review_art = candidate

        terminals = self.hc.ls(all_terminals=True, labels={"harness.ticket": self.ticket_ref})
        impl_info = self._find_worker("implementer", terminals, runtime)
        verify_info = self._find_worker("verify", terminals, runtime)
        review_info = self._find_worker("reviewer", terminals, runtime)

        worker_turns = runtime.get("worker_turns", {})
        has_live_children = any(info is not None and info.is_live for info in (impl_info, verify_info, review_info))

        elapsed = max(0.0, self._now() - float(runtime.get("stage_started_at") or self._now()))
        verify_timeout_seconds = max(1, int(self.repo_cfg.verify_timeout_minutes)) * 60
        checks_timeout_seconds = max(1, int(self.repo_cfg.checks.timeout_minutes)) * 60
        checks_elapsed = 0.0
        if (
            stage == "h:verify"
            and checks_required
            and verify_art is not None
            and verify_art.passed
            and sha_matches(verify_art.head, worktree_head)
            and (checks_art is None or not sha_matches(checks_art.head, worktree_head))
        ):
            if runtime.get("checks_started_at") is None:
                runtime["checks_started_at"] = self._now()
            checks_elapsed = max(0.0, self._now() - float(runtime["checks_started_at"]))
        skip_review_after_verify = False
        if (
            stage == "h:verify"
            and verify_art is not None
            and verify_art.passed
            and sha_matches(verify_art.head, worktree_head)
            and runtime.get("last_bounce_kind") == "update_base"
            and runtime.get("pre_update_head")
            and worktree_head
        ):
            base_branch = self.gh.get_default_branch(self.repo_slug)
            skip_review_after_verify = self.git.is_only_base_merge(
                self.worktree_path,
                str(runtime["pre_update_head"]),
                worktree_head,
                f"origin/{base_branch}",
            )

        ticket_view = TicketView(
            number=issue.number,
            labels=list(issue.labels),
            pr_head=pr.head_oid if pr else None,
            pr_url=pr.url if pr else runtime.get("pr_url"),
            pr_state=pr.state if pr else None,
            pr_merge_commit=pr.merge_commit_oid if pr else None,
            pr_mergeable=pr.mergeable if pr else None,
        )
        run_state = RunState(
            worktree_exists=worktree_exists,
            worktree_head=worktree_head,
            worktree_dirty=worktree_dirty,
            impl_worker=self._to_worker_state(impl_info, worker_turns.get("implementer")),
            verify_worker=self._to_worker_state(verify_info, worker_turns.get("verify")),
            review_worker=self._to_worker_state(review_info, worker_turns.get("reviewer")),
            impl_artifact=impl_art,
            verify_artifact=verify_art,
            checks_artifact=checks_art,
            review_artifact=review_art,
            nudge_count=int(runtime.get("nudge_count", 0)),
            review_nudge_count=int(runtime.get("review_nudge_count", 0)),
            verify_bounces=int(runtime.get("verify_bounces", 0)),
            review_bounces=int(runtime.get("review_bounces", 0)),
            base_updates=int(runtime.get("base_updates", 0)),
            in_update_base=bool(runtime.get("in_update_base", False)),
            skip_review_after_verify=skip_review_after_verify,
            checks_required=checks_required,
            verify_timeout_seconds=verify_timeout_seconds,
            checks_timeout_seconds=checks_timeout_seconds,
            checks_elapsed_seconds=checks_elapsed,
            stage_elapsed_seconds=elapsed,
        )

        action = next_action(ticket_view, run_state)
        self._log(f"stage={stage} action={action}")

        if isinstance(action, CreateWorktree):
            self._report_status("working")
            base_branch = self.gh.get_default_branch(self.repo_slug)
            self.git.ensure_worktree(self.repo_path, self.worktree_path, action.branch, base=f"origin/{base_branch}")
            self._set_stage_labels(issue, action.next_stage)
            runtime["stage"] = action.next_stage
            runtime["stage_started_at"] = self._now()
            runtime["checks_started_at"] = None
            runtime["waiting_checks"] = False
            self._record_history(runtime, "h:ready", "worktree 생성", action.branch)
            self._sync_statusboard(runtime, action.next_stage, "구현 진행 중")
            self._save_runtime(runtime)
            return action, False, has_live_children, issue.labels

        if isinstance(action, ChangeStage):
            self._report_status("working")
            self._set_stage_labels(issue, action.next_stage)
            runtime["stage"] = action.next_stage
            runtime["stage_started_at"] = self._now()
            runtime["checks_started_at"] = None
            runtime["waiting_checks"] = False
            if action.next_stage == "h:review":
                runtime["in_update_base"] = False
                runtime["last_bounce_kind"] = None
                runtime["pre_update_head"] = None
                next_idx, _ = _next_numbered_path(self.handoff_dir, "review", ".json")
                runtime["active_review_index"] = next_idx
                runtime["active_review_head"] = worktree_head or ""
                runtime["review_nudge_count"] = 0
            self._sync_statusboard(runtime, action.next_stage, f"{action.next_stage} 진행 중")
            self._save_runtime(runtime)
            return action, False, has_live_children, issue.labels

        if isinstance(action, PublishPR):
            self._report_status("working")
            try:
                self.git.push_branch(self.worktree_path, action.branch)
                created_new_pr = False
                if pr is None or pr.state != "OPEN":
                    base_branch = self.gh.get_default_branch(self.repo_slug)
                    pr_body = f"{action.summary}\n\nRefs #{issue.number}".strip()
                    pr = self.gh.create_pr(
                        self.repo_slug,
                        head=action.branch,
                        base=base_branch,
                        title=action.title,
                        body=pr_body,
                        cwd=self.worktree_path,
                    )
                    created_new_pr = True
                runtime["pr_number"] = pr.number
                runtime["pr_url"] = pr.url
            except ExternalCommandError as exc:
                return self._escalate_human(runtime, issue, stage, f"push 또는 PR 생성 실패: {exc}", has_live_children)

            self._set_stage_labels(issue, action.next_stage)
            runtime["stage"] = action.next_stage
            runtime["stage_started_at"] = self._now()
            runtime["checks_started_at"] = None
            runtime["waiting_checks"] = False
            self._record_history(
                runtime,
                "h:impl",
                "PR 생성" if created_new_pr else "커밋 push",
                pr.url or f"#{pr.number}",
            )
            self._sync_statusboard(runtime, action.next_stage, "검증 대기 중")
            self._save_runtime(runtime)
            return action, False, has_live_children, issue.labels

        if isinstance(action, LaunchWorker):
            self._report_status("working")
            review_path: Path | None = None
            pr_ref: str | None = None
            if action.role == "reviewer":
                idx = runtime.get("active_review_index")
                if idx is None:
                    idx, review_path = _next_numbered_path(self.handoff_dir, "review", ".json")
                    runtime["active_review_index"] = idx
                    runtime["active_review_head"] = worktree_head or ""
                else:
                    review_path = self.handoff_dir / f"review.{idx}.json"
                if pr is not None:
                    pr_ref = pr.url or str(pr.number)
                elif runtime.get("pr_url"):
                    pr_ref = str(runtime["pr_url"])
                elif runtime.get("pr_number"):
                    pr_ref = str(runtime["pr_number"])
            self._launch_worker(action.role, runtime, review_path=review_path, pr_ref=pr_ref)
            self._record_history(runtime, stage or "-", f"{action.role} 실행", "")
            self._sync_statusboard(runtime, stage or "h:impl", f"{action.role} 실행 중")
            self._save_runtime(runtime)
            return action, False, True, issue.labels

        if isinstance(action, SendToWorker):
            self._report_status("working")
            if action.archive_impl:
                self._archive_impl_json()

            review_path = None
            task_override: str | None = None
            extra_remove: list[str] = []
            force_new_worker = False
            history_result = f"{action.role} 전달"
            history_note = action.kind

            if action.kind == "update_base":
                if stage == "h:ship-wait":
                    runtime["in_update_base"] = True
                    runtime["pre_update_head"] = worktree_head or ""
                else:
                    runtime["base_updates"] = int(runtime.get("base_updates", 0)) + 1
                runtime["nudge_count"] = 0
                runtime["last_bounce_kind"] = "update_base"
                runtime["checks_started_at"] = None
                runtime["waiting_checks"] = False
                self._bump_min_verify_index(runtime)
                self._bump_min_checks_index(runtime)
                self._cleanup_stage_workers(("implementer", "reviewer", "verify"), runtime)
                base_branch = self.gh.get_default_branch(self.repo_slug)
                task_override = self._build_update_base_task(base_branch)
                extra_remove = ["h:needs-you"]
                force_new_worker = True
                msg = ""
                history_result = "기본 브랜치 반영"
                history_note = f"origin/{base_branch}"
            elif action.kind == "verify_failed":
                if runtime.get("in_update_base"):
                    runtime["base_updates"] = int(runtime.get("base_updates", 0)) + 1
                else:
                    runtime["verify_bounces"] = int(runtime.get("verify_bounces", 0)) + 1
                    runtime["last_bounce_kind"] = "verify_failed"
                runtime["nudge_count"] = 0
                runtime["checks_started_at"] = None
                runtime["waiting_checks"] = False
                self._bump_min_verify_index(runtime)
                self._bump_min_checks_index(runtime)
                self._cleanup_stage_workers(("reviewer", "verify"), runtime)
                v_latest = _latest_numbered_path(self.handoff_dir, "verify", ".json")
                v_json_str = str(v_latest[1]) if v_latest else str(self.handoff_dir)
                v_log_path = (self.handoff_dir / f"verify.{v_latest[0]}.log") if v_latest else None
                v_log_str = str(v_log_path) if (v_log_path is not None and v_log_path.exists()) else ""
                msg = f"검증 실패. 결과: {v_json_str} 로그: {v_log_str} — 수정 후 commit하고 impl.json을 다시 작성하세요."
            elif action.kind == "checks_failed":
                if runtime.get("in_update_base"):
                    runtime["base_updates"] = int(runtime.get("base_updates", 0)) + 1
                else:
                    runtime["verify_bounces"] = int(runtime.get("verify_bounces", 0)) + 1
                    runtime["last_bounce_kind"] = "checks_failed"
                runtime["nudge_count"] = 0
                runtime["checks_started_at"] = None
                runtime["waiting_checks"] = False
                self._bump_min_verify_index(runtime)
                self._bump_min_checks_index(runtime)
                self._cleanup_stage_workers(("reviewer", "verify"), runtime)
                c_latest = _latest_numbered_path(self.handoff_dir, "checks", ".json")
                c_json_str = str(c_latest[1]) if c_latest else str(self.handoff_dir)
                c_log_path = (self.handoff_dir / f"checks.{c_latest[0]}.log") if c_latest else None
                c_log_str = str(c_log_path) if (c_log_path is not None and c_log_path.exists()) else ""
                msg = f"GitHub 검사 실패. 결과: {c_json_str} 로그: {c_log_str} — 수정 후 commit하고 impl.json을 다시 작성하세요."
            elif action.kind == "review_findings":
                runtime["review_bounces"] = int(runtime.get("review_bounces", 0)) + 1
                runtime["nudge_count"] = 0
                runtime["last_bounce_kind"] = "review_findings"
                runtime["checks_started_at"] = None
                runtime["waiting_checks"] = False
                self._bump_min_verify_index(runtime)
                self._bump_min_checks_index(runtime)
                idx = int(runtime.get("active_review_index") or 1)
                if review_art is not None:
                    self._record_review_round(runtime, idx, review_art)
                r_file = self.handoff_dir / f"review.{idx}.json"
                self._cleanup_stage_workers(("reviewer", "verify"), runtime)
                msg = f"리뷰 high 지적 반영: {r_file} — 수정 후 commit하고 impl.json을 다시 작성하세요."
            elif action.kind == "review_nudge":
                runtime["review_nudge_count"] = int(runtime.get("review_nudge_count", 0)) + 1
                idx = runtime.get("active_review_index")
                if idx is None:
                    idx, review_path = _next_numbered_path(self.handoff_dir, "review", ".json")
                    runtime["active_review_index"] = idx
                    runtime["active_review_head"] = worktree_head or ""
                else:
                    review_path = self.handoff_dir / f"review.{idx}.json"
                msg = f"리뷰를 마쳤다면 {review_path} 파일을 형식에 맞게 작성해 주세요."
            else:
                runtime["nudge_count"] = int(runtime.get("nudge_count", 0)) + 1
                msg = self._impl_nudge_message(impl_art, worktree_head, worktree_dirty)

            if action.next_stage:
                self._set_stage_labels(issue, action.next_stage, extra_remove=extra_remove)
                runtime["stage"] = action.next_stage
                runtime["stage_started_at"] = self._now()

            worker_info = impl_info if action.role == "implementer" else review_info
            if not force_new_worker and worker_info is not None and worker_info.is_live:
                pre_turn = worker_info.turn if worker_info.turn is not None else 0
                runtime.setdefault("worker_turns", {})[action.role] = pre_turn
                runtime.setdefault("worker_sent_at", {})[action.role] = self._now()
                self.hc.send(worker_info.id or worker_info.name, msg)
            else:
                pr_ref = (pr.url or str(pr.number)) if pr is not None else runtime.get("pr_url")
                self._launch_worker(
                    action.role,
                    runtime,
                    extra_note=msg,
                    review_path=review_path,
                    pr_ref=pr_ref,
                    task_override=task_override,
                    action_kind=action.kind,
                )

            self._record_history(runtime, stage or "-", history_result, history_note)
            self._sync_statusboard(
                runtime,
                action.next_stage or stage or "h:impl",
                "기본 브랜치 반영 중" if action.kind == "update_base" else f"반송/재촉: {action.kind}",
            )
            self._save_runtime(runtime)
            return action, False, True, [lbl for lbl in issue.labels if lbl not in extra_remove]

        if isinstance(action, RunVerify):
            self._report_status("working")
            self._run_verify(action.head, runtime)
            self._sync_statusboard(runtime, "h:verify", "검증 완료")
            self._save_runtime(runtime)
            return action, False, False, issue.labels

        if isinstance(action, CheckPRChecks):
            self._report_status("working")
            was_waiting = bool(runtime.get("waiting_checks"))
            resolved = self._check_pr_checks(action.head, pr, runtime)
            if resolved:
                self._sync_statusboard(runtime, "h:verify", "GitHub 검사 확인 완료")
                self._save_runtime(runtime)
                return action, False, False, issue.labels
            if not was_waiting:
                self._sync_statusboard(runtime, "h:verify", "GitHub 검사 대기 중")
            self._save_runtime(runtime)
            return Wait(lead_status="working", reason="GitHub 검사 대기 중"), False, False, issue.labels

        if isinstance(action, EscalateHuman):
            if (
                stage == "h:verify"
                and checks_required
                and action.reason.startswith("GitHub 검사 시간 상한")
                and (checks_art is None or not checks_art.timed_out)
            ):
                self._write_checks_timeout_artifact(worktree_head or "", runtime)
            return self._escalate_human(runtime, issue, stage, action.reason, has_live_children)

        if isinstance(action, EnterShipWait):
            self._report_status("working")
            runtime["in_update_base"] = False
            runtime["last_bounce_kind"] = None
            runtime["pre_update_head"] = None
            runtime["checks_started_at"] = None
            runtime["waiting_checks"] = False
            round_idx = int(runtime.get("active_review_index") or 1)
            if review_art is not None:
                self._record_review_round(runtime, round_idx, review_art)
                self._ensure_followup_issue(runtime, issue, review_art)

            self._set_stage_labels(issue, "h:ship-wait", extra_add=["h:needs-you"])

            pr_note = f" ({action.pr_url})" if action.pr_url else ""
            already_announced = bool(runtime.get("ship_announced"))
            if not already_announced:
                existing_comments = self.gh.list_comments(self.repo_slug, issue.number)
                already_announced = has_comment_marker(existing_comments, READY_COMMENT_MARKER)
            if not already_announced:
                self.gh.add_comment(self.repo_slug, issue.number, f"{READY_COMMENT_MARKER}\nPR 준비됨{pr_note}")
            runtime["ship_announced"] = True

            history = runtime.get("history", [])
            if not any(row.get("stage") == "h:ship-wait" for row in history):
                self._record_history(runtime, "h:ship-wait", "PR 준비됨", action.pr_url or "")

            runtime["stage"] = "h:ship-wait"
            self._sync_statusboard(runtime, "h:ship-wait", "PR 준비됨 (사람 머지 대기)")
            self._cleanup_workers(runtime)
            self._save_runtime(runtime)
            self._report_status("blocked")
            updated_labels = [
                lbl for lbl in issue.labels if lbl not in STAGE_LABELS
            ] + ["h:ship-wait", "h:needs-you"]
            return action, False, False, list(dict.fromkeys(updated_labels))

        if isinstance(action, CompleteMerged):
            self._report_status("working")
            to_remove = [
                lbl
                for lbl in (*STAGE_LABELS, "h:needs-you")
                if lbl in issue.labels and lbl != "h:merged"
            ]
            to_add = ["h:merged"] if "h:merged" not in issue.labels else []
            if to_add or to_remove:
                self.gh.edit_issue_labels(self.repo_slug, issue.number, add=to_add, remove=to_remove)

            merge_sha = action.merge_commit or (pr.merge_commit_oid if pr else "") or "unknown"
            already_merged = bool(runtime.get("merged_announced"))
            if not already_merged:
                existing_comments = self.gh.list_comments(self.repo_slug, issue.number)
                already_merged = has_comment_marker(existing_comments, MERGED_COMMENT_MARKER)
            if not already_merged:
                self.gh.add_comment(self.repo_slug, issue.number, f"{MERGED_COMMENT_MARKER}\n머지됨: {merge_sha}")
            runtime["merged_announced"] = True

            if issue.state.upper() != "CLOSED":
                self.gh.close_issue(self.repo_slug, issue.number)

            branch = f"h/{issue.number}"
            self.git.remove_worktree(self.repo_path, self.worktree_path)
            self.git.delete_local_branch(self.repo_path, branch)
            if self.git.remote_branch_exists(self.repo_path, branch):
                self.git.delete_remote_branch(self.repo_path, branch)

            history = runtime.get("history", [])
            if not any(row.get("stage") == "h:merged" for row in history):
                self._record_history(runtime, "h:merged", "머지됨", merge_sha)

            runtime["stage"] = "h:merged"
            self._sync_statusboard(runtime, "h:merged", "머지 완료")
            self._cleanup_workers(runtime)
            self._save_runtime(runtime)
            self._report_status("done")
            return action, True, False, issue.labels

        if isinstance(action, Wait):
            if stage == "h:ship-wait":
                if not runtime.get("ship_announced"):
                    existing_comments = self.gh.list_comments(self.repo_slug, issue.number)
                    if not has_comment_marker(existing_comments, READY_COMMENT_MARKER):
                        pr_note = f" ({ticket_view.pr_url})" if ticket_view.pr_url else ""
                        self.gh.add_comment(self.repo_slug, issue.number, f"{READY_COMMENT_MARKER}\nPR 준비됨{pr_note}")
                    runtime["ship_announced"] = True
                    self._cleanup_workers(runtime)
                if "h:needs-you" not in issue.labels:
                    self.gh.edit_issue_labels(self.repo_slug, issue.number, add=["h:needs-you"])
                    issue = replace(issue, labels=[*issue.labels, "h:needs-you"])
            self._report_status(action.lead_status)
            self._save_runtime(runtime)
            return action, False, has_live_children, issue.labels

        return action, False, has_live_children, issue.labels

    def run(self, *, once: bool = False) -> int:
        self._report_status("working")
        while True:
            action, finished, has_live_children, labels = self.step()
            if finished or once:
                return 0
            if (
                isinstance(action, (EscalateHuman, EnterShipWait))
                or (isinstance(action, Wait) and action.lead_status == "blocked")
                or "h:human" in labels
            ):
                self._sleep(HUMAN_WAIT_SECONDS)
            elif isinstance(action, Wait):
                if has_live_children:
                    try:
                        wait_res = self.hc.wait(children="any", timeout=WAIT_POLL_SECONDS)
                    except (OSError, ValueError, RuntimeError):
                        self._sleep(WAIT_POLL_SECONDS)
                    else:
                        if wait_res.get("reason") == "children" and wait_res.get("children") == []:
                            self._sleep(WAIT_POLL_SECONDS)
                else:
                    self._sleep(WAIT_POLL_SECONDS)

from __future__ import annotations

import contextlib
import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from baton.alert import QUESTION_PREFIX
from baton.config import RepoConfig, default_issues_root
from baton.github import CheckRunInfo, ExternalCommandError, GitClient, GitHubClient, Issue, PullRequest
from baton.hc import HcClient, TerminalInfo
from baton.notes import NOTES_LABEL, notes_errors, post_notes
from baton.orca import OrcaClient, load_sessions
from baton.ticket_state import ensure_issue_dir, issue_dir_path, load_json

LAND_LABEL = "baton:land"
IMPL_LABEL = "baton:impl"
DIRECT_LABEL = "baton:direct"
HUMAN_LABELS = ("baton:human", "baton:needs-you")
LANDING_FILE = "landing.json"
IN_QUEUE = "landing"
RETURNED = "returned"
MAX_EJECTIONS = 3
PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}
FAILED = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}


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


def _latest_checks_by_name(checks: Sequence[CheckRunInfo]) -> dict[str, CheckRunInfo]:
    by_name: dict[str, CheckRunInfo] = {}
    for item in checks:
        prev = by_name.get(item.name)
        if prev is None or _check_sort_key(item) >= _check_sort_key(prev):
            by_name[item.name] = item
    return by_name


@dataclass(frozen=True)
class Landing:
    pr: int
    head: str
    branch: str
    notes: str
    stage: str
    worktree: str = ""
    terminal: str = ""
    program_pid: int = 0
    orca_worktree: str = ""
    keeps_local_branch: bool = False
    state: str = IN_QUEUE
    label_missing: bool = False
    ejections: int = 0
    done: tuple[str, ...] = ()


@dataclass(frozen=True)
class LandResult:
    errors: list[str]
    landing: Landing | None = None


def _landing_path(project_name: str, number: int, issues_root: Path | None) -> Path:
    return issue_dir_path(project_name, number, issues_root=issues_root) / LANDING_FILE


def load_landing(project_name: str, number: int, issues_root: Path | None = None) -> Landing | None:
    data = load_json(_landing_path(project_name, number, issues_root))
    if data is None:
        return None
    try:
        return Landing(**{**data, "done": tuple(data.get("done") or ())})
    except TypeError:
        return None


def load_landings(project_name: str, issues_root: Path | None = None) -> dict[int, Landing]:
    landings: dict[int, Landing] = {}
    for path in ((issues_root or default_issues_root()) / project_name).glob(f"*/{LANDING_FILE}"):
        landing = load_landing(project_name, int(path.parent.name), issues_root) if path.parent.name.isdigit() else None
        if landing is not None:
            landings[int(path.parent.name)] = landing
    return dict(sorted(landings.items()))


def save_landing(project_name: str, number: int, landing: Landing, issues_root: Path | None = None) -> None:
    path = ensure_issue_dir(project_name, number, issues_root=issues_root) / LANDING_FILE
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps(asdict(landing), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    draft.replace(path)


def forget_landing(project_name: str, number: int, issues_root: Path | None = None) -> None:
    _landing_path(project_name, number, issues_root).unlink(missing_ok=True)


def ejected_message(ticket: str, landing: Landing) -> str:
    return (
        f"{ticket}의 PR #{landing.pr}이 머지되지 못하고 돌아왔다. PR의 마지막 댓글과 실패한 검사, 충돌을 확인해 원인을 고쳐 push하고 "
        f"baton land를 다시 돌린다."
    )


def land_ticket(
    *,
    gh: GitHubClient,
    git: GitClient,
    hc: HcClient,
    orca: OrcaClient,
    repo_cfg: RepoConfig,
    repo_path: Path,
    repo_slug: str,
    number: int,
    pr_number: int,
    notes_text: str,
    cwd: Path,
    terminal: str,
    issues_root: Path | None = None,
) -> LandResult:
    errors = notes_errors(notes_text)
    issue = gh.get_issue_progress(repo_slug, number)
    owner_stage = next((label for label in (IMPL_LABEL, DIRECT_LABEL) if label in issue.labels), None)
    previous = load_landing(repo_path.name, number, issues_root)
    if owner_stage is None and LAND_LABEL in issue.labels and previous is not None:
        owner_stage = previous.stage
    if owner_stage is None:
        errors.append(f"#{number}은 진행 중인 티켓이 아닙니다({IMPL_LABEL}, {DIRECT_LABEL} 라벨 없음)")
    if HUMAN_LABELS[0] in issue.labels:
        errors.append(f"#{number}은 사람 답을 기다리는 중입니다. 답을 받은 뒤 넘깁니다")
    pr = gh.get_pr(repo_slug, pr_number)
    if pr is None:
        errors.append(f"PR #{pr_number}을 읽지 못했습니다")
    elif pr.state == "CLOSED":
        errors.append(f"PR #{pr_number}이 머지 없이 닫혀 있습니다")
    elif git.head_sha(cwd) != pr.head_oid:
        errors.append(f"이 폴더의 HEAD와 PR #{pr_number}의 커밋이 다릅니다. PR 브랜치의 작업 폴더에서 push한 뒤 돌립니다")
    if errors or pr is None or owner_stage is None:
        return LandResult(errors)

    worktree = git.linked_worktree(cwd)
    session = hc.get(terminal) if terminal else None
    orca_lead = load_sessions(repo_path.name, issues_root).get(number)
    on_orca_lead = orca_lead is not None
    orca_worktree = ""
    if worktree is not None and session is None and not on_orca_lead:
        orca_worktree = _orca_worktree_id(orca, worktree)
    landing = Landing(
        pr=pr.number,
        head=pr.head_oid,
        branch=pr.head_ref,
        notes=notes_text,
        stage=owner_stage,
        worktree=str(worktree) if worktree is not None and not on_orca_lead else "",
        terminal=session.id if session is not None else "",
        program_pid=(session.program_pid or 0) if session is not None else 0,
        orca_worktree=orca_worktree,
        keeps_local_branch=on_orca_lead,
        ejections=previous.ejections if previous is not None and previous.pr == pr.number else 0,
    )
    save_landing(repo_path.name, number, landing, issues_root)
    gh.ensure_label(repo_slug, LAND_LABEL)
    gh.edit_issue_labels(repo_slug, number, add=[LAND_LABEL], remove=[owner_stage] if owner_stage in issue.labels else [])
    if repo_cfg.merge.method == "queue" and pr.state == "OPEN":
        gh.add_pr_label(repo_slug, pr.number, repo_cfg.merge.label)
    shown_in = orca_lead.worktree_id if orca_lead is not None else orca_worktree
    if shown_in:
        with contextlib.suppress(ExternalCommandError):
            orca.show_pr(shown_in, pr.number)
    return LandResult([], landing)


def _orca_worktree_id(orca: OrcaClient, folder: Path) -> str:
    try:
        return orca.worktree_id_at(folder) or ""
    except ExternalCommandError:
        return ""


@dataclass(frozen=True)
class LandingStep:
    action: str
    reason: str


class LandingDesk:
    """Carries tickets whose session has already handed them over: watches the merge, then settles or returns them."""

    def __init__(
        self,
        *,
        gh: GitHubClient,
        git: GitClient,
        hc: HcClient,
        orca: OrcaClient,
        repo_path: Path,
        repo_cfg: RepoConfig,
        repo_slug: str,
        issues_root: Path | None,
        send_to_lead: Callable[[int, str], bool],
        relaunch: Callable[[Issue], str],
        dry_run: bool,
    ) -> None:
        self._gh = gh
        self._git = git
        self._hc = hc
        self._orca = orca
        self._repo_path = repo_path
        self._cfg = repo_cfg
        self._slug = repo_slug
        self._issues_root = issues_root
        self._send_to_lead = send_to_lead
        self._relaunch = relaunch
        self._dry_run = dry_run

    def advance(self, number: int, landing: Landing) -> LandingStep | None:
        pr = self._gh.get_pr(self._slug, landing.pr)
        if landing.state == RETURNED and (pr is None or pr.state != "MERGED"):
            return None
        if pr is None:
            return LandingStep("skip", f"PR #{landing.pr}을 읽지 못함")
        if pr.state == "MERGED":
            return self._settle(number, landing, pr)
        if pr.state == "CLOSED":
            return self._ask_human(number, landing, f"PR #{pr.number}이 머지되지 않고 닫혔습니다. 다시 할지, 그만둘지 정해 주세요.")
        if self._cfg.merge.method == "queue":
            return self._watch_queue(number, landing, pr)
        return self._merge_when_green(number, landing, pr)

    def _save(self, number: int, landing: Landing) -> None:
        save_landing(self._repo_path.name, number, landing, self._issues_root)

    def _watch_queue(self, number: int, landing: Landing, pr: PullRequest) -> LandingStep:
        missing = self._cfg.merge.label not in pr.labels
        if missing and landing.label_missing:
            return self._return(number, landing, "큐에서 빠짐")
        if missing != landing.label_missing and not self._dry_run:
            self._save(number, replace(landing, label_missing=missing))
        return LandingStep("skip", f"PR #{pr.number} 큐 라벨 없음, 다음 tick에 다시 확인" if missing else f"PR #{pr.number} 머지 대기")

    def _merge_when_green(self, number: int, landing: Landing, pr: PullRequest) -> LandingStep:
        if pr.head_oid != landing.head:
            return self._return(number, landing, "넘긴 뒤 커밋이 바뀜")
        if pr.mergeable == "CONFLICTING":
            return self._return(number, landing, "기본 브랜치와 충돌")
        required = self._cfg.checks.required
        if required:
            found = self._gh.get_pr_checks(self._slug, pr.number)
            latest = _latest_checks_by_name(found.checks) if found is not None else {}
            results = [_conclusion(latest.get(name)) for name in required]
            if any(result in FAILED for result in results):
                return self._return(number, landing, "필수 검사 실패")
            if not all(result in PASSED for result in results):
                return LandingStep("skip", f"PR #{pr.number} 필수 검사 대기")
        if self._dry_run:
            return LandingStep("would_merge", f"PR #{pr.number} 머지 예정")
        self._gh.merge_pr(self._slug, pr.number, head=landing.head)
        return LandingStep("merge", f"PR #{pr.number} 머지")

    def _return(self, number: int, landing: Landing, why: str) -> LandingStep:
        ejections = landing.ejections + 1
        if ejections >= MAX_EJECTIONS:
            question = f"PR #{landing.pr}이 {ejections}번째 돌아왔습니다({why}). PR의 마지막 댓글을 보고 어떻게 할지 정해 주세요."
            return self._ask_human(number, landing, question)
        issue = self._gh.get_issue(self._slug, number)
        if issue.state.upper() != "OPEN":
            return LandingStep("skip", f"이슈는 닫혔지만 PR #{landing.pr}이 열려 있음")
        if self._dry_run:
            return LandingStep("would_return", f"{why}, 세션에 돌려줄 예정")

        message = ejected_message(f"{self._slug}#{number}", landing)
        returned = replace(landing, state=RETURNED, label_missing=False, ejections=ejections)
        if self._session_is_running(landing):
            self._give_back(number, landing.stage)
            if not self._hc.try_send(landing.terminal, message):
                return LandingStep("skip", f"{why}, 세션이 메시지를 받지 못해 다음 tick에 다시 보냄")
        elif landing.orca_worktree and (chat := self._orca.chat_in(landing.orca_worktree)):
            self._give_back(number, landing.stage)
            self._orca.send(chat, message)
        else:
            self._give_back(number, IMPL_LABEL)
            if not self._send_to_lead(number, message):
                postponed = self._relaunch(issue)
                if postponed:
                    return LandingStep("skip", f"{why}, {postponed}")
                self._save(number, replace(returned, stage=IMPL_LABEL))
                return LandingStep("relay", f"{why}, 새 세션이 이어받음")
        self._save(number, returned)
        return LandingStep("return", f"{why}, 원래 세션에 돌려줌")

    def _give_back(self, number: int, stage: str) -> None:
        self._gh.edit_issue_labels(self._slug, number, add=[stage], remove=[LAND_LABEL])

    def _session_is_running(self, landing: Landing) -> bool:
        if not landing.terminal or not landing.program_pid:
            return False
        info = self._hc.get(landing.terminal)
        return info is not None and info.is_live and info.program_pid == landing.program_pid

    def _ask_human(self, number: int, landing: Landing, question: str) -> LandingStep:
        if self._dry_run:
            return LandingStep("would_ask", question)
        self._gh.add_comment(self._slug, number, f"{QUESTION_PREFIX} {question}")
        self._gh.edit_issue_labels(self._slug, number, add=[IMPL_LABEL, *HUMAN_LABELS], remove=[LAND_LABEL])
        self._save(number, replace(landing, state=RETURNED, stage=IMPL_LABEL, label_missing=False, ejections=0))
        return LandingStep("ask", question)

    def _settle(self, number: int, landing: Landing, pr: PullRequest) -> LandingStep:
        if self._dry_run:
            return LandingStep("would_settle", f"PR #{pr.number} 머지됨, 마무리 예정")
        verified = pr.head_oid == landing.head
        steps: list[tuple[str, Callable[[], None]]] = [
            ("notes", lambda: self._post_notes(number, landing, pr, verified)),
            ("close", lambda: self._close_issue(number)),
        ]
        if verified:
            steps.append(("folder", lambda: self._release_work(number, landing)))
        for name, step in steps:
            if name in landing.done:
                continue
            step()
            landing = replace(landing, done=(*landing.done, name))
            self._save(number, landing)
        progress = self._gh.get_issue_progress(self._slug, number)
        stages = [label for label in (LAND_LABEL, DIRECT_LABEL, IMPL_LABEL) if label in progress.labels]
        self._gh.edit_issue_labels(self._slug, number, remove=stages)
        forget_landing(self._repo_path.name, number, self._issues_root)
        return LandingStep("settle", f"PR #{pr.number} 머지됨, 마무리함" if verified else f"PR #{pr.number}이 넘긴 것과 다른 커밋으로 머지됨")

    def _post_notes(self, number: int, landing: Landing, pr: PullRequest, verified: bool) -> None:
        if any(landing.notes.strip() in comment.body for comment in self._gh.list_comments(self._slug, number)):
            return
        if verified:
            post_notes(self._gh, self._slug, number, landing.notes)
            return
        self._gh.edit_issue_labels(self._slug, number, add=[NOTES_LABEL])
        warning = (
            f"세션이 확인하고 넘긴 커밋은 {landing.head[:8]}인데 머지된 커밋은 {pr.head_oid[:8]}입니다. "
            "그 사이 바뀐 것을 PR에서 확인해 주세요. 브랜치와 작업 폴더는 지우지 않았습니다."
        )
        post_notes(self._gh, self._slug, number, f"{landing.notes.strip()}\n\n{warning}")

    def _close_issue(self, number: int) -> None:
        if self._gh.get_issue_progress(self._slug, number).state.upper() == "OPEN":
            self._gh.close_issue(self._slug, number)

    def _release_work(self, number: int, landing: Landing) -> None:
        kept = self._release_folder(landing)
        if not kept and not landing.keeps_local_branch and not landing.orca_worktree:
            self._git.delete_branch_at(self._repo_path, landing.branch, landing.head)
        self._git.delete_remote_branch_at(self._repo_path, landing.branch, landing.head)
        if kept:
            self._gh.add_comment(self._slug, number, f"작업 폴더 {landing.worktree}를 지우지 않았습니다: {kept}")

    def _release_folder(self, landing: Landing) -> str:
        if landing.orca_worktree:
            return self._orca.release(landing.orca_worktree)
        folder = Path(landing.worktree)
        if not landing.worktree or not folder.exists():
            return ""
        owner = self._hc.get(landing.terminal) if landing.terminal else None
        occupant = next((t for t in [*self._hc.ls(), *([owner] if owner else [])] if _is_inside(t, folder)), None)
        if occupant is not None:
            return f"터미널 {occupant.id}이 쓰고 있습니다"
        try:
            if self._git.head_sha(folder) != landing.head:
                return "머지된 커밋에 없는 커밋이 있습니다"
        except ExternalCommandError as exc:
            return f"git으로 읽지 못했습니다: {exc.stderr.strip()}"
        return self._git.remove_clean_worktree(self._repo_path, folder)


def _conclusion(check: CheckRunInfo | None) -> str:
    return check.conclusion.upper() if check is not None else ""


def _is_inside(terminal: TerminalInfo, folder: Path) -> bool:
    folders = [Path(cwd) for cwd in (terminal.cwd, terminal.program_cwd) if cwd]
    return terminal.is_live and any(cwd.is_relative_to(folder) for cwd in folders)

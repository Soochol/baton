from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from baton.config import load_effective_repo_config
from baton.github import ExternalCommandError, GitClient, GitHubClient, IssueRef
from baton.issue import LintResult, create_issue_from_file, resolve_repo_target
from baton.landing import DIRECT_LABEL
from baton.notes import has_notes, notes_errors, post_notes
from baton.orca import OrcaClient
from baton.rules import place_rule, work_rules

BRANCH_COMMENT_PREFIX = "브랜치:"

MoveToTicketSpace = Callable[[Path, int, str], str]


@dataclass(frozen=True)
class Place:
    rule: str
    branch: str = ""


@dataclass(frozen=True)
class Reuse:
    folder: Path
    branch: str
    needs_new_branch: bool


OpenFolder = Callable[[int, str, str], Place]


@dataclass(frozen=True)
class DirectFinish:
    errors: list[str]
    done: list[str]


@dataclass(frozen=True)
class DirectStart:
    ref: IssueRef
    lint: LintResult
    moved: str = ""
    rules: str = ""


def start_direct(
    gh: GitHubClient,
    repo_path: Path,
    file_path: Path,
    *,
    branch: str | None,
    move: MoveToTicketSpace,
    open_folder: OpenFolder,
) -> DirectStart:
    repo_slug, _ = resolve_repo_target(gh, str(repo_path))
    gh.ensure_label(repo_slug, DIRECT_LABEL)
    ref, lint = create_issue_from_file(gh, str(repo_path), file_path, direct=True)
    if not lint.ok or lint.issue is None:
        return DirectStart(ref, lint)
    gh.assign_issue(repo_slug, ref.number, "@me")
    title = lint.issue.title or ""
    place = open_folder(ref.number, title, branch or f"ticket/{ref.number}")
    if place.branch:
        gh.add_comment(repo_slug, ref.number, f"{BRANCH_COMMENT_PREFIX} `{place.branch}`")
    return DirectStart(ref, lint, move(repo_path, ref.number, title), work_rules(repo_slug, ref.number, place.rule))


def worktrees_dir(repo_path: Path) -> Path:
    if (repo_path / "baton.toml").exists():
        return load_effective_repo_config(repo_path).worktrees
    return repo_path.parent / f"{repo_path.name}-wt"


def new_worktree(git: GitClient, worktrees: Path, repo_path: Path, number: int, branch: str) -> Place:
    folder = worktrees / f"ticket-{number}"
    try:
        git.ensure_worktree(repo_path, folder, branch)
    except ExternalCommandError as exc:
        return Place(f"{place_rule('herdr')} (baton이 만들지 못했다: {exc.stderr.strip()})")
    return Place(place_rule("ready", folder=str(folder), branch=branch), branch)


def new_workspace(orca: OrcaClient, git: GitClient, repo_path: Path, number: int, title: str, branch: str) -> Place:
    try:
        git.fetch(repo_path, "origin")
        folder = orca.create_workspace(repo_path, number, title, branch)
    except ExternalCommandError as exc:
        return Place(f"{place_rule('herdr')} (Orca 워크스페이스를 만들지 못했다: {exc.stderr.strip()})")
    return Place(place_rule("ready", folder=folder, branch=branch), branch)


def reusable_workspace(orca: OrcaClient, git: GitClient, gh: GitHubClient, repo_slug: str, repo_path: Path) -> Reuse | None:
    """Decide whether this Orca workspace can take a new ticket without touching anyone's unfinished work."""
    try:
        current = orca.current_workspace()
        folder = Path(str(current.get("path") or ""))
        if current.get("isMainWorktree") is not False or git.main_checkout(folder) != repo_path or git.is_dirty(folder):
            return None
        linked = current.get("linkedIssue")
        if linked and gh.get_issue_progress(repo_slug, int(linked)).state.upper() != "CLOSED":
            return None
        git.fetch(folder, "origin")
        branch = git.current_branch(folder)
        if git.is_ancestor(folder, "HEAD", "origin/main"):
            return Reuse(folder, branch, needs_new_branch=bool(linked) or not branch)
        pr = gh.find_pr_for_branch(repo_slug, branch) if linked and branch else None
        if pr is not None and pr.state == "MERGED" and pr.head_oid == git.head_sha(folder):
            return Reuse(folder, branch, needs_new_branch=True)
    except ExternalCommandError:
        return None
    return None


def reuse_workspace(git: GitClient, reuse: Reuse, branch: str) -> Place:
    if not reuse.needs_new_branch:
        return Place(place_rule("orca"), reuse.branch)
    try:
        git.start_branch(reuse.folder, branch)
    except ExternalCommandError as exc:
        return Place(f"{place_rule('orca')} (새 브랜치 {branch}를 만들지 못했다: {exc.stderr.strip()})")
    return Place(place_rule("orca"), branch)


def finish_direct(gh: GitHubClient, repo_slug: str, number: int, *, pr: int, notes_text: str) -> DirectFinish:
    errors = notes_errors(notes_text)
    merged = gh.get_pr(repo_slug, pr)
    if merged is None:
        errors.append(f"PR #{pr}을 읽지 못했습니다")
    elif merged.state != "MERGED":
        errors.append(f"PR #{pr}이 아직 머지되지 않았습니다 (상태: {merged.state}). 머지된 뒤에 마무리합니다")
    if errors:
        return DirectFinish(errors=errors, done=[])

    done: list[str] = []
    if has_notes(gh, repo_slug, number):
        done.append("'사람이 알 것' 댓글이 이미 있어 다시 남기지 않음")
    else:
        labeled = post_notes(gh, repo_slug, number, notes_text)
        done.append("'사람이 알 것' 댓글 남김" + (", baton:notes 붙임" if labeled else ""))
    progress = gh.get_issue_progress(repo_slug, number)
    if progress.state.upper() == "OPEN":
        gh.close_issue(repo_slug, number)
        done.append("이슈 닫음")
    if DIRECT_LABEL in progress.labels:
        gh.edit_issue_labels(repo_slug, number, remove=[DIRECT_LABEL])
        done.append(f"{DIRECT_LABEL} 뗌")
    return DirectFinish(errors=[], done=done)

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from baton.github import BATON_LABELS, GitHubClient, IssueRef
from baton.issue import LintResult, create_issue_from_file, resolve_repo_target
from baton.notes import has_notes, notes_errors, post_notes

DIRECT_LABEL = "baton:direct"
BRANCH_COMMENT_PREFIX = "브랜치:"

MoveToTicketSpace = Callable[[Path, int, str], str]


@dataclass(frozen=True)
class DirectFinish:
    errors: list[str]
    done: list[str]


def _ensure_direct_label(gh: GitHubClient, repo_slug: str) -> None:
    if DIRECT_LABEL in gh.list_labels(repo_slug):
        return
    name, color, description = next(label for label in BATON_LABELS if label[0] == DIRECT_LABEL)
    gh.create_label(repo_slug, name, color, description)


def start_direct(
    gh: GitHubClient,
    repo_path: Path,
    file_path: Path,
    *,
    branch: str | None,
    move: MoveToTicketSpace,
) -> tuple[IssueRef, LintResult, str]:
    repo_slug, _ = resolve_repo_target(gh, str(repo_path))
    _ensure_direct_label(gh, repo_slug)
    ref, result = create_issue_from_file(gh, str(repo_path), file_path, direct=True)
    if not result.ok or result.issue is None:
        return ref, result, ""
    gh.assign_issue(repo_slug, ref.number, "@me")
    if branch:
        gh.add_comment(repo_slug, ref.number, f"{BRANCH_COMMENT_PREFIX} `{branch}`")
    return ref, result, move(repo_path, ref.number, result.issue.title or "")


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

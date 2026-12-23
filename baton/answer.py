from __future__ import annotations

from baton.github import GitHubClient

HUMAN_LABEL = "baton:human"


def answer_ticket(gh: GitHubClient, repo_slug: str, number: int, text: str) -> str:
    if not text.strip():
        return "답이 비어 있습니다"
    progress = gh.get_issue_progress(repo_slug, number)
    if progress.state.upper() != "OPEN":
        return f"{repo_slug}#{number}은 닫힌 이슈입니다"
    if HUMAN_LABEL not in progress.labels:
        return f"{repo_slug}#{number}은 사람 답을 기다리고 있지 않습니다({HUMAN_LABEL} 없음)"
    gh.add_comment(repo_slug, number, text.strip())
    gh.edit_issue_labels(repo_slug, number, remove=[HUMAN_LABEL])
    return ""

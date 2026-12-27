from __future__ import annotations

from baton.alert import QUESTION_PREFIX, RECOMMEND_PREFIX, read_question
from baton.github import GitHubClient
from baton.landing import DIRECT_LABEL, HUMAN_LABELS, IMPL_LABEL

HUMAN_LABEL = HUMAN_LABELS[0]


def ask_human(gh: GitHubClient, repo_slug: str, number: int, question: str) -> str:
    if not question.strip():
        return "질문이 비어 있습니다"
    asked = read_question(question)
    if asked is None or not asked.recommend:
        return f"파일 첫 줄은 '{QUESTION_PREFIX} 한 문장', 다음 줄은 '{RECOMMEND_PREFIX} 한 문장'이어야 합니다. 알림에 이 두 줄이 나갑니다"
    progress = gh.get_issue_progress(repo_slug, number)
    if DIRECT_LABEL in progress.labels:
        return "direct 티켓입니다. 이 대화에서 사용자에게 바로 묻습니다"
    if IMPL_LABEL not in progress.labels:
        return f"{repo_slug}#{number}은 진행 중인 티켓이 아닙니다({IMPL_LABEL} 없음)"
    gh.add_comment(repo_slug, number, question.strip())
    gh.edit_issue_labels(repo_slug, number, add=HUMAN_LABELS)
    return ""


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

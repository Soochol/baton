from __future__ import annotations

import re
from typing import Any, Sequence

from baton.github import GitHubClient

STATUSBOARD_MARKER = "<!-- baton:status -->"
READY_COMMENT_MARKER = "<!-- baton:ready -->"
MERGED_COMMENT_MARKER = "<!-- baton:merged -->"
HUMAN_COMMENT_MARKER = "<!-- baton:human -->"
CONFLICT_COMMENT_MARKER = "<!-- baton:conflict -->"

_NEXT_STAGE: dict[str, str] = {
    "baton:ready": "`baton:impl`",
    "baton:impl": "`baton:verify`",
    "baton:verify": "`baton:review`",
    "baton:review": "`baton:ship-wait`",
    "baton:ship-wait": "사람 머지 대기",
    "baton:merged": "완료",
    "baton:human": "사람 확인 대기",
}

_SECRET_PATTERNS = (
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]{12,})\b"),
    re.compile(r"\b(github_pat_[A-Za-z0-9_]{12,})\b"),
    re.compile(r"\b(sk-[A-Za-z0-9_-]{16,})\b"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{12,}"),
    re.compile(r"([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY)\s*[=:]\s*)([^\s\"']+)"),
)


def redact_secrets(text: str) -> str:
    redacted = text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            redacted = pattern.sub(r"\1[REDACTED]", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def _sanitize_table_cell(value: Any) -> str:
    text = redact_secrets(str(value))
    return text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", "/")


def has_comment_marker(comments: Sequence[Any], marker: str) -> bool:
    for comment in comments:
        body = getattr(comment, "body", "") or ""
        first_line = body.splitlines()[0].strip() if body else ""
        if first_line == marker:
            return True
    return False


def render_statusboard(
    stage: str,
    *,
    pr_url: str | None = None,
    status_note: str = "",
    reviews: Sequence[dict[str, Any]] = (),
    followup_issue: str | None = None,
    history: Sequence[dict[str, str]] = (),
) -> str:
    next_stage = _NEXT_STAGE.get(stage, "-")
    pr_line = pr_url if pr_url else "없음"
    lines = [
        STATUSBOARD_MARKER,
        "### Baton 상태판",
        "",
        f"- **지금 단계**: `{stage}`",
        f"- **다음 단계**: {next_stage}",
        f"- **PR**: {pr_line}",
    ]
    if status_note:
        lines.append(f"- **상태**: {redact_secrets(status_note)}")

    lines.extend(["", "#### 리뷰"])
    if not reviews:
        lines.append("없음")
    else:
        for rev in reviews:
            round_num = rev.get("round", "?")
            findings = rev.get("findings", [])
            counts = {"high": 0, "medium": 0, "low": 0}
            for f in findings:
                sev = str(f.get("severity", "")).lower()
                if sev in counts:
                    counts[sev] += 1
            lines.append(
                f"- **{round_num}차 리뷰**: high {counts['high']}건, medium {counts['medium']}건, low {counts['low']}건"
            )
            for f in findings:
                sev = str(f.get("severity", "")).lower()
                fpath = redact_secrets(str(f.get("file", "")))
                summary = redact_secrets(str(f.get("summary", ""))).replace("\n", " ")
                lines.append(f"  - [{sev}] `{fpath}`: {summary}")

    lines.extend(["", "#### 후속 이슈", followup_issue if followup_issue else "없음"])

    lines.extend(
        [
            "",
            "#### 이력",
            "| 시각 | 단계 | 결과 | 비고 |",
            "|---|---|---|---|",
        ]
    )
    for row in history:
        at = _sanitize_table_cell(row.get("at", "-"))
        row_stage = _sanitize_table_cell(row.get("stage", "-"))
        result = _sanitize_table_cell(row.get("result", "-"))
        note = _sanitize_table_cell(row.get("note", ""))
        lines.append(f"| {at} | `{row_stage}` | {result} | {note} |")

    return "\n".join(lines) + "\n"


def upsert_statusboard(gh: GitHubClient, repo: str, issue_number: int, body: str) -> None:
    safe_body = redact_secrets(body)
    comments = gh.list_comments(repo, issue_number)
    for comment in comments:
        first_line = comment.body.splitlines()[0].strip() if comment.body else ""
        if first_line == STATUSBOARD_MARKER:
            gh.update_comment(repo, comment.id, safe_body)
            return
    gh.add_comment(repo, issue_number, safe_body)

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from baton.config import default_issues_root

STAGE_LABELS = ("baton:ready", "baton:impl")


def current_stage(labels: Sequence[str]) -> str | None:
    return next((stage for stage in STAGE_LABELS if stage in labels), None)


def parse_ticket_ref(ticket_ref: str) -> tuple[str, int]:
    if "#" not in ticket_ref:
        raise ValueError(f"티켓 형식이 '<owner/name>#<번호>'가 아닙니다: {ticket_ref!r}")
    repo_slug, num_str = ticket_ref.rsplit("#", 1)
    if "/" not in repo_slug or not num_str.isdigit():
        raise ValueError(f"티켓 형식이 '<owner/name>#<번호>'가 아닙니다: {ticket_ref!r}")
    return repo_slug.strip(), int(num_str)


def issue_dir_path(project_name: str, issue_number: int, *, issues_root: Path | None = None) -> Path:
    return (issues_root or default_issues_root()) / project_name / str(issue_number)


def ensure_issue_dir(project_name: str, issue_number: int, *, issues_root: Path | None = None) -> Path:
    target = issue_dir_path(project_name, issue_number, issues_root=issues_root)
    target.mkdir(parents=True, exist_ok=True)
    return target


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None

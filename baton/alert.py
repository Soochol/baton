from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Sequence

from baton.github import Comment, ExternalCommandError, GitHubClient, Issue, parse_iso_utc
from baton.ticket_state import ensure_issue_dir, issue_dir_path, load_json

ALERT_FILE = "human-alert.json"
REMIND_EVERY = timedelta(minutes=30)
POPUP_TIMEOUT_SECONDS = 10
QUESTION_PREFIX = "질문:"
RECOMMEND_PREFIX = "추천:"


@dataclass(frozen=True)
class Question:
    ask: str
    recommend: str = ""


def read_question(text: str) -> Question | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith(QUESTION_PREFIX):
        return None
    ask = lines[0].removeprefix(QUESTION_PREFIX).strip()
    second = lines[1] if len(lines) > 1 else ""
    recommend = second.removeprefix(RECOMMEND_PREFIX).strip() if second.startswith(RECOMMEND_PREFIX) else ""
    return Question(ask, recommend) if ask else None


def latest_question(comments: Sequence[Comment]) -> Question | None:
    return next((found for comment in reversed(comments) if (found := read_question(comment.body))), None)


def show_popup(title: str, body: str, replaces: int | None) -> int | None:
    command = ["notify-send", "--app-name=baton", "--urgency=critical", "--print-id"]
    if replaces is not None:
        command.append(f"--replace-id={replaces}")
    session_bus = f"unix:path=/run/user/{os.getuid()}/bus"
    env = {"DBUS_SESSION_BUS_ADDRESS": session_bus, **os.environ}
    command += ["--", title, escape(body, quote=False)]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=POPUP_TIMEOUT_SECONDS, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExternalCommandError(command[:1], 1, str(exc)) from exc
    if done.returncode != 0:
        raise ExternalCommandError(command[:1], done.returncode, done.stderr)
    shown = done.stdout.strip()
    return int(shown) if shown.isdecimal() else None


def alert_waiting_question(
    gh: GitHubClient,
    repo_slug: str,
    issue: Issue,
    project_name: str,
    *,
    issues_root: Path | None = None,
    now: datetime | None = None,
    first_wait: timedelta = timedelta(0),
) -> bool:
    now = now or datetime.now(timezone.utc)
    path = ensure_issue_dir(project_name, issue.number, issues_root=issues_root) / ALERT_FILE
    state = load_json(path) or {}
    alerted_at = parse_iso_utc(str(state.get("alerted_at", "")))
    if alerted_at is not None and now - alerted_at < REMIND_EVERY:
        return False
    if alerted_at is None and first_wait:
        waiting_since = parse_iso_utc(str(state.get("waiting_since", "")))
        if waiting_since is None:
            path.write_text(json.dumps({"waiting_since": now.isoformat()}) + "\n", encoding="utf-8")
            return False
        if now - waiting_since < first_wait:
            return False
    question = latest_question(gh.list_comments(repo_slug, issue.number)) or Question(issue.title)
    body = f"{question.ask}\n추천: {question.recommend}" if question.recommend else question.ask
    popup = state.get("popup")
    shown = show_popup(f"답을 기다립니다 · #{issue.number}", body, popup if isinstance(popup, int) else None)
    path.write_text(json.dumps({"alerted_at": now.isoformat(), "popup": shown}) + "\n", encoding="utf-8")
    return True


def forget_alert(project_name: str, number: int, issues_root: Path | None = None) -> None:
    (issue_dir_path(project_name, number, issues_root=issues_root) / ALERT_FILE).unlink(missing_ok=True)

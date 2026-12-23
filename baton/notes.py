from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence, TextIO

from baton.github import GitHubClient

HUMAN_NOTES_MARKER = "<!-- baton:human-notes -->"
NOTES_MISSING_MARKER = "<!-- baton:human-notes-missing -->"
NOTES_LABEL = "baton:notes"
DEPLOY_FIELD = "배포 때 할 일"
DECIDED_FIELD = "에이전트가 대신 정한 것"
NOTE_FIELDS = (DEPLOY_FIELD, "바뀐 동작", "확인하지 못한 것", DECIDED_FIELD, "후속 이슈")
LABEL_FIELDS = (DEPLOY_FIELD, DECIDED_FIELD)
NONE_VALUE = "없음"

_FIELD_RE = re.compile(r"^\s*[-*]\s+(?:\*\*)?(" + "|".join(re.escape(name) for name in NOTE_FIELDS) + r")(?:\*\*)?\s*:\s*(.*)$")


@dataclass(frozen=True)
class NotesEntry:
    repo_slug: str
    number: int
    title: str
    fields: dict[str, str] | None

    @property
    def ticket(self) -> str:
        return f"{self.repo_slug}#{self.number}"


def parse_notes(text: str) -> dict[str, str]:
    body = text.rsplit(HUMAN_NOTES_MARKER, 1)[-1]
    collected: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        match = _FIELD_RE.match(line)
        if match:
            current = match.group(1)
            collected[current] = [match.group(2).strip()]
        elif current is not None and line.strip():
            collected[current].append(line.strip())
    return {name: "\n".join(part for part in parts if part) for name, parts in collected.items()}


def is_none(value: str) -> bool:
    return not value.strip() or value.strip().startswith(NONE_VALUE)


def needs_human(fields: dict[str, str]) -> bool:
    return any(not is_none(fields.get(name, "")) for name in LABEL_FIELDS)


def notes_errors(text: str) -> list[str]:
    fields = parse_notes(text)
    errors = [f"'- {name}: ...' 줄이 없습니다. 해당이 없으면 '{NONE_VALUE}'으로 적습니다" for name in NOTE_FIELDS if name not in fields]
    errors.extend(f"'{name}' 칸이 비어 있습니다. 해당이 없으면 '{NONE_VALUE}'으로 적습니다" for name, value in fields.items() if not value.strip())
    return errors


def has_notes(gh: GitHubClient, repo_slug: str, number: int) -> bool:
    return any(HUMAN_NOTES_MARKER in comment.body for comment in gh.list_comments(repo_slug, number))


def post_notes(gh: GitHubClient, repo_slug: str, number: int, text: str) -> bool:
    labeled = needs_human(parse_notes(text))
    if labeled:
        gh.edit_issue_labels(repo_slug, number, add=[NOTES_LABEL])
    body = text.strip() if HUMAN_NOTES_MARKER in text else f"{HUMAN_NOTES_MARKER}\n{text.strip()}"
    gh.add_comment(repo_slug, number, body)
    return labeled


def collect_notes(gh: GitHubClient, repo_slug: str) -> list[NotesEntry]:
    entries: list[NotesEntry] = []
    for number, title, comments in gh.list_issue_threads(repo_slug, label=NOTES_LABEL):
        noted = [body for body in comments if HUMAN_NOTES_MARKER in body]
        entries.append(NotesEntry(repo_slug, number, title, (parse_notes(noted[-1]) or None) if noted else None))
    return entries


def has_deploy_work(entry: NotesEntry) -> bool:
    return entry.fields is not None and not is_none(entry.fields.get(DEPLOY_FIELD, ""))


def _write_field(out: TextIO, heading: str, entries: Sequence[NotesEntry], field: str) -> None:
    chosen = [entry for entry in entries if entry.fields is not None and not is_none(entry.fields.get(field, ""))]
    if not chosen:
        return
    out.write(f"\n{heading} ({len(chosen)}건)\n")
    for entry in chosen:
        assert entry.fields is not None
        out.write(f"{entry.ticket} {entry.title}\n")
        for line in entry.fields[field].splitlines():
            out.write(f"    {line}\n")


def write_notes(entries: Sequence[NotesEntry], out: TextIO) -> None:
    if not entries:
        out.write("사람이 알 것이 없습니다.\n")
        return
    out.write(f"사람이 알 것: {len(entries)}건\n")
    _write_field(out, DEPLOY_FIELD, entries, DEPLOY_FIELD)
    _write_field(out, DECIDED_FIELD, entries, DECIDED_FIELD)
    unread = [entry for entry in entries if entry.fields is None]
    if unread:
        out.write(f"\n양식에 맞는 댓글이 없음 ({len(unread)}건, 이슈의 마지막 댓글과 PR을 직접 확인)\n")
        for entry in unread:
            out.write(f"{entry.ticket} {entry.title}\n")
    quiet = [entry for entry in entries if entry.fields is not None and not needs_human(entry.fields)]
    if quiet:
        out.write(f"\n두 칸 모두 {NONE_VALUE} ({len(quiet)}건)\n")
        for entry in quiet:
            out.write(f"{entry.ticket} {entry.title}\n")


def write_deploy_notes(entries: Sequence[NotesEntry], out: TextIO) -> None:
    unread = sum(entry.fields is None for entry in entries)
    if any(has_deploy_work(entry) for entry in entries):
        _write_field(out, DEPLOY_FIELD, entries, DEPLOY_FIELD)
    else:
        out.write(f"{DEPLOY_FIELD}이 없습니다.\n")
    if unread:
        out.write(f"\n양식에 맞는 댓글이 없어 확인하지 못한 이슈 {unread}건은 --deploy 없이 봅니다.\n")


def clear_notes(gh: GitHubClient, entries: Sequence[NotesEntry]) -> None:
    for entry in entries:
        gh.edit_issue_labels(entry.repo_slug, entry.number, remove=[NOTES_LABEL])

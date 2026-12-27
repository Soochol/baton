"""이 PC에서 도는 Claude 세션마다 만든 PR을 만든 순서로 뽑는다: {터미널 주소: [{"slug", "number"}]}.

Claude Code는 세션이 만든 PR을 기록(jsonl)에 pr-link 줄로 남긴다. 세션과 Herdr 터미널은 프로세스 환경의 HC_TERMINAL_ID로 잇는다.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

SESSION_ID = re.compile(r"[0-9a-f-]{36}")


def terminal_of(proc: Path, pid: int) -> str | None:
    try:
        environ = (proc / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    for entry in environ.split(b"\0"):
        if entry.startswith(b"HC_TERMINAL_ID="):
            return entry.split(b"=", 1)[1].decode(errors="replace") or None
    return None


def created_prs(transcript: Path) -> list[dict[str, object]]:
    found: dict[tuple[str, int], None] = {}
    with transcript.open("rb") as lines:
        for line in lines:
            if b'"type":"pr-link"' not in line[:400]:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            slug, number = entry.get("prRepository"), entry.get("prNumber")
            if entry.get("type") == "pr-link" and isinstance(slug, str) and isinstance(number, int):
                found.setdefault((slug, number))
    return [{"slug": slug, "number": number} for slug, number in found]


def collect(claude: Path, proc: Path) -> dict[str, list[dict[str, object]]]:
    # 한 터미널에서 Claude가 또 다른 Claude를 띄우면 먼저 시작한 쪽이 화면의 세션이다.
    sessions: dict[str, tuple[int, str]] = {}
    for path in (claude / "sessions").glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pid, session, started = int(data["pid"]), str(data["sessionId"]), int(data.get("startedAt") or 0)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        address = terminal_of(proc, pid)
        if address and SESSION_ID.fullmatch(session) and (address not in sessions or started < sessions[address][0]):
            sessions[address] = (started, session)
    result = {}
    for address, (_, session) in sessions.items():
        transcript = next((claude / "projects").glob(f"*/{session}.jsonl"), None)
        try:
            result[address] = created_prs(transcript) if transcript else []
        except OSError:
            result[address] = []
    return result


if __name__ == "__main__":
    json.dump(collect(Path.home() / ".claude", Path("/proc")), sys.stdout)

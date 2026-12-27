from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

from baton.config import apply_project_overrides, find_project_entry, load_repo_config
from baton.github import Issue, default_runner
from baton.hc import HcClient, format_lead_tab_name
from baton.tick import _resolve_lead_space, ticket_tab_name


def _run(cmd: list[str]) -> bool:
    return default_runner(cmd, None).returncode == 0


def _wait_until(check, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.3)
    return False


def _placement(hc: HcClient, terminal: str) -> tuple[str, str, bool] | None:
    _, spaces, _ = hc.list_herdr_spaces()
    for space in spaces:
        for tab in space["tabs"]:
            if any(isinstance(t, dict) and t.get("terminal") == terminal for t in tab.get("terminals", [])):
                return str(space["id"]), str(tab["id"]), _is_shown(str(space["id"]), bool(tab.get("active")))
    return None


def _is_shown(space_id: str, tab_active: bool) -> bool:
    if not tab_active:
        return False
    res = default_runner(["herdr-app", "ls"], None)
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return False
    return any(s.get("id") == space_id and s.get("active") for s in data.get("spaces", []))


def _label_space(terminal: str, space_id: str) -> bool:
    return _run(["hc", "label", terminal, f"herdr.space={space_id}", "herdr.tab="])


def _move(repo: Path, number: int, title: str) -> str:
    terminal = os.environ.get("HC_TERMINAL_ID", "")
    hc = HcClient()
    here = _placement(hc, terminal) if terminal else None
    if here is None:
        return "Herdr 창에 보이는 터미널이 아니라 티켓 space로 옮기지 않았습니다."

    # 대화 중인 세션은 티켓 space로만 옮긴다. 공용 space(herdr_space)로는 옮기지 않는다.
    cfg = replace(apply_project_overrides(load_repo_config(repo), find_project_entry(repo)), herdr_space=None)
    issue = Issue(number=number, title=title, body="", author="", labels=[], state="open", url="")
    space = _resolve_lead_space(hc, cfg, repo, issue, None, sys.stderr)
    if space is None:
        hc.rename_herdr_tab(here[1], format_lead_tab_name(number, title))
        return "티켓 space를 쓰지 않아 탭 이름만 바꿨습니다."

    if here[0] != space.id:
        if not _run(["herdr-app", "do", "terminal.park", "--terminal", terminal]):
            return "터미널을 떼지 못해 티켓 space로 옮기지 않았습니다."
        _wait_until(lambda: _placement(hc, terminal) is None)
        _label_space(terminal, space.id)
        if not _wait_until(lambda: (_placement(hc, terminal) or ("",))[0] == space.id):
            _label_space(terminal, here[0])
            if space.placeholder_tab:
                hc.close_herdr_tab(space.placeholder_tab)
            return "티켓 space로 옮기지 못해 원래 space로 되돌렸습니다."

    renamed = hc.rename_terminal_tab(terminal, ticket_tab_name(title), space_id=space.id)
    if space.placeholder_tab:
        hc.close_herdr_tab(space.placeholder_tab)
    if here[2]:
        _run(["herdr-app", "do", "agent.focus", "--terminal", terminal])
    return "이 세션을 티켓 space로 옮겼습니다." if renamed else "티켓 space로 옮겼지만 탭 이름은 바꾸지 못했습니다."


def move_to_ticket_space(repo: Path, number: int, title: str) -> str:
    try:
        return _move(repo.resolve(), number, title)
    except Exception as exc:
        return f"티켓 space로 옮기지 못했습니다: {exc}"

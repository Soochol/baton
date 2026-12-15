#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from baton.config import apply_project_overrides, find_project_entry, load_repo_config  # noqa: E402
from baton.github import Issue, default_runner  # noqa: E402
from baton.hc import HcClient, format_lead_tab_name  # noqa: E402
from baton.tick import _resolve_lead_space, ticket_tab_name  # noqa: E402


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


def main() -> int:
    parser = argparse.ArgumentParser(description="이 세션의 터미널을 티켓 space로 옮기고 탭 이름을 바꾼다")
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--number", type=int, required=True)
    parser.add_argument("--title", required=True)
    args = parser.parse_args()

    terminal = os.environ.get("HC_TERMINAL_ID", "")
    hc = HcClient()
    here = _placement(hc, terminal) if terminal else None
    if here is None:
        print("Herdr 창에 보이는 터미널이 아니라 건너뜁니다.")
        return 0

    repo = args.repo.resolve()
    cfg = apply_project_overrides(load_repo_config(repo), find_project_entry(repo))
    issue = Issue(number=args.number, title=args.title, body="", author="", labels=[], state="open", url="")
    space = _resolve_lead_space(hc, cfg, repo, issue, None, sys.stderr)
    if space is None:
        hc.rename_herdr_tab(here[1], format_lead_tab_name(args.number, args.title))
        print("티켓 space를 쓰지 않아 탭 이름만 바꿨습니다.")
        return 0

    if here[0] != space.id:
        if not _run(["herdr-app", "do", "terminal.park", "--terminal", terminal]):
            print("터미널을 떼지 못해 옮기지 않았습니다.", file=sys.stderr)
            return 1
        _wait_until(lambda: _placement(hc, terminal) is None)
        _label_space(terminal, space.id)
        if not _wait_until(lambda: (_placement(hc, terminal) or ("",))[0] == space.id):
            _label_space(terminal, here[0])
            if space.placeholder_tab:
                hc.close_herdr_tab(space.placeholder_tab)
            print("티켓 space로 옮기지 못해 원래 space로 되돌렸습니다.", file=sys.stderr)
            return 1

    renamed = hc.rename_terminal_tab(terminal, ticket_tab_name(args.title), space_id=space.id)
    if space.placeholder_tab:
        hc.close_herdr_tab(space.placeholder_tab)
    if here[2]:
        _run(["herdr-app", "do", "agent.focus", "--terminal", terminal])
    print("티켓 space로 옮겼습니다." if renamed else "옮겼지만 탭 이름은 바꾸지 못했습니다.")
    return 0 if renamed else 1


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from baton.github import ExternalCommandError, Runner, default_runner

OSC_7501_STATES = ("working", "blocked", "done", "error", "idle")
_INVALID_NAME_CHARS_RE = re.compile(r"[^a-z0-9_-]+")


def format_osc7501(state: str) -> str:
    if state not in OSC_7501_STATES:
        raise ValueError(f"유효하지 않은 OSC 7501 상태: {state!r}")
    return f"\x1b]7501;state={state}:app=baton\x1b\\"


def report_status(
    state: str,
    *,
    tty_path: str = "/dev/tty",
    writer: Callable[[str], None] | None = None,
) -> bool:
    seq = format_osc7501(state)
    if writer is not None:
        writer(seq)
        return True
    try:
        with open(tty_path, "w", encoding="utf-8") as fh:
            fh.write(seq)
            fh.flush()
        return True
    except OSError:
        return False


def sanitize_terminal_name(base: str, suffix: str = "") -> str:
    clean_suffix = _INVALID_NAME_CHARS_RE.sub("-", suffix.lower())
    clean_base = _INVALID_NAME_CHARS_RE.sub("-", base.lower()).strip("-") or "baton"
    if len(clean_suffix) >= 32:
        return clean_suffix[:32]
    max_base = 32 - len(clean_suffix)
    truncated_base = clean_base[:max_base].rstrip("-") or clean_base[:max_base]
    name = f"{truncated_base}{clean_suffix}"
    return name[:32] or "baton"


def self_terminal_id() -> str | None:
    val = os.environ.get("HC_TERMINAL_ID", "").strip()
    return val or None


def format_lead_tab_name(issue_number: int, title: str) -> str:
    clean_title = " ".join(title.split())
    if len(clean_title) > 24:
        clean_title = clean_title[:24] + "…"
    return f"#{issue_number} {clean_title}".strip()


@dataclass(frozen=True)
class TerminalPlace:
    tab_id: str
    pane_id: str | None


@dataclass(frozen=True)
class SpaceCreation:
    ok: bool
    id: str | None = None
    first_tab: str | None = None
    error: str = ""


@dataclass(frozen=True)
class TerminalInfo:
    id: str
    name: str
    state: str
    status: str | None = None
    turn: int | None = None
    labels: dict[str, str] = field(default_factory=dict)
    exit_code: int | None = None
    cwd: str | None = None

    @property
    def is_live(self) -> bool:
        return self.state == "live"


def _parse_labels(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    if isinstance(raw, list):
        out: dict[str, str] = {}
        for item in raw:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                out[k] = v
        return out
    return {}


def _parse_status(raw_status: Any) -> str | None:
    if isinstance(raw_status, dict):
        state = raw_status.get("state")
        return str(state) if state is not None else None
    if isinstance(raw_status, str):
        return raw_status or None
    return None


def _parse_terminal(raw: dict[str, Any]) -> TerminalInfo:
    exit_code = raw.get("exit_code")
    if exit_code is None and isinstance(raw.get("exit"), dict):
        exit_code = raw["exit"].get("code")
    raw_turn = raw.get("turn")
    turn = int(raw_turn) if isinstance(raw_turn, (int, float)) and not isinstance(raw_turn, bool) else None
    return TerminalInfo(
        id=str(raw.get("id") or raw.get("address") or ""),
        name=str(raw.get("name") or ""),
        state=str(raw.get("state") or ""),
        status=_parse_status(raw.get("status")),
        turn=turn,
        labels=_parse_labels(raw.get("labels")),
        exit_code=int(exit_code) if exit_code is not None else None,
        cwd=str(raw["cwd"]) if raw.get("cwd") is not None else None,
    )


class HcClient:
    def __init__(self, runner: Runner = default_runner) -> None:
        self._runner = runner

    def _run(self, args: list[str], cwd: Path | None = None) -> str:
        cmd = ["hc", *args]
        res = self._runner(cmd, cwd)
        if res.returncode != 0:
            raise ExternalCommandError(cmd, res.returncode, res.stderr)
        return res.stdout

    def _run_json(self, args: list[str], cwd: Path | None = None) -> Any:
        out = self._run(args, cwd)
        if not out.strip():
            return None
        return json.loads(out)

    def run(
        self,
        cmd: Sequence[str],
        *,
        name: str | None = None,
        cwd: Path | None = None,
        labels: dict[str, str] | None = None,
        bg: bool = True,
        no_parent: bool = False,
        no_notify: bool = False,
        outlive_parent: bool = False,
        rm: bool = False,
        keep: bool = False,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        args = ["run", "--json"]
        if bg:
            args.append("--bg")
        if no_parent:
            args.append("--no-parent")
        if no_notify:
            args.append("--no-notify")
        if outlive_parent:
            args.append("--outlive-parent")
        if rm:
            args.append("--rm")
        if keep:
            args.append("--keep")
        if timeout is not None:
            args.extend(["--timeout", str(timeout)])
        if name:
            args.extend(["--name", name])
        if cwd is not None:
            args.extend(["--cwd", str(cwd)])
        if labels:
            for k, v in labels.items():
                args.extend(["--label", f"{k}={v}"])
        args.append("--")
        args.extend(cmd)
        data = self._run_json(args)
        return data if isinstance(data, dict) else {}

    def ls(
        self,
        *,
        all_terminals: bool = False,
        labels: dict[str, str] | None = None,
    ) -> list[TerminalInfo]:
        args = ["ls", "--json"]
        if all_terminals:
            args.append("--all")
        if labels:
            for k, v in labels.items():
                args.extend(["--label", f"{k}={v}"])
        data = self._run_json(args)
        if isinstance(data, dict):
            items = data.get("terminals") or data.get("items") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        return [_parse_terminal(item) for item in items if isinstance(item, dict)]

    def get(self, target: str) -> TerminalInfo | None:
        cmd = ["hc", "get", "--json", target]
        res = self._runner(cmd, None)
        if res.returncode == 3:
            return None
        if res.returncode != 0:
            raise ExternalCommandError(cmd, res.returncode, res.stderr)
        if not res.stdout.strip():
            return None
        data = json.loads(res.stdout)
        return _parse_terminal(data) if isinstance(data, dict) else None

    def read(self, target: str, *, lines: int = 200) -> str:
        return self._run(["read", "--lines", str(lines), target])

    def wait(
        self,
        target: str | None = None,
        *,
        children: str | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        args = ["wait", "--json"]
        if children is not None:
            args.extend(["--children", children])
        if timeout is not None:
            args.extend(["--timeout", str(timeout)])
        if target is not None:
            args.append(target)
        data = self._run_json(args)
        return data if isinstance(data, dict) else {}

    def send(
        self,
        target: str,
        text: str,
        *,
        force: bool = False,
        wait: bool = False,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        args = ["send", "--json"]
        if force:
            args.append("--force")
        if wait:
            args.append("--wait")
        if timeout is not None:
            args.extend(["--timeout", str(timeout)])
        args.extend([target, text])
        data = self._run_json(args)
        return data if isinstance(data, dict) else {}

    def kill(self, target: str) -> None:
        cmd = ["hc", "kill", "--json", target]
        res = self._runner(cmd, None)
        if res.returncode in (0, 3, 11):
            return
        raise ExternalCommandError(cmd, res.returncode, res.stderr)

    def rm(self, target: str) -> None:
        cmd = ["hc", "rm", "--json", target]
        res = self._runner(cmd, None)
        if res.returncode in (0, 3):
            return
        raise ExternalCommandError(cmd, res.returncode, res.stderr)

    def list_herdr_spaces(self) -> tuple[bool, list[dict[str, Any]], str]:
        cmd = ["herdr-app", "ls"]
        try:
            res = self._runner(cmd, None)
        except OSError as exc:
            return False, [], str(exc)
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or "").strip() or f"종료 코드 {res.returncode}"
            return False, [], err_msg
        text = res.stdout.strip()
        if not text:
            return True, [], ""

        if text.startswith("[") or text.startswith("{"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                data = None
            items = data.get("spaces", []) if isinstance(data, dict) else data
            if isinstance(items, list):
                spaces: list[dict[str, Any]] = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    raw_tabs = item.get("tabs")
                    tabs = [t for t in raw_tabs if isinstance(t, dict)] if isinstance(raw_tabs, list) else []
                    spaces.append(
                        {
                            "id": str(item.get("id") or ""),
                            "name": str(item.get("name") or ""),
                            "folder": str(item.get("folder") or ""),
                            "tabs": tabs,
                        }
                    )
                return True, spaces, ""

        spaces = []
        for line in text.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2:
                spaces.append({"id": parts[0], "name": parts[1], "folder": "", "tabs": []})
        return True, spaces, ""

    def find_herdr_space_id(self, space_name: str) -> str | None:
        ok, spaces, _ = self.list_herdr_spaces()
        if not ok:
            return None
        for space in spaces:
            if space.get("name") == space_name and space.get("id"):
                return space["id"]
        return None

    def create_herdr_space(self, name: str, folder: Path, *, focus: bool = False) -> SpaceCreation:
        payload = json.dumps({"name": name, "folder": str(folder), "focus": focus}, ensure_ascii=False)
        try:
            res = self._runner(["herdr-app", "do", "space.new", payload], None)
        except OSError as exc:
            return SpaceCreation(ok=False, error=str(exc))
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or "").strip() or f"종료 코드 {res.returncode}"
            return SpaceCreation(ok=False, error=err_msg)
        if not res.stdout.strip():
            return SpaceCreation(ok=True)
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return SpaceCreation(ok=True)
        if not isinstance(data, dict):
            return SpaceCreation(ok=True)
        if data.get("ok") is False:
            return SpaceCreation(ok=False, error=str(data.get("error") or "space.new 실패"))
        raw_space = data.get("space")
        raw_id = raw_space.get("id") if isinstance(raw_space, dict) else raw_space or data.get("id")
        raw_tab = data.get("tab")
        return SpaceCreation(
            ok=True,
            id=str(raw_id) if raw_id else None,
            first_tab=str(raw_tab) if isinstance(raw_tab, str) and raw_tab else None,
        )

    def close_herdr_tab(self, tab_id: str) -> bool:
        payload = json.dumps({"id": tab_id, "confirmed": True})
        try:
            res = self._runner(["herdr-app", "do", "tab.close", payload], None)
        except OSError:
            return False
        if res.returncode != 0:
            return False
        try:
            data = json.loads(res.stdout) if res.stdout.strip() else {}
        except json.JSONDecodeError:
            return True
        return not (isinstance(data, dict) and data.get("ok") is False)

    def find_herdr_tab_id(
        self,
        terminal_address: str,
        *,
        space_id: str | None = None,
        attempts: int = 5,
        delay: float = 1.0,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> str | None:
        place = self.find_herdr_terminal_place(terminal_address, space_id=space_id, attempts=attempts, delay=delay, sleep_fn=sleep_fn)
        return place.tab_id if place else None

    def find_herdr_terminal_place(
        self,
        terminal_address: str,
        *,
        space_id: str | None = None,
        attempts: int = 5,
        delay: float = 1.0,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> TerminalPlace | None:
        if not terminal_address:
            return None
        sleep = sleep_fn or time.sleep

        for attempt in range(max(1, attempts)):
            try:
                res = self._runner(["herdr-app", "ls"], None)
            except OSError:
                res = None

            if res is not None and res.returncode == 0 and res.stdout.strip():
                try:
                    data = json.loads(res.stdout)
                except json.JSONDecodeError:
                    data = None
                if isinstance(data, dict):
                    spaces = data.get("spaces", [])
                    if isinstance(spaces, list):
                        for space in spaces:
                            if not isinstance(space, dict):
                                continue
                            if space_id and space.get("id") and str(space.get("id")) != space_id:
                                continue
                            tabs = space.get("tabs", [])
                            if not isinstance(tabs, list):
                                continue
                            for tab in tabs:
                                if not isinstance(tab, dict):
                                    continue
                                terms = tab.get("terminals", [])
                                if not isinstance(terms, list):
                                    continue
                                matched = next(
                                    (
                                        t
                                        for t in terms
                                        if (isinstance(t, dict) and t.get("terminal") == terminal_address) or t == terminal_address
                                    ),
                                    None,
                                )
                                if matched is not None and tab.get("id"):
                                    pane = matched.get("pane") if isinstance(matched, dict) else None
                                    return TerminalPlace(tab_id=str(tab["id"]), pane_id=str(pane) if pane else None)

            if attempt + 1 < attempts and delay > 0:
                sleep(delay)
        return None

    def rename_herdr_tab(self, tab_id: str, name: str) -> bool:
        payload = json.dumps({"id": tab_id, "name": name}, ensure_ascii=False)
        try:
            res = self._runner(["herdr-app", "do", "tab.rename", payload], None)
        except OSError:
            return False
        if res.returncode != 0:
            return False
        if not res.stdout.strip():
            return True
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return True
        return bool(data.get("ok")) if isinstance(data, dict) else True

    def rename_herdr_pane(self, pane_id: str, name: str) -> bool:
        payload = json.dumps({"pane": pane_id, "name": name}, ensure_ascii=False)
        try:
            res = self._runner(["herdr-app", "do", "pane.rename", payload], None)
        except OSError:
            return False
        if res.returncode != 0:
            return False
        if not res.stdout.strip():
            return True
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return True
        return bool(data.get("ok")) if isinstance(data, dict) else True

    def rename_terminal_pane(
        self,
        terminal_address: str,
        pane_name: str,
        *,
        space_id: str | None = None,
        attempts: int = 5,
        delay: float = 1.0,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> bool:
        place = self.find_herdr_terminal_place(terminal_address, space_id=space_id, attempts=attempts, delay=delay, sleep_fn=sleep_fn)
        if not place or not place.pane_id:
            return False
        return self.rename_herdr_pane(place.pane_id, pane_name)

    def rename_terminal_tab(
        self,
        terminal_address: str,
        tab_name: str,
        *,
        space_id: str | None = None,
        attempts: int = 5,
        delay: float = 1.0,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> bool:
        tab_id = self.find_herdr_tab_id(
            terminal_address,
            space_id=space_id,
            attempts=attempts,
            delay=delay,
            sleep_fn=sleep_fn,
        )
        if not tab_id:
            return False
        return self.rename_herdr_tab(tab_id, tab_name)
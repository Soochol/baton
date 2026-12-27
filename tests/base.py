from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class IsolatedTickTestCase(unittest.TestCase):
    """Isolate baton state (tick.lock, issue dirs), HOME, and time.sleep from the host."""

    def setUp(self) -> None:
        super().setUp()
        self._isolated_state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._isolated_state_dir.cleanup)
        self._isolated_home_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._isolated_home_dir.cleanup)
        self.fake_home = Path(self._isolated_home_dir.name)
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": self._isolated_home_dir.name,
                "ANTIGRAVITY_CLI_HOME": "",
                "XDG_STATE_HOME": self._isolated_state_dir.name,
            },
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep_patcher = mock.patch("time.sleep", lambda _: None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)
        popup_patcher = mock.patch("baton.alert.show_popup", return_value=1)
        self.show_popup = popup_patcher.start()
        self.addCleanup(popup_patcher.stop)


class FakeResult:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _hc_ls_item(term: dict[str, object]) -> dict[str, object]:
    """Build real `hc ls --json` terminal item (no `labels`, string `status`)."""
    status_obj = term.get("status")
    status_str = status_obj["state"] if isinstance(status_obj, dict) else status_obj
    return {
        "address": term["address"],
        "name": term["name"],
        "state": term["state"],
        "status": status_str,
        "turn": term.get("turn", 0),
        "cwd": term.get("cwd"),
    }


def _hc_get_item(term: dict[str, object]) -> dict[str, object]:
    """Build real `hc get --json` terminal item (`status` is dict, `labels` present, `name` nullable)."""
    return {
        "address": term["address"],
        "name": term["name"],
        "state": term["state"],
        "status": term.get("status"),
        "turn": term.get("turn", 0),
        "labels": term.get("labels", {}),
        "exit_code": term.get("exit_code"),
        "cwd": term.get("cwd"),
    }

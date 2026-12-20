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

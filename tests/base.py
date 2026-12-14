from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class IsolatedTickTestCase(unittest.TestCase):
    """Isolate default tick.lock, handoffs dir, HOME, and time.sleep from the host."""

    def setUp(self) -> None:
        super().setUp()
        self._isolated_state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._isolated_state_dir.cleanup)
        self._isolated_home_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._isolated_home_dir.cleanup)
        self.fake_home = Path(self._isolated_home_dir.name)
        isolated_handoffs = Path(self._isolated_state_dir.name) / "handoffs"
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
        for mod_name in ("baton.config", "baton.lead", "baton.tick"):
            handoffs_patcher = mock.patch(f"{mod_name}.DEFAULT_HANDOFFS_DIR", isolated_handoffs)
            handoffs_patcher.start()
            self.addCleanup(handoffs_patcher.stop)
        sleep_patcher = mock.patch("time.sleep", lambda _: None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

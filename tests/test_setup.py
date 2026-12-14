from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from baton.cli import main
from baton.config import (
    LeadConfig,
    LeadSettings,
    apply_lead_settings,
    lead_for_labels,
    load_lead_settings,
    write_lead_settings,
)


class LeadSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "lead.toml"
        self.projects = Path(self._dir.name) / "projects.toml"
        patcher = mock.patch.dict(os.environ, {"BATON_LEAD_FILE": str(self.path), "BATON_PROJECTS_FILE": str(self.projects)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._dir.cleanup)

    def test_missing_file_keeps_repo_lead(self) -> None:
        lead = LeadConfig(mode="poteto", agent="claude", model="claude-opus-5-5")
        self.assertEqual(apply_lead_settings(lead, load_lead_settings()).agent, "claude")
        self.assertEqual(apply_lead_settings(lead, load_lead_settings()).model, "claude-opus-5-5")

    def test_settings_override_agent_and_model(self) -> None:
        write_lead_settings(LeadSettings(agent="agy", models={"agy": "gemini-4-neon-high"}))
        lead = apply_lead_settings(LeadConfig(mode="poteto", agent="claude", model="claude-opus-5-5"), load_lead_settings())
        self.assertEqual((lead.mode, lead.agent, lead.model), ("poteto", "agy", "gemini-4-neon-high"))

    def test_agent_label_uses_settings_model_for_that_agent(self) -> None:
        write_lead_settings(LeadSettings(models={"agy": "gemini-4-hydrogen-high"}))
        lead = apply_lead_settings(LeadConfig(mode="poteto", agent="claude", model="claude-opus-5-5"), load_lead_settings())
        self.assertEqual(lead_for_labels(lead, ["lead:agy"]).model, "gemini-4-hydrogen-high")
        self.assertEqual(lead_for_labels(lead, ["lead:claude"]).model, "claude-opus-5-5")

    def test_setup_commands_write_and_reset_settings(self) -> None:
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["setup", "lead", "--agent", "agy", "--model", "gemini-4-neon-high"]), 0)
            self.assertEqual(main(["setup", "model", "--agent", "claude", "--model", "claude-sonnet-5-5"]), 0)
        settings = load_lead_settings()
        self.assertEqual(settings.agent, "agy")
        self.assertEqual(dict(settings.models), {"agy": "gemini-4-neon-high", "claude": "claude-sonnet-5-5"})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["setup", "reset"]), 0)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()

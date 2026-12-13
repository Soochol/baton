from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from baton.config import (
    ConfigError,
    load_models_config,
    load_projects,
    load_repo_config,
    render_agent_command,
    resolve_models,
)


class ConfigTest(unittest.TestCase):
    def test_load_projects_missing_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_projects(Path(tmp) / "missing.toml"), [])

    def test_load_projects_parses_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "projects.toml"
            p.write_text('[[project]]\npath = "./repo-a"\n', encoding="utf-8")
            entries = load_projects(p)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].path, (Path(tmp) / "repo-a").resolve())

    def test_default_models_toml_loads_and_separates_impl_and_review(self) -> None:
        cfg = load_models_config()
        resolved, warnings = resolve_models(cfg)
        self.assertEqual(resolved["implementer"].model, "gemini-4-hydrogen-high")
        self.assertEqual(resolved["reviewer"].model, "gemini-4-neon-high")
        self.assertEqual(warnings, [])

    def test_repo_override_and_same_model_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                """
[verify]
local = ["python3 -m unittest"]

[workspace]
worktrees = "../sandbox-wt"
herdr_space = "sandbox"

[models.reviewer]
model = "gemini-4-hydrogen-high"
""",
                encoding="utf-8",
            )
            models_cfg = load_models_config()
            repo_cfg = load_repo_config(repo)
            self.assertEqual(repo_cfg.worktrees, (Path(tmp) / "sandbox-wt").resolve())
            self.assertEqual(repo_cfg.herdr_space, "sandbox")
            resolved, warnings = resolve_models(models_cfg, repo_cfg)
            self.assertEqual(resolved["reviewer"].model, "gemini-4-hydrogen-high")
            self.assertEqual(len(warnings), 1)
            self.assertIn("경고", warnings[0])

    def test_unknown_agent_raises_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[models.implementer]\nagent = "unknown"\nmodel = "x"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                resolve_models(load_models_config(), load_repo_config(repo))

    def test_render_agent_command_preserves_braces_in_task(self) -> None:
        cfg = load_models_config()
        cmd = render_agent_command(cfg.agents["agy"], "gemini-4-hydrogen-high", 'write {"a": 1}')
        self.assertEqual(
            cmd,
            ["agy", "--model", "gemini-4-hydrogen-high", "--mode", "auto", "-i", 'write {"a": 1}'],
        )


if __name__ == "__main__":
    unittest.main()

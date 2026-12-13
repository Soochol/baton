from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from baton.config import (
    ConfigError,
    load_models_config,
    load_projects,
    load_repo_config,
    match_glob,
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

    def test_verify_steps_and_checks_config_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sandbox"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                """
[verify]
local = ["echo always"]

[[verify.step]]
run = "pytest backend"
when = ["backend/**/*.py", "pyproject.toml"]

[[verify.step]]
run = "npm test"

[checks]
required = ["ci-ok", "lint"]
timeout_minutes = 45
""",
                encoding="utf-8",
            )
            cfg = load_repo_config(repo)
            self.assertEqual(cfg.verify_local, ["echo always"])
            self.assertEqual(cfg.verify_timeout_minutes, 30)
            self.assertEqual(len(cfg.verify_steps), 3)
            self.assertEqual(cfg.verify_steps[0].run, "echo always")
            self.assertEqual(cfg.verify_steps[0].when, [])
            self.assertEqual(cfg.verify_steps[1].run, "pytest backend")
            self.assertEqual(cfg.verify_steps[1].when, ["backend/**/*.py", "pyproject.toml"])
            self.assertEqual(cfg.verify_steps[2].run, "npm test")
            self.assertEqual(cfg.verify_steps[2].when, [])
            self.assertEqual(cfg.checks.required, ["ci-ok", "lint"])
            self.assertEqual(cfg.checks.timeout_minutes, 45)

            (repo / "baton.toml").write_text("[verify]\ntimeout_minutes = 75\n", encoding="utf-8")
            self.assertEqual(load_repo_config(repo).verify_timeout_minutes, 75)

            for bad in ("0", "-5", "true", '"30"'):
                (repo / "baton.toml").write_text(f"[verify]\ntimeout_minutes = {bad}\n", encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_repo_config(repo)

            (repo / "baton.toml").write_text("[checks]\ntimeout_minutes = 0\n", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_repo_config(repo)

    def test_match_glob(self) -> None:
        self.assertTrue(match_glob("backend/**/*.py", "backend/app.py"))
        self.assertTrue(match_glob("backend/**/*.py", "backend/sub/mod.py"))
        self.assertFalse(match_glob("backend/**/*.py", "frontend/app.py"))
        self.assertTrue(match_glob("frontend/**", "frontend/src/index.ts"))
        self.assertTrue(match_glob("src/*.py", "src/main.py"))
        self.assertFalse(match_glob("src/*.py", "src/sub/main.py"))
        self.assertTrue(match_glob("**/*.md", "README.md"))
        self.assertTrue(match_glob("docs/**", "docs\\guide\\intro.md"))
        self.assertFalse(match_glob("web/**", "web"))
        self.assertTrue(match_glob("web/**", "web/index.html"))
        self.assertTrue(match_glob("**.py", "main.py"))
        self.assertTrue(match_glob("**.py", "src/sub/main.py"))
        self.assertFalse(match_glob("*.py", "src/main.py"))
        self.assertTrue(match_glob("src/**.py", "src/sub/main.py"))
        self.assertFalse(match_glob("src/**.py", "other/main.py"))


if __name__ == "__main__":
    unittest.main()

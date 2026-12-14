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

    def test_lead_config_defaults_poteto_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sandbox"
            repo.mkdir()

            (repo / "baton.toml").write_text('[verify]\nlocal = []\n', encoding="utf-8")
            default_cfg = load_repo_config(repo)
            self.assertEqual(default_cfg.lead.mode, "script")
            self.assertEqual(default_cfg.lead.agent, "claude")
            self.assertEqual(default_cfg.lead.model, "claude-opus-5-5")
            self.assertEqual(default_cfg.lead.permission_mode, "acceptEdits")

            (repo / "baton.toml").write_text(
                '[lead]\nmode = "poteto"\nmodel = "any-custom-model"\npermission_mode = "bypassPermissions"\n',
                encoding="utf-8",
            )
            poteto_cfg = load_repo_config(repo)
            self.assertEqual(poteto_cfg.lead.mode, "poteto")
            self.assertEqual(poteto_cfg.lead.agent, "claude")
            self.assertEqual(poteto_cfg.lead.model, "any-custom-model")
            self.assertEqual(poteto_cfg.lead.permission_mode, "bypassPermissions")

            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\nagent = "agy"\n', encoding="utf-8")
            agy_default_cfg = load_repo_config(repo)
            self.assertEqual(agy_default_cfg.lead.agent, "agy")
            self.assertEqual(agy_default_cfg.lead.model, "claude-opus-5-5-high")
            self.assertEqual(agy_default_cfg.lead.permission_mode, "accept-edits")

            for perm in ("accept-edits", "auto", "plan"):
                (repo / "baton.toml").write_text(
                    f'[lead]\nmode = "poteto"\nagent = "agy"\nmodel = "gemini-4-custom"\npermission_mode = "{perm}"\n',
                    encoding="utf-8",
                )
                cfg = load_repo_config(repo)
                self.assertEqual(cfg.lead.permission_mode, perm)
                self.assertEqual(cfg.lead.model, "gemini-4-custom")

            (repo / "baton.toml").write_text('[lead]\nmode = "script"\n', encoding="utf-8")
            script_cfg = load_repo_config(repo)
            self.assertEqual(script_cfg.lead.mode, "script")

            for bad_toml in (
                '[lead]\nmode = "invalid"\n',
                '[lead]\nmode = ""\n',
                '[lead]\nmode = 123\n',
                'lead = "poteto"\n',
                '[lead]\nagent = "codex"\n',
                '[lead]\nagent = ""\n',
                '[lead]\nagent = 123\n',
                '[lead]\nmodel = ""\n',
                '[lead]\npermission_mode = "  "\n',
                '[lead]\nagent = "claude"\npermission_mode = "accept-edits"\n',
                '[lead]\nagent = "claude"\npermission_mode = "invalid"\n',
                '[lead]\nagent = "agy"\npermission_mode = "acceptEdits"\n',
                '[lead]\nagent = "agy"\npermission_mode = "bypassPermissions"\n',
                '[lead]\nagent = "agy"\npermission_mode = "invalid"\n',
            ):
                (repo / "baton.toml").write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_repo_config(repo)

    def test_claude_permission_modes_match_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sandbox"
            repo.mkdir()

            for perm in ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan"):
                (repo / "baton.toml").write_text(
                    f'[lead]\nmode = "poteto"\npermission_mode = "{perm}"\n',
                    encoding="utf-8",
                )
                cfg = load_repo_config(repo)
                self.assertEqual(cfg.lead.agent, "claude")
                self.assertEqual(cfg.lead.permission_mode, perm)

            for bad_toml in (
                '[lead]\nmode = "poteto"\npermission_mode = "default"\n',
                '[lead]\nmode = "poteto"\nagent = "claude"\npermission_mode = "default"\n',
            ):
                (repo / "baton.toml").write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_repo_config(repo)

    def test_merge_config_defaults_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sandbox"
            repo.mkdir()

            (repo / "baton.toml").write_text('[lead]\nmode = "poteto"\n', encoding="utf-8")
            default_cfg = load_repo_config(repo)
            self.assertEqual(default_cfg.merge.method, "queue")
            self.assertEqual(default_cfg.merge.label, "queue")

            (repo / "baton.toml").write_text(
                '[merge]\nmethod = "queue"\nlabel = "  merge-queue  "\n',
                encoding="utf-8",
            )
            queue_cfg = load_repo_config(repo)
            self.assertEqual(queue_cfg.merge.method, "queue")
            self.assertEqual(queue_cfg.merge.label, "merge-queue")

            (repo / "baton.toml").write_text('[merge]\nmethod = "direct"\n', encoding="utf-8")
            direct_cfg = load_repo_config(repo)
            self.assertEqual(direct_cfg.merge.method, "direct")
            self.assertEqual(direct_cfg.merge.label, "queue")

            for bad_toml in (
                'merge = "queue"\n',
                '[merge]\nmethod = "auto"\n',
                '[merge]\nmethod = ""\n',
                '[merge]\nmethod = 123\n',
                '[merge]\nlabel = ""\n',
                '[merge]\nlabel = "   "\n',
                '[merge]\nlabel = true\n',
                '[merge]\nlabel = 123\n',
            ):
                (repo / "baton.toml").write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_repo_config(repo)


if __name__ == "__main__":
    unittest.main()

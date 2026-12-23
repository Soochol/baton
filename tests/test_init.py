from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from baton.cli import build_parser, main as cli_main
from baton.config import load_projects, load_repo_config
from baton.github import BATON_LABELS, GitClient, GitHubClient
from baton.hc import HcClient
from baton.init import detect_verify_steps, is_github_url, run_init
from tests.base import IsolatedTickTestCase
from tests.test_harness import FakeResult
from tests.test_issue import VALID_FEATURE


def _git_real_runner(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=False,
    )


class InitTest(IsolatedTickTestCase):

    def _write_models_toml(self, path: Path) -> Path:
        path.write_text(
            """
[agents.agy]
command = ["agy", "--model", "{model}", "--mode", "auto", "-i", "{task}"]

[agents.claude]
command = ["claude", "--model", "{model}", "--permission-mode", "acceptEdits", "{task}"]

[roles.implementer]
agent = "agy"
model = "gemini-4-hydrogen-high"

[roles.reviewer]
agent = "agy"
model = "gemini-4-neon-high"
""",
            encoding="utf-8",
        )
        return path

    def test_is_github_url(self) -> None:
        self.assertTrue(is_github_url("https://github.com/Soochol/vallythevally.git"))
        self.assertTrue(is_github_url("https://github.com/Soochol/baton-sandbox"))
        self.assertTrue(is_github_url("git@github.com:Soochol/vallythevally.git"))
        self.assertTrue(is_github_url("ssh://git@github.com/Soochol/vallythevally.git"))
        self.assertFalse(is_github_url("https://gitlab.com/Soochol/repo.git"))
        self.assertFalse(is_github_url("https://github.com.evil.com/Soochol/repo.git"))

    def test_detect_verify_steps_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) Rust + pnpm web subdir + desktop without test + ignored scripts/
            repo1 = root / "vally"
            (repo1 / "web").mkdir(parents=True)
            (repo1 / "desktop").mkdir(parents=True)
            (repo1 / "scripts").mkdir(parents=True)
            (repo1 / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/a"]\n', encoding="utf-8")
            (repo1 / "web" / "package.json").write_text(
                json.dumps({"name": "web", "scripts": {"test": "vitest run", "build": "vite build"}}),
                encoding="utf-8",
            )
            (repo1 / "web" / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
            (repo1 / "desktop" / "package.json").write_text(
                json.dumps({"name": "desktop", "scripts": {"tauri": "tauri"}}),
                encoding="utf-8",
            )
            (repo1 / "scripts" / "test-web.py").write_text("print('skip')\n", encoding="utf-8")

            steps1 = detect_verify_steps(repo1)
            self.assertEqual(
                [(s.run, s.when) for s in steps1],
                [
                    ("cargo test --workspace", ["**/*.rs", "**/Cargo.toml", "Cargo.lock"]),
                    ("pnpm --dir web test", ["web/**"]),
                ],
            )

            # 2) Python unittest without pyproject.toml
            repo2 = root / "py-unittest"
            (repo2 / "tests").mkdir(parents=True)
            (repo2 / "tests" / "test_mod.py").write_text("import unittest\n", encoding="utf-8")
            steps2 = detect_verify_steps(repo2)
            self.assertEqual(
                [(s.run, s.when) for s in steps2],
                [("python3 -m unittest discover -s tests", ["**/*.py"])],
            )

            # 3) Python pytest with pyproject.toml + npm & yarn subdirs
            repo3 = root / "py-pytest"
            (repo3 / "frontend").mkdir(parents=True)
            (repo3 / "admin").mkdir(parents=True)
            (repo3 / "tests").mkdir(parents=True)
            (repo3 / "tests" / "test_app.py").write_text("def test_ok(): pass\n", encoding="utf-8")
            (repo3 / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
            (repo3 / "frontend" / "package.json").write_text(
                json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8"
            )
            (repo3 / "frontend" / "package-lock.json").write_text("{}\n", encoding="utf-8")
            (repo3 / "admin" / "package.json").write_text(
                json.dumps({"scripts": {"test": "vitest"}}), encoding="utf-8"
            )
            (repo3 / "admin" / "yarn.lock").write_text("", encoding="utf-8")
            steps3 = detect_verify_steps(repo3)
            self.assertEqual(
                [(s.run, s.when) for s in steps3],
                [
                    ("python3 -m pytest -q", ["**/*.py"]),
                    ("yarn --cwd admin test", ["admin/**"]),
                    ("npm --prefix frontend test", ["frontend/**"]),
                ],
            )

    def test_step1_fails_on_missing_tool_or_gh_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            repo = root / "repo"
            repo.mkdir()

            out = io.StringIO()
            rc = run_init(
                str(repo),
                models_path=models_path,
                which_fn=lambda name: None if name == "claude" else f"/usr/bin/{name}",
                out=out,
            )
            self.assertEqual(rc, 1)
            self.assertIn("실패:", out.getvalue())
            self.assertIn("claude", out.getvalue())

            def fail_auth_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(1, "", "You are not logged into any GitHub hosts")
                return FakeResult(1, "", f"unexpected: {cmd}")

            out2 = io.StringIO()
            rc2 = run_init(
                str(repo),
                models_path=models_path,
                gh=GitHubClient(runner=fail_auth_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out2,
            )
            self.assertEqual(rc2, 1)
            self.assertIn("실패: gh auth status", out2.getvalue())

    def test_step2_rejects_non_github_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            repo = root / "repo"
            repo.mkdir()

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "Logged in", "")
                if cmd == ["git", "rev-parse", "--show-toplevel"]:
                    return FakeResult(0, str(repo), "")
                if cmd == ["git", "remote", "get-url", "origin"]:
                    return FakeResult(0, "https://gitlab.com/org/repo.git", "")
                return FakeResult(1, "", f"unexpected: {cmd}")

            out = io.StringIO()
            rc = run_init(
                str(repo),
                models_path=models_path,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out,
            )
            self.assertEqual(rc, 1)
            self.assertIn("실패: origin이 GitHub 저장소가 아닙니다", out.getvalue())

    def test_step3_rules_fallback_and_existing_baton_toml_warns_missing_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            repo = root / "myrepo"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                """
[checks]
required = ["lint"]

[workspace]
worktrees = "../myrepo-wt"
herdr_space = "myrepo"
""",
                encoding="utf-8",
            )
            projects_path = root / "projects.toml"
            agy_settings = root / "settings.json"
            agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(repo.resolve())]}), encoding="utf-8")

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["git", "rev-parse", "--show-toplevel"]:
                    return FakeResult(0, str(repo), "")
                if cmd == ["git", "remote", "get-url", "origin"]:
                    return FakeResult(0, "https://github.com/Soochol/myrepo.git", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/myrepo",
                                "defaultBranchRef": {"name": "main"},
                                "visibility": "PUBLIC",
                            }
                        ),
                    )
                if cmd == ["gh", "api", "repos/Soochol/myrepo/branches/main/protection"]:
                    return FakeResult(1, "", "gh: Branch not protected (HTTP 404)")
                if cmd == ["gh", "api", "repos/Soochol/myrepo/rules/branches/main"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "type": "required_status_checks",
                                    "parameters": {
                                        "required_status_checks": [{"context": "ci-ok", "integration_id": 15368}]
                                    },
                                }
                            ]
                        ),
                    )
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": name} for name, _, _ in BATON_LABELS]))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "myrepo", "tabs": []}]}))
                if cmd[:3] == ["hc", "ls", "--json"]:
                    return FakeResult(0, "[]")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/myrepo"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            out = io.StringIO()
            rc = run_init(
                str(repo),
                dry_run=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out,
            )
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("주의: 이슈와 상태판 댓글이 공개된다", text)
            self.assertIn("확인: 필수 검사 1개 발견 (ci-ok)", text)
            self.assertIn("건너뜀: baton.toml이 이미 있습니다", text)
            self.assertIn("주의: baton.toml의 [checks] required에 필수 검사가 없습니다: ci-ok", text)
            self.assertIn("확인: agy 이미 신뢰됨", text)

    def test_dry_run_creates_nothing_and_prints_full_draft_and_scoped_tick(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            repo = root / "vallythevally"
            (repo / "web").mkdir(parents=True)
            (repo / "Cargo.toml").write_text('[workspace]\nmembers = []\n', encoding="utf-8")
            (repo / "web" / "package.json").write_text(
                json.dumps({"scripts": {"test": "pnpm wasm && vitest run"}}), encoding="utf-8"
            )
            (repo / "web" / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
            other_repo = root / "other"
            other_repo.mkdir()
            projects_path = root / "projects.toml"
            projects_path.write_text(f'[[project]]\npath = "{other_repo}"\n', encoding="utf-8")
            agy_settings = root / "settings.json"
            agy_settings.write_text(json.dumps({"trustedWorkspaces": []}), encoding="utf-8")

            mutating_calls: list[list[str]] = []

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["git", "rev-parse", "--show-toplevel"]:
                    return FakeResult(0, str(repo), "")
                if cmd == ["git", "remote", "get-url", "origin"]:
                    return FakeResult(0, "https://github.com/Soochol/vallythevally.git", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/vallythevally",
                                "defaultBranchRef": {"name": "main"},
                                "visibility": "PUBLIC",
                            }
                        ),
                    )
                if cmd == ["gh", "api", "repos/Soochol/vallythevally/branches/main/protection"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "required_status_checks": {
                                    "contexts": ["ci-ok"],
                                    "checks": [{"context": "ci-ok", "app_id": 15368}],
                                }
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": "bug"}]))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(0, json.dumps({"spaces": []}))
                if cmd[:3] == ["hc", "ls", "--json"]:
                    return FakeResult(0, "[]")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    self.assertEqual(cwd, repo.resolve())
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/vallythevally"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    if "baton:ready" in cmd:
                        return FakeResult(
                            0,
                            json.dumps(
                                [
                                    {
                                        "number": 42,
                                        "title": "Add widget",
                                        "body": VALID_FEATURE,
                                        "author": {"login": "Soochol"},
                                        "labels": [{"name": "baton:ready"}],
                                        "state": "OPEN",
                                        "url": "https://github.com/Soochol/vallythevally/issues/42",
                                    }
                                ]
                            ),
                        )
                    return FakeResult(0, "[]")
                mutating_calls.append(cmd)
                return FakeResult(1, "", f"unexpected mutating call: {cmd}")

            out = io.StringIO()
            err = io.StringIO()
            rc = run_init(
                str(repo),
                dry_run=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out,
                err=err,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(err.getvalue(), "")
            self.assertEqual(mutating_calls, [])
            self.assertFalse((repo / "baton.toml").exists())
            self.assertFalse((root / "vallythevally-baton-wt").exists())
            self.assertEqual([e.path for e in load_projects(projects_path)], [other_repo.resolve()])

            text = out.getvalue()
            self.assertIn("# 자동 추측이다. 검토하고 고친다.", text)
            self.assertIn('run = "cargo test --workspace"', text)
            self.assertIn('run = "pnpm --dir web test"', text)
            self.assertIn('required = ["ci-ok"]', text)
            self.assertIn('worktrees = "../vallythevally-baton-wt"', text)
            self.assertIn('herdr_space = "vallythevally-baton"', text)
            self.assertIn("만듦: [dry-run] worktree 폴더 생성 예정", text)
            self.assertIn("vallythevally-baton-wt", text)
            self.assertIn("만듦: [dry-run] Herdr space 'vallythevally-baton' 생성 예정", text)
            self.assertIn("만듦: [dry-run] agy 신뢰 폴더 등록 예정", text)
            self.assertIn("[dry-run] would_launch: Soochol/vallythevally#42 (baton:ready) - baton:ready 접수", text)

    def test_full_init_and_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            repo = root / "sandbox"
            (repo / "tests").mkdir(parents=True)
            (repo / "tests" / "test_x.py").write_text("import unittest\n", encoding="utf-8")
            projects_path = root / "projects.toml"
            agy_settings = root / "missing-settings.json"

            created_labels: list[str] = []
            created_spaces: list[dict[str, object]] = []
            existing_labels: set[str] = {"baton:ready"}

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["git", "rev-parse", "--show-toplevel"]:
                    return FakeResult(0, str(repo), "")
                if cmd == ["git", "remote", "get-url", "origin"]:
                    return FakeResult(0, "git@github.com:Soochol/sandbox.git", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/sandbox",
                                "defaultBranchRef": {"name": "main"},
                                "visibility": "PRIVATE",
                            }
                        ),
                    )
                if cmd[:2] == ["gh", "api"]:
                    return FakeResult(1, "", "HTTP 403 Upgrade to GitHub Pro")
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": n} for n in sorted(existing_labels)]))
                if cmd[:3] == ["gh", "label", "create"]:
                    lbl = cmd[3]
                    created_labels.append(lbl)
                    existing_labels.add(lbl)
                    return FakeResult(0, "", "")
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(0, json.dumps({"spaces": created_spaces}))
                if cmd[:3] == ["herdr-app", "do", "space.new"]:
                    payload = json.loads(cmd[3])
                    created_spaces.append(
                        {
                            "id": "sp-new",
                            "name": payload["name"],
                            "folder": payload["folder"],
                            "tabs": [{"id": "tb-default", "name": "1", "app": None, "terminals": []}],
                        }
                    )
                    self.assertEqual(payload["focus"], False)
                    return FakeResult(0, json.dumps({"ok": True, "id": "sp-new"}))
                if cmd[:3] == ["hc", "ls", "--json"]:
                    return FakeResult(0, "[]")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/sandbox"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            # 1st run
            out1 = io.StringIO()
            rc1 = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out1,
            )
            self.assertEqual(rc1, 0)
            text1 = out1.getvalue()
            self.assertIn("주의: 브랜치 보호를 읽을 권한이 없다", text1)
            self.assertIn("만듦: baton.toml 초안 작성", text1)
            self.assertIn("주의: 커밋하지 않았다", text1)
            self.assertIn("만듦: baton 라벨 14개 생성", text1)
            self.assertIn("만듦: projects.toml에 저장소 등록", text1)
            self.assertIn("만듦: worktree 폴더 생성", text1)
            self.assertIn("만듦: Herdr space 'sandbox-baton' 생성", text1)
            self.assertIn("주의: agy 신뢰 폴더 목록을 찾지 못했습니다", text1)

            cfg = load_repo_config(repo)
            self.assertEqual(cfg.checks.required, [])
            self.assertEqual(cfg.verify_steps[0].run, "python3 -m unittest discover -s tests")
            self.assertEqual(cfg.herdr_space, "sandbox-baton")
            self.assertEqual(cfg.worktrees, (root / "sandbox-baton-wt").resolve())
            self.assertEqual([e.path for e in load_projects(projects_path)], [repo.resolve()])
            self.assertTrue((root / "sandbox-baton-wt").is_dir())
            self.assertEqual(len(created_spaces), 1)
            self.assertEqual(created_spaces[0]["name"], "sandbox-baton")
            self.assertEqual(len(created_labels), 14)
            toml_before = (repo / "baton.toml").read_text(encoding="utf-8")
            self.assertIn("# [checks] 생략:", toml_before)
            self.assertNotIn("\n[checks]\n", toml_before)

            # 2nd run: idempotent
            out2 = io.StringIO()
            rc2 = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out2,
            )
            self.assertEqual(rc2, 0)
            text2 = out2.getvalue()
            self.assertIn("건너뜀: baton.toml이 이미 있습니다", text2)
            self.assertIn("건너뜀: baton 라벨 15개 모두 이미 있습니다", text2)
            self.assertIn("건너뜀: projects.toml에 이미 등록되어 있습니다", text2)
            self.assertIn("건너뜀: worktree 폴더가 이미 있습니다", text2)
            self.assertIn("건너뜀: Herdr space 'sandbox-baton'가 이미 있습니다", text2)
            self.assertNotIn("주의: 사람이 쓰는 것과 겹친다", text2)
            self.assertNotIn("주의: 커밋하지 않았다", text2)
            self.assertEqual(len(created_spaces), 1)
            self.assertEqual(len(created_labels), 14)
            self.assertEqual((repo / "baton.toml").read_text(encoding="utf-8"), toml_before)

    def test_pr_option_uses_temp_worktree_without_touching_dirty_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            bare = root / "origin.git"
            repo = root / "workrepo"
            projects_path = root / "projects.toml"
            agy_settings = root / "settings.json"
            agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(repo.resolve())]}), encoding="utf-8")

            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare), str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "README.md").write_text("# test\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_a.py").write_text("import unittest\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "remote", "set-url", "origin", "https://github.com/Soochol/workrepo.git"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            # Dirty feature branch in active checkout
            subprocess.run(["git", "checkout", "-b", "feat/wip"], cwd=repo, check=True, capture_output=True)
            (repo / "README.md").write_text("# dirty wip\n", encoding="utf-8")

            # Use real git against the local bare remote via url rewrite in git_runner
            def git_runner(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
                if cmd[:3] == ["git", "remote", "get-url"]:
                    return _git_real_runner(cmd, cwd)
                if cmd[:2] in (["git", "fetch"], ["git", "push"], ["git", "ls-remote"]):
                    # Temporarily point origin to bare repo? Instead use -c url.file://...insteadOf
                    injected = ["git", "-c", f"url.{bare}.insteadOf=https://github.com/Soochol/workrepo.git", *cmd[1:]]
                    return _git_real_runner(injected, cwd)
                return _git_real_runner(cmd, cwd)

            pr_created: list[dict[str, str]] = []

            def gh_hc_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/workrepo",
                                "defaultBranchRef": {"name": "main"},
                                "visibility": "PRIVATE",
                            }
                        ),
                    )
                if cmd[:2] == ["gh", "api"]:
                    return FakeResult(1, "", "HTTP 404 Not Found")
                if cmd[:3] == ["gh", "pr", "list"]:
                    if pr_created:
                        return FakeResult(
                            0,
                            json.dumps(
                                [
                                    {
                                        "number": 7,
                                        "url": "https://github.com/Soochol/workrepo/pull/7",
                                        "state": "OPEN",
                                        "headRefName": "baton/setup",
                                        "headRefOid": "abc123",
                                        "baseRefName": "main",
                                        "title": "chore: add baton.toml",
                                    }
                                ]
                            ),
                        )
                    return FakeResult(0, "[]")
                if cmd[:3] == ["gh", "pr", "create"]:
                    body_idx = cmd.index("--body") + 1
                    head_idx = cmd.index("--head") + 1
                    base_idx = cmd.index("--base") + 1
                    pr_created.append({"head": cmd[head_idx], "base": cmd[base_idx], "body": cmd[body_idx]})
                    return FakeResult(0, "https://github.com/Soochol/workrepo/pull/7\n")
                if cmd[:3] == ["gh", "pr", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 7,
                                "url": "https://github.com/Soochol/workrepo/pull/7",
                                "state": "OPEN",
                                "headRefName": "baton/setup",
                                "headRefOid": "abc123",
                                "baseRefName": "main",
                                "title": "chore: add baton.toml",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": n} for n, _, _ in BATON_LABELS]))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "workrepo-baton", "tabs": []}]}))
                if cmd[:3] == ["hc", "ls", "--json"]:
                    return FakeResult(0, "[]")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/workrepo"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            out = io.StringIO()
            rc = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertIn("만듦: baton.toml PR 생성 (https://github.com/Soochol/workrepo/pull/7)", out.getvalue())
            self.assertNotIn("주의: 커밋하지 않았다", out.getvalue())
            self.assertEqual(len(pr_created), 1)
            self.assertEqual(pr_created[0]["head"], "baton/setup")
            self.assertEqual(pr_created[0]["base"], "main")
            self.assertIn("baton 설정 파일을 더한다", pr_created[0]["body"])
            self.assertIn('worktrees = "../workrepo-baton-wt"', pr_created[0]["body"])
            self.assertIn('herdr_space = "workrepo-baton"', pr_created[0]["body"])

            # Main checkout stayed on feat/wip with its dirty edit intact and no baton.toml added
            cur_branch = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout.strip()
            self.assertEqual(cur_branch, "feat/wip")
            self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), "# dirty wip\n")
            self.assertFalse((repo / "baton.toml").exists())

            # Pushed branch in bare remote contains baton.toml
            show_toml = subprocess.run(
                ["git", "show", "baton/setup:baton.toml"], cwd=bare, check=True, text=True, capture_output=True
            ).stdout
            self.assertIn("python3 -m unittest discover -s tests", show_toml)
            self.assertIn('worktrees = "../workrepo-baton-wt"', show_toml)
            self.assertIn('herdr_space = "workrepo-baton"', show_toml)

            # Re-running with --pr skips when PR is already open
            out2 = io.StringIO()
            rc2 = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out2,
            )
            self.assertEqual(rc2, 0)
            self.assertIn("건너뜀: 이미 있다(https://github.com/Soochol/workrepo/pull/7)", out2.getvalue())
            self.assertEqual(len(pr_created), 1)

    def test_existing_baton_toml_warns_when_space_or_worktrees_overlap_with_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            repo = root / "myrepo"
            repo.mkdir()
            original_toml = (
                '[checks]\nrequired = ["ci-ok"]\n\n'
                '[workspace]\nworktrees = "../myrepo-wt"\nherdr_space = "myrepo"\n'
            )
            (repo / "baton.toml").write_text(original_toml, encoding="utf-8")
            wt_dir = root / "myrepo-wt"
            (wt_dir / "issue-12").mkdir(parents=True)
            (wt_dir / "e2e-main").mkdir()
            (wt_dir / "_scratch").mkdir()

            projects_path = root / "projects.toml"
            agy_settings = root / "settings.json"
            agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(repo.resolve())]}), encoding="utf-8")

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["git", "rev-parse", "--show-toplevel"]:
                    return FakeResult(0, str(repo), "")
                if cmd == ["git", "remote", "get-url", "origin"]:
                    return FakeResult(0, "https://github.com/Soochol/myrepo.git", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/myrepo",
                                "defaultBranchRef": {"name": "main"},
                                "visibility": "PRIVATE",
                            }
                        ),
                    )
                if cmd[:2] == ["gh", "api"]:
                    return FakeResult(1, "", "HTTP 404 Not Found")
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": name} for name, _, _ in BATON_LABELS]))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "spaces": [
                                    {
                                        "id": "sp1",
                                        "name": "myrepo",
                                        "tabs": [
                                            {
                                                "id": "tb-lead",
                                                "name": "#12 Fix",
                                                "terminals": [{"terminal": "t-lead"}],
                                            },
                                            {
                                                "id": "tb-human",
                                                "name": "1",
                                                "terminals": [{"terminal": "t-human"}],
                                            },
                                        ],
                                    }
                                ]
                            }
                        ),
                    )
                if cmd[:3] == ["hc", "ls", "--json"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "terminals": [
                                    {
                                        "address": "t-lead",
                                        "state": "live",
                                        "status": "working",
                                    }
                                ]
                            }
                        ),
                    )
                if cmd == ["hc", "get", "--json", "t-lead"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "address": "t-lead",
                                "state": "live",
                                "status": {"state": "working"},
                                "labels": {"harness.role": "lead", "harness.ticket": "Soochol/myrepo#12"},
                            }
                        ),
                    )
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/myrepo"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            out = io.StringIO()
            rc = run_init(
                str(repo),
                dry_run=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertEqual((repo / "baton.toml").read_text(encoding="utf-8"), original_toml)
            text = out.getvalue()
            self.assertIn("건너뜀: baton.toml이 이미 있습니다", text)
            self.assertIn("주의: 사람이 쓰는 것과 겹친다 (worktree 폴더", text)
            self.assertIn("_scratch, e2e-main", text)
            self.assertNotIn("issue-12", text)
            self.assertIn("주의: 사람이 쓰는 것과 겹친다 (Herdr space 'myrepo'에 baton 탭이 아닌 탭 1개)", text)

    def test_existing_baton_toml_no_overlap_warning_when_only_baton_items_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            repo = root / "myrepo"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[workspace]\nworktrees = "../myrepo-baton-wt"\nherdr_space = "myrepo-baton"\n',
                encoding="utf-8",
            )
            wt_dir = root / "myrepo-baton-wt"
            (wt_dir / "issue-1").mkdir(parents=True)
            (wt_dir / "issue-42").mkdir(parents=True)
            (wt_dir / ".keep").write_text("", encoding="utf-8")

            projects_path = root / "projects.toml"
            agy_settings = root / "settings.json"
            agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(repo.resolve())]}), encoding="utf-8")

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["git", "rev-parse", "--show-toplevel"]:
                    return FakeResult(0, str(repo), "")
                if cmd == ["git", "remote", "get-url", "origin"]:
                    return FakeResult(0, "https://github.com/Soochol/myrepo.git", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/myrepo",
                                "defaultBranchRef": {"name": "main"},
                                "visibility": "PRIVATE",
                            }
                        ),
                    )
                if cmd[:2] == ["gh", "api"]:
                    return FakeResult(1, "", "HTTP 404 Not Found")
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": name} for name, _, _ in BATON_LABELS]))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "spaces": [
                                    {
                                        "id": "sp1",
                                        "name": "myrepo-baton",
                                        "tabs": [
                                            {
                                                "id": "tb-lead",
                                                "name": "#42 Fix",
                                                "terminals": [{"terminal": "t-lead"}],
                                            }
                                        ],
                                    }
                                ]
                            }
                        ),
                    )
                if cmd[:3] == ["hc", "ls", "--json"]:
                    return FakeResult(
                        0,
                        json.dumps({"terminals": [{"address": "t-lead", "state": "live", "status": "working"}]}),
                    )
                if cmd == ["hc", "get", "--json", "t-lead"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "address": "t-lead",
                                "state": "live",
                                "status": {"state": "working"},
                                "labels": {"harness.role": "lead", "harness.ticket": "Soochol/myrepo#42"},
                            }
                        ),
                    )
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/myrepo"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            out = io.StringIO()
            rc = run_init(
                str(repo),
                dry_run=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertNotIn("주의: 사람이 쓰는 것과 겹친다", out.getvalue())

    def test_cli_init_help_runs(self) -> None:
        buf = io.StringIO()
        with unittest.mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as ctx:
                cli_main(["init", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("baton init", buf.getvalue())

    def test_h1_pr_skips_existing_local_or_remote_setup_branch_without_touching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            bare = root / "origin.git"
            repo = root / "workrepo"
            projects_path = root / "projects.toml"
            agy_settings = root / "settings.json"
            agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(repo.resolve())]}), encoding="utf-8")

            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare), str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "README.md").write_text("# test\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)

            # Create local baton/setup branch with an unpushed commit and return to main
            subprocess.run(["git", "checkout", "-b", "baton/setup"], cwd=repo, check=True, capture_output=True)
            (repo / "LOCAL_KEEP.txt").write_text("keep me\n", encoding="utf-8")
            subprocess.run(["git", "add", "LOCAL_KEEP.txt"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "local wip"], cwd=repo, check=True, capture_output=True)
            local_setup_sha = subprocess.run(
                ["git", "rev-parse", "refs/heads/baton/setup"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout.strip()
            subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)

            subprocess.run(
                ["git", "remote", "set-url", "origin", "https://github.com/Soochol/workrepo.git"],
                cwd=repo,
                check=True,
                capture_output=True,
            )

            def git_runner(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
                if cmd[:2] in (["git", "fetch"], ["git", "push"], ["git", "ls-remote"]):
                    injected = ["git", "-c", f"url.{bare}.insteadOf=https://github.com/Soochol/workrepo.git", *cmd[1:]]
                    return _git_real_runner(injected, cwd)
                return _git_real_runner(cmd, cwd)

            pr_create_calls: list[list[str]] = []

            def gh_hc_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/workrepo",
                                "defaultBranchRef": {"name": "main"},
                                "visibility": "PRIVATE",
                            }
                        ),
                    )
                if cmd[:2] == ["gh", "api"]:
                    return FakeResult(1, "", "HTTP 404 Not Found")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return FakeResult(0, "[]")
                if cmd[:3] == ["gh", "pr", "create"]:
                    pr_create_calls.append(cmd)
                    return FakeResult(1, "", "should not be called")
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": n} for n, _, _ in BATON_LABELS]))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "workrepo-baton", "tabs": []}]}))
                if cmd[:3] == ["hc", "ls", "--json"]:
                    return FakeResult(0, "[]")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/workrepo"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            # Case 1: existing un-checked-out local baton/setup branch is skipped and preserved
            out1 = io.StringIO()
            rc1 = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out1,
            )
            self.assertEqual(rc1, 0)
            self.assertIn("건너뜀: 이미 있다(로컬 브랜치 baton/setup)", out1.getvalue())
            self.assertEqual(pr_create_calls, [])
            self.assertFalse((repo / "baton.toml").exists())
            after_sha = subprocess.run(
                ["git", "rev-parse", "refs/heads/baton/setup"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout.strip()
            self.assertEqual(after_sha, local_setup_sha)

            # Case 2: currently checked out baton/setup branch is also skipped cleanly
            subprocess.run(["git", "checkout", "baton/setup"], cwd=repo, check=True, capture_output=True)
            out2 = io.StringIO()
            rc2 = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out2,
            )
            self.assertEqual(rc2, 0)
            self.assertIn("건너뜀: 이미 있다(로컬 브랜치 baton/setup)", out2.getvalue())

            # Case 3: push local baton/setup to bare, delete local branch -> remote baton/setup exists -> skipped
            subprocess.run(
                ["git", "push", str(bare), "baton/setup:refs/heads/baton/setup"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "branch", "-D", "baton/setup"], cwd=repo, check=True, capture_output=True)
            out3 = io.StringIO()
            rc3 = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out3,
            )
            self.assertEqual(rc3, 0)
            self.assertIn("건너뜀: 이미 있다(원격 브랜치 origin/baton/setup)", out3.getvalue())
            self.assertEqual(pr_create_calls, [])
            remote_sha = subprocess.run(
                ["git", "rev-parse", "refs/heads/baton/setup"], cwd=bare, check=True, text=True, capture_output=True
            ).stdout.strip()
            self.assertEqual(remote_sha, local_setup_sha)

    def test_m1_protection_403_always_warns_regardless_of_rules_response(self) -> None:
        for rules_resp, expect_checks in [
            (FakeResult(0, "[]"), False),
            (
                FakeResult(
                    0,
                    json.dumps(
                        [
                            {
                                "type": "required_status_checks",
                                "parameters": {"required_status_checks": [{"context": "ci-ok"}]},
                            }
                        ]
                    ),
                ),
                True,
            ),
        ]:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models_path = self._write_models_toml(root / "models.toml")
                repo = root / "myrepo"
                repo.mkdir()
                projects_path = root / "projects.toml"
                agy_settings = root / "settings.json"
                agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(repo.resolve())]}), encoding="utf-8")

                def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                    if cmd == ["gh", "auth", "status"]:
                        return FakeResult(0, "ok", "")
                    if cmd == ["git", "rev-parse", "--show-toplevel"]:
                        return FakeResult(0, str(repo), "")
                    if cmd == ["git", "remote", "get-url", "origin"]:
                        return FakeResult(0, "https://github.com/Soochol/myrepo.git", "")
                    if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                        return FakeResult(
                            0,
                            json.dumps(
                                {
                                    "nameWithOwner": "Soochol/myrepo",
                                    "defaultBranchRef": {"name": "main"},
                                    "visibility": "PUBLIC",
                                }
                            ),
                        )
                    if cmd == ["gh", "api", "repos/Soochol/myrepo/branches/main/protection"]:
                        return FakeResult(
                            1,
                            json.dumps({"message": "Must have admin rights to Repository.", "status": "403"}),
                            "gh: Must have admin rights to Repository. (HTTP 403)",
                        )
                    if cmd == ["gh", "api", "repos/Soochol/myrepo/rules/branches/main"]:
                        return rules_resp
                    if cmd[:3] == ["gh", "label", "list"]:
                        return FakeResult(0, json.dumps([{"name": n} for n, _, _ in BATON_LABELS]))
                    if cmd[:2] == ["herdr-app", "ls"]:
                        return FakeResult(0, json.dumps({"spaces": []}))
                    if cmd[:3] == ["hc", "ls", "--json"]:
                        return FakeResult(0, "[]")
                    if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                        return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/myrepo"}))
                    if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                        return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                    if cmd[:3] == ["gh", "issue", "list"]:
                        return FakeResult(0, "[]")
                    return FakeResult(1, "", f"unexpected: {cmd}")

                out = io.StringIO()
                err = io.StringIO()
                rc = run_init(
                    str(repo),
                    dry_run=True,
                    models_path=models_path,
                    projects_path=projects_path,
                    agy_settings_path=agy_settings,
                    gh=GitHubClient(runner=runner),
                    git=GitClient(runner=runner),
                    hc=HcClient(runner=runner),
                    which_fn=lambda name: f"/usr/bin/{name}",
                    out=out,
                    err=err,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(err.getvalue(), "")
                text = out.getvalue()
                self.assertIn("주의: 브랜치 보호를 읽을 권한이 없다", text)
                if expect_checks:
                    self.assertIn("확인: 필수 검사 1개 발견 (ci-ok)", text)
                else:
                    self.assertIn("확인: 필수 검사 없음 (GitHub API 권한 제한(403", text)
                    self.assertNotIn("설정되어 있지 않음", text)

    def test_m2_excludes_worker_tabs_and_space_new_empty_first_tab(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            repo = root / "myrepo"
            repo.mkdir()
            (repo / "baton.toml").write_text(
                '[workspace]\nworktrees = "../myrepo-baton-wt"\nherdr_space = "myrepo-baton"\n',
                encoding="utf-8",
            )
            projects_path = root / "projects.toml"
            agy_settings = root / "settings.json"
            agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(repo.resolve())]}), encoding="utf-8")

            space_tabs: list[dict[str, object]] = [
                {"id": "tb-init", "name": "1", "app": None, "terminals": [{"terminal": "t-shell", "app": None}]},
                {"id": "tb-lead", "name": "#5 Fix", "terminals": [{"terminal": "t-lead"}]},
                {"id": "tb-impl", "name": "#5 구현", "terminals": [{"terminal": "t-impl"}]},
                {"id": "tb-rev", "name": "#5 리뷰", "terminals": [{"terminal": "t-rev"}]},
            ]

            def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["git", "rev-parse", "--show-toplevel"]:
                    return FakeResult(0, str(repo), "")
                if cmd == ["git", "remote", "get-url", "origin"]:
                    return FakeResult(0, "https://github.com/Soochol/myrepo.git", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/myrepo",
                                "defaultBranchRef": {"name": "main"},
                                "visibility": "PRIVATE",
                            }
                        ),
                    )
                if cmd[:2] == ["gh", "api"]:
                    return FakeResult(1, "", "HTTP 404 Not Found")
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": n} for n, _, _ in BATON_LABELS]))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(
                        0,
                        json.dumps({"spaces": [{"id": "sp1", "name": "myrepo-baton", "tabs": space_tabs}]}),
                    )
                if cmd[:3] == ["hc", "ls", "--json"]:
                    if any("harness.role=lead" in tok for tok in cmd):
                        return FakeResult(
                            0, json.dumps({"terminals": [{"address": "t-lead", "state": "live", "status": "working"}]})
                        )
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "terminals": [
                                    {"address": "t-lead", "state": "live", "status": "working"},
                                    {"address": "t-impl", "state": "live", "status": "working"},
                                    {"address": "t-rev", "state": "live", "status": "working"},
                                ]
                            }
                        ),
                    )
                if cmd == ["hc", "get", "--json", "t-lead"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "address": "t-lead",
                                "state": "live",
                                "labels": {"harness.role": "lead", "harness.ticket": "Soochol/myrepo#5"},
                            }
                        ),
                    )
                if cmd == ["hc", "get", "--json", "t-impl"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "address": "t-impl",
                                "state": "live",
                                "labels": {"harness.role": "implementer", "harness.ticket": "Soochol/myrepo#5"},
                            }
                        ),
                    )
                if cmd == ["hc", "get", "--json", "t-rev"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "address": "t-rev",
                                "state": "live",
                                "labels": {"harness.role": "reviewer", "harness.ticket": "Soochol/myrepo#5"},
                            }
                        ),
                    )
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/myrepo"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            out1 = io.StringIO()
            rc1 = run_init(
                str(repo),
                dry_run=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out1,
            )
            self.assertEqual(rc1, 0)
            self.assertNotIn("주의: 사람이 쓰는 것과 겹친다", out1.getvalue())

            # Adding an actual human tab warns only for that 1 tab
            space_tabs.append({"id": "tb-human", "name": "2", "app": "claude", "terminals": [{"terminal": "t-user"}]})
            out2 = io.StringIO()
            rc2 = run_init(
                str(repo),
                dry_run=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=runner),
                git=GitClient(runner=runner),
                hc=HcClient(runner=runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out2,
            )
            self.assertEqual(rc2, 0)
            self.assertIn("주의: 사람이 쓰는 것과 겹친다 (Herdr space 'myrepo-baton'에 baton 탭이 아닌 탭 1개)", out2.getvalue())

    def test_m3_single_branch_non_main_default_fetch_and_failure_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = self._write_models_toml(root / "models.toml")
            bare = root / "origin.git"
            seed = root / "seed"
            repo = root / "clone"
            projects_path = root / "projects.toml"
            agy_settings = root / "settings.json"
            agy_settings.write_text(json.dumps({"trustedWorkspaces": [str(repo.resolve())]}), encoding="utf-8")

            subprocess.run(["git", "init", "--bare", "-b", "develop", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=seed, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=seed, check=True)
            (seed / "README.md").write_text("# dev\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "develop"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "feature/other"], cwd=seed, check=True, capture_output=True)
            (seed / "other.txt").write_text("x\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "other"], cwd=seed, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "feature/other"], cwd=seed, check=True, capture_output=True)

            # Single-branch clone of feature/other (origin/develop is absent initially)
            subprocess.run(
                ["git", "clone", "--single-branch", "--branch", "feature/other", str(bare), str(repo)],
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(
                ["git", "remote", "set-url", "origin", "https://github.com/Soochol/workrepo.git"],
                cwd=repo,
                check=True,
                capture_output=True,
            )

            fetch_cmds: list[list[str]] = []
            fail_mode: dict[str, str | None] = {"mode": None}

            def git_runner(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
                if cmd[:2] == ["git", "fetch"]:
                    fetch_cmds.append(cmd)
                    if fail_mode["mode"] == "fetch":
                        return subprocess.CompletedProcess(cmd, 128, "", "fatal: couldn't find remote ref")
                if cmd[:2] == ["git", "push"] and fail_mode["mode"] == "push":
                    return subprocess.CompletedProcess(cmd, 1, "", "fatal: remote rejected")
                if cmd[:2] in (["git", "fetch"], ["git", "push"], ["git", "ls-remote"]):
                    injected = ["git", "-c", f"url.{bare}.insteadOf=https://github.com/Soochol/workrepo.git", *cmd[1:]]
                    return _git_real_runner(injected, cwd)
                return _git_real_runner(cmd, cwd)

            def gh_hc_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
                if cmd == ["gh", "auth", "status"]:
                    return FakeResult(0, "ok", "")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "nameWithOwner": "Soochol/workrepo",
                                "defaultBranchRef": {"name": "develop"},
                                "visibility": "PRIVATE",
                            }
                        ),
                    )
                if cmd[:2] == ["gh", "api"]:
                    return FakeResult(1, "", "HTTP 404 Not Found")
                if cmd[:3] == ["gh", "pr", "list"]:
                    if fail_mode["mode"] == "pr_list":
                        return FakeResult(1, "", "gh: HTTP 502 Bad Gateway")
                    return FakeResult(0, "[]")
                if cmd[:3] == ["gh", "pr", "create"]:
                    if fail_mode["mode"] == "pr_create":
                        return FakeResult(1, "", "gh: pull request create failed")
                    return FakeResult(0, "https://github.com/Soochol/workrepo/pull/9\n")
                if cmd[:3] == ["gh", "pr", "view"]:
                    return FakeResult(
                        0,
                        json.dumps(
                            {
                                "number": 9,
                                "url": "https://github.com/Soochol/workrepo/pull/9",
                                "state": "OPEN",
                                "headRefName": "baton/setup",
                                "headRefOid": "abc",
                                "baseRefName": "develop",
                                "title": "chore: add baton.toml",
                            }
                        ),
                    )
                if cmd[:3] == ["gh", "label", "list"]:
                    return FakeResult(0, json.dumps([{"name": n} for n, _, _ in BATON_LABELS]))
                if cmd[:2] == ["herdr-app", "ls"]:
                    return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": "workrepo-baton", "tabs": []}]}))
                if cmd[:3] == ["hc", "ls", "--json"]:
                    return FakeResult(0, "[]")
                if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                    return FakeResult(0, json.dumps({"nameWithOwner": "Soochol/workrepo"}))
                if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                    return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return FakeResult(0, "[]")
                return FakeResult(1, "", f"unexpected: {cmd}")

            # 1) gh pr list failure is caught cleanly
            fail_mode["mode"] = "pr_list"
            out_pr_list = io.StringIO()
            rc_pr_list = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out_pr_list,
            )
            self.assertEqual(rc_pr_list, 1)
            self.assertIn("실패: 열린 PR 확인", out_pr_list.getvalue())

            # 2) git fetch failure is caught cleanly
            fail_mode["mode"] = "fetch"
            out_fetch = io.StringIO()
            rc_fetch = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out_fetch,
            )
            self.assertEqual(rc_fetch, 1)
            self.assertIn("실패: 기본 브랜치 fetch", out_fetch.getvalue())
            self.assertIn(["git", "fetch", "origin", "refs/heads/develop:refs/remotes/origin/develop"], fetch_cmds)

            # 3) git push failure is caught and cleans up temp worktree without creating local baton/setup
            fail_mode["mode"] = "push"
            out_push = io.StringIO()
            rc_push = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out_push,
            )
            self.assertEqual(rc_push, 1)
            self.assertIn("실패: 브랜치 push", out_push.getvalue())
            wt_list = subprocess.run(
                ["git", "worktree", "list", "--porcelain"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout
            self.assertEqual(wt_list.count("worktree "), 1)
            local_branches = subprocess.run(
                ["git", "branch", "--list", "baton/setup"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout.strip()
            self.assertEqual(local_branches, "")

            # 4) Succeeds on single-branch clone against develop
            fail_mode["mode"] = None
            out_ok = io.StringIO()
            rc_ok = run_init(
                str(repo),
                pr=True,
                models_path=models_path,
                projects_path=projects_path,
                agy_settings_path=agy_settings,
                gh=GitHubClient(runner=gh_hc_runner),
                git=GitClient(runner=git_runner),
                hc=HcClient(runner=gh_hc_runner),
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out_ok,
            )
            self.assertEqual(rc_ok, 0)
            self.assertIn("만듦: baton.toml PR 생성 (https://github.com/Soochol/workrepo/pull/9)", out_ok.getvalue())
            wt_list_after = subprocess.run(
                ["git", "worktree", "list", "--porcelain"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout
            self.assertEqual(wt_list_after.count("worktree "), 1)

    def test_l2_lead_has_no_unused_stage_timeouts_import(self) -> None:
        import baton.lead as lead_mod

        self.assertFalse(hasattr(lead_mod, "STAGE_TIMEOUTS_SECONDS"))

    def _setup_minimal_repo_for_trust_test(self, root: Path, name: str = "trustrepo") -> tuple[Path, Path, Path, GitHubClient, GitClient, HcClient]:
        models_path = self._write_models_toml(root / "models.toml")
        repo = root / name
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "baton.toml").write_text(
            f'[workspace]\nworktrees = "../{name}-wt"\nherdr_space = "{name}-baton"\n',
            encoding="utf-8",
        )
        (root / f"{name}-wt").mkdir(exist_ok=True)
        projects_path = root / "projects.toml"

        def runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd == ["gh", "auth", "status"]:
                return FakeResult(0, "ok", "")
            if cmd == ["git", "rev-parse", "--show-toplevel"]:
                return FakeResult(0, str(repo), "")
            if cmd == ["git", "remote", "get-url", "origin"]:
                return FakeResult(0, f"https://github.com/Soochol/{name}.git", "")
            if cmd == ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"]:
                return FakeResult(
                    0,
                    json.dumps(
                        {
                            "nameWithOwner": f"Soochol/{name}",
                            "defaultBranchRef": {"name": "main"},
                            "visibility": "PRIVATE",
                        }
                    ),
                )
            if cmd[:2] == ["gh", "api"]:
                return FakeResult(1, "", "HTTP 404 Not Found")
            if cmd[:3] == ["gh", "label", "list"]:
                return FakeResult(0, json.dumps([{"name": lbl} for lbl, _, _ in BATON_LABELS]))
            if cmd[:2] == ["herdr-app", "ls"]:
                return FakeResult(0, json.dumps({"spaces": [{"id": "sp1", "name": f"{name}-baton", "tabs": []}]}))
            if cmd[:3] == ["hc", "ls", "--json"]:
                return FakeResult(0, "[]")
            if cmd == ["gh", "repo", "view", "--json", "nameWithOwner"]:
                return FakeResult(0, json.dumps({"nameWithOwner": f"Soochol/{name}"}))
            if cmd[:3] == ["gh", "repo", "view"] and "owner" in cmd:
                return FakeResult(0, json.dumps({"owner": {"login": "Soochol"}}))
            if cmd[:3] == ["gh", "issue", "list"]:
                return FakeResult(0, "[]")
            return FakeResult(1, "", f"unexpected: {cmd}")

        return (
            repo,
            models_path,
            projects_path,
            GitHubClient(runner=runner),
            GitClient(runner=runner),
            HcClient(runner=runner),
        )

    def test_trust_missing_files_do_not_create_and_guide_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, models_path, projects_path, gh, git, hc = self._setup_minimal_repo_for_trust_test(root)
            claude_path = self.fake_home / ".claude.json"
            agy_path = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"

            out = io.StringIO()
            rc = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out,
            )
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("주의: Claude 설정 파일을 찾지 못했습니다", text)
            self.assertIn("탭에서 한 번 승인하세요", text)
            self.assertIn("주의: agy 신뢰 폴더 목록을 찾지 못했습니다", text)
            self.assertFalse(claude_path.exists())
            self.assertFalse(agy_path.exists())

    def test_trust_broken_json_and_wrong_schema_preserve_original_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, models_path, projects_path, gh, git, hc = self._setup_minimal_repo_for_trust_test(root)
            claude_path = self.fake_home / ".claude.json"
            agy_path = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
            agy_path.parent.mkdir(parents=True, exist_ok=True)

            broken_claude = "{broken json"
            broken_agy = "[not closed"
            claude_path.write_text(broken_claude, encoding="utf-8")
            agy_path.write_text(broken_agy, encoding="utf-8")

            out1 = io.StringIO()
            rc1 = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out1,
            )
            self.assertEqual(rc1, 0)
            self.assertIn("탭에서 한 번 승인하세요", out1.getvalue())
            self.assertIn("주의: agy 설정 파일을 읽지 못했습니다", out1.getvalue())
            self.assertEqual(claude_path.read_text(encoding="utf-8"), broken_claude)
            self.assertEqual(agy_path.read_text(encoding="utf-8"), broken_agy)

            wrong_claude = json.dumps({"numStartups": 3, "projects": ["bad"]})
            wrong_agy = json.dumps({"model": "gemini", "trustedWorkspaces": {"bad": True}})
            claude_path.write_text(wrong_claude, encoding="utf-8")
            agy_path.write_text(wrong_agy, encoding="utf-8")

            out2 = io.StringIO()
            rc2 = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out2,
            )
            self.assertEqual(rc2, 0)
            self.assertIn("주의: Claude 설정 파일 형식이 예상과 다릅니다", out2.getvalue())
            self.assertIn("탭에서 한 번 승인하세요", out2.getvalue())
            self.assertIn("주의: agy 신뢰 폴더 목록(trustedWorkspaces)을 찾지 못했습니다", out2.getvalue())
            self.assertEqual(claude_path.read_text(encoding="utf-8"), wrong_claude)
            self.assertEqual(agy_path.read_text(encoding="utf-8"), wrong_agy)

            invalid_utf8 = b"\xff\xfe\x00\x80"
            claude_path.write_bytes(invalid_utf8)
            agy_path.write_bytes(invalid_utf8)

            out3 = io.StringIO()
            rc3 = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out3,
            )
            self.assertEqual(rc3, 0)
            self.assertIn("주의: Claude 설정 파일을 읽지 못했습니다", out3.getvalue())
            self.assertIn("탭에서 한 번 승인하세요", out3.getvalue())
            self.assertIn("주의: agy 설정 파일을 읽지 못했습니다", out3.getvalue())
            self.assertEqual(claude_path.read_bytes(), invalid_utf8)
            self.assertEqual(agy_path.read_bytes(), invalid_utf8)

    def test_trust_registers_atomically_preserves_other_keys_and_reports_already_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, models_path, projects_path, gh, git, hc = self._setup_minimal_repo_for_trust_test(root)
            resolved_repo = str(repo.resolve())
            claude_path = self.fake_home / ".claude.json"
            agy_path = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
            agy_path.parent.mkdir(parents=True, exist_ok=True)

            claude_path.write_text(
                json.dumps(
                    {
                        "numStartups": 42,
                        "oauthAccount": {"email": "dev@example.com"},
                        "projects": {
                            "/other/repo": {"hasTrustDialogAccepted": False, "allowedTools": ["Read"]},
                            resolved_repo: {
                                "hasTrustDialogAccepted": False,
                                "allowedTools": ["Bash"],
                                "mcpServers": {"local": {"command": "echo"}},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(claude_path, 0o600)
            agy_path.write_text(
                json.dumps(
                    {
                        "model": "gemini-4-hydrogen-high",
                        "allowNonWorkspaceAccess": False,
                        "trustedWorkspaces": ["/other/repo"],
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(agy_path, 0o600)

            out1 = io.StringIO()
            rc1 = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out1,
            )
            self.assertEqual(rc1, 0)
            text1 = out1.getvalue()
            self.assertIn(f"만듦: Claude 신뢰 폴더 등록 ({resolved_repo})", text1)
            self.assertIn(f"만듦: agy 신뢰 폴더 등록 ({resolved_repo})", text1)

            claude_after = json.loads(claude_path.read_text(encoding="utf-8"))
            self.assertEqual(claude_after["numStartups"], 42)
            self.assertEqual(claude_after["oauthAccount"], {"email": "dev@example.com"})
            self.assertEqual(
                claude_after["projects"]["/other/repo"],
                {"hasTrustDialogAccepted": False, "allowedTools": ["Read"]},
            )
            self.assertEqual(
                claude_after["projects"][resolved_repo],
                {
                    "hasTrustDialogAccepted": True,
                    "allowedTools": ["Bash"],
                    "mcpServers": {"local": {"command": "echo"}},
                },
            )
            self.assertEqual(claude_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual([p.name for p in self.fake_home.glob("*.tmp.*")], [])

            agy_after = json.loads(agy_path.read_text(encoding="utf-8"))
            self.assertEqual(agy_after["model"], "gemini-4-hydrogen-high")
            self.assertIs(agy_after["allowNonWorkspaceAccess"], False)
            self.assertEqual(agy_after["trustedWorkspaces"], ["/other/repo", resolved_repo])
            self.assertEqual(agy_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual([p.name for p in agy_path.parent.glob("*.tmp.*")], [])

            # Re-run when already registered: reports "이미 신뢰됨" and leaves files untouched
            claude_raw_before = claude_path.read_bytes()
            agy_raw_before = agy_path.read_bytes()
            out2 = io.StringIO()
            rc2 = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out2,
            )
            self.assertEqual(rc2, 0)
            text2 = out2.getvalue()
            self.assertIn(f"확인: Claude 이미 신뢰됨 ({resolved_repo})", text2)
            self.assertIn(f"확인: agy 이미 신뢰됨 ({resolved_repo})", text2)
            self.assertEqual(claude_path.read_bytes(), claude_raw_before)
            self.assertEqual(agy_path.read_bytes(), agy_raw_before)

    def test_trust_dry_run_and_no_trust_do_not_modify_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, models_path, projects_path, gh, git, hc = self._setup_minimal_repo_for_trust_test(root)
            resolved_repo = str(repo.resolve())
            claude_path = self.fake_home / ".claude.json"
            agy_path = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
            agy_path.parent.mkdir(parents=True, exist_ok=True)

            claude_raw = json.dumps({"keep": 1, "projects": {}})
            agy_raw = json.dumps({"keep": 2, "trustedWorkspaces": []})
            claude_path.write_text(claude_raw, encoding="utf-8")
            agy_path.write_text(agy_raw, encoding="utf-8")

            # dry-run: prints planned actions, does not write
            out_dry = io.StringIO()
            rc_dry = run_init(
                str(repo),
                dry_run=True,
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out_dry,
            )
            self.assertEqual(rc_dry, 0)
            dry_text = out_dry.getvalue()
            self.assertIn(f"만듦: [dry-run] Claude 신뢰 폴더 등록 예정 ({resolved_repo} -> {claude_path})", dry_text)
            self.assertIn(f"만듦: [dry-run] agy 신뢰 폴더 등록 예정 ({resolved_repo} -> {agy_path})", dry_text)
            self.assertEqual(claude_path.read_text(encoding="utf-8"), claude_raw)
            self.assertEqual(agy_path.read_text(encoding="utf-8"), agy_raw)

            # --no-trust CLI flag and run_init(no_trust=True): skips registration completely
            parsed = build_parser().parse_args(["init", str(repo), "--no-trust"])
            self.assertTrue(parsed.no_trust)

            out_no_trust = io.StringIO()
            rc_no_trust = run_init(
                str(repo),
                no_trust=True,
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out_no_trust,
            )
            self.assertEqual(rc_no_trust, 0)
            self.assertIn("건너뜀: Claude·agy 신뢰 폴더 등록 생략 (--no-trust)", out_no_trust.getvalue())
            self.assertEqual(claude_path.read_text(encoding="utf-8"), claude_raw)
            self.assertEqual(agy_path.read_text(encoding="utf-8"), agy_raw)

            # Without --no-trust and new repo key absent from projects: creates entry while preserving keep keys
            out_apply = io.StringIO()
            rc_apply = run_init(
                str(repo),
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out_apply,
            )
            self.assertEqual(rc_apply, 0)
            self.assertEqual(
                json.loads(claude_path.read_text(encoding="utf-8")),
                {"keep": 1, "projects": {resolved_repo: {"hasTrustDialogAccepted": True}}},
            )
            self.assertEqual(
                json.loads(agy_path.read_text(encoding="utf-8")),
                {"keep": 2, "trustedWorkspaces": [resolved_repo]},
            )

            # dry-run when already registered reports "이미 신뢰됨"
            out_dry_done = io.StringIO()
            rc_dry_done = run_init(
                str(repo),
                dry_run=True,
                models_path=models_path,
                projects_path=projects_path,
                gh=gh,
                git=git,
                hc=hc,
                which_fn=lambda name: f"/usr/bin/{name}",
                out=out_dry_done,
            )
            self.assertEqual(rc_dry_done, 0)
            self.assertIn(f"확인: Claude 이미 신뢰됨 ({resolved_repo})", out_dry_done.getvalue())
            self.assertIn(f"확인: agy 이미 신뢰됨 ({resolved_repo})", out_dry_done.getvalue())

    def test_trust_reports_warning_when_reread_verification_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, models_path, projects_path, gh, git, hc = self._setup_minimal_repo_for_trust_test(root)
            claude_path = self.fake_home / ".claude.json"
            agy_path = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
            agy_path.parent.mkdir(parents=True, exist_ok=True)
            claude_path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
            agy_path.write_text(json.dumps({"trustedWorkspaces": []}), encoding="utf-8")

            with mock.patch("baton.init._atomic_write_json", return_value=None):
                out = io.StringIO()
                rc = run_init(
                    str(repo),
                    models_path=models_path,
                    projects_path=projects_path,
                    gh=gh,
                    git=git,
                    hc=hc,
                    which_fn=lambda name: f"/usr/bin/{name}",
                    out=out,
                )
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("주의: Claude 신뢰 폴더 등록 실패", text)
            self.assertIn("탭에서 한 번 승인하세요", text)
            self.assertIn("주의: agy 신뢰 폴더 등록 실패", text)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Sequence, TextIO

from baton.config import (
    ConfigError,
    ProjectEntry,
    RepoConfig,
    VerifyStep,
    add_project_entry,
    default_agy_settings_path,
    load_models_config,
    load_projects,
    load_repo_config,
    parse_repo_config_text,
    repr_toml_string,
    resolve_projects_path,
)
from baton.github import BATON_LABELS, ExternalCommandError, GitClient, GitHubClient
from baton.hc import HcClient
from baton.tick import run_tick

WhichFn = Callable[[str], str | None]

_GITHUB_HTTPS_RE = re.compile(r"^https?://(?:[^/@]+@)?github\.com[:/]+[^/\s]+/[^/\s]+(?:\.git)?/?$", re.IGNORECASE)
_GITHUB_SSH_RE = re.compile(r"^(?:ssh://)?git@github\.com[:/]+[^/\s]+/[^/\s]+(?:\.git)?/?$", re.IGNORECASE)
_IGNORED_SUBDIRS = {"node_modules", "target", "dist", "build", "__pycache__", ".venv", "venv"}
_BATON_WORKTREE_RE = re.compile(r"^issue-\d+$")


def _find_non_baton_worktree_dirs(worktrees_dir: Path) -> list[str]:
    try:
        children = sorted(worktrees_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    return [child.name for child in children if child.is_dir() and not _BATON_WORKTREE_RE.match(child.name)]


def _tab_terminal_ids(tab: dict[str, Any]) -> list[str]:
    terms = tab.get("terminals")
    if not isinstance(terms, list):
        return []
    ids: list[str] = []
    for term in terms:
        if isinstance(term, dict):
            tid = str(term.get("terminal") or term.get("id") or term.get("address") or "")
        elif isinstance(term, str):
            tid = term
        else:
            tid = ""
        if tid:
            ids.append(tid)
    return ids


def _tab_has_baton_terminal(tab: dict[str, Any], baton_ids: set[str]) -> bool:
    return any(tid in baton_ids for tid in _tab_terminal_ids(tab))


def _is_empty_space_new_first_tab(index: int, tab: dict[str, Any]) -> bool:
    if index != 0:
        return False
    if str(tab.get("name") or "") != "1":
        return False
    if tab.get("app") is not None:
        return False
    terms = tab.get("terminals")
    if terms is None:
        return True
    if not isinstance(terms, list) or len(terms) > 1:
        return False
    for term in terms:
        if isinstance(term, dict) and term.get("app") is not None:
            return False
    return True


def _collect_baton_terminal_ids(hc: HcClient, tabs: Sequence[dict[str, Any]]) -> set[str]:
    tab_term_ids: set[str] = set()
    for tab in tabs:
        tab_term_ids.update(_tab_terminal_ids(tab))
    if not tab_term_ids:
        return set()
    try:
        terminals = hc.ls()
    except (ExternalCommandError, json.JSONDecodeError):
        return set()

    baton_ids: set[str] = set()
    for term in terminals:
        matched_ids = [cand for cand in (term.id, term.name) if cand and cand in tab_term_ids]
        if not matched_ids:
            continue
        if term.labels.get("harness.role"):
            baton_ids.update(matched_ids)
            continue
        if not term.labels:
            lookup_target = term.id or term.name
            if not lookup_target:
                continue
            try:
                detail = hc.get(lookup_target)
            except (ExternalCommandError, json.JSONDecodeError):
                detail = None
            if detail is not None and detail.labels.get("harness.role"):
                baton_ids.update(matched_ids)
    return baton_ids


def _format_error_reason(exc: Exception) -> str:
    if isinstance(exc, ExternalCommandError):
        detail = " ".join((exc.stderr or "").strip().splitlines())
        if detail:
            return detail
        return f"명령 실패 ({exc.returncode}): {' '.join(exc.cmd)}"
    return " ".join(str(exc).splitlines()) or type(exc).__name__


def is_github_url(url: str) -> bool:
    cleaned = url.strip()
    return bool(_GITHUB_HTTPS_RE.match(cleaned) or _GITHUB_SSH_RE.match(cleaned))


def _detect_node_pm(pkg_dir: Path, repo_root: Path) -> str:
    for base in (pkg_dir, repo_root):
        if (base / "pnpm-lock.yaml").is_file():
            return "pnpm"
        if (base / "yarn.lock").is_file():
            return "yarn"
        if (base / "package-lock.json").is_file():
            return "npm"
    return "npm"


def _node_test_command(pm: str, rel_dir: str | None) -> str:
    if rel_dir is None:
        return f"{pm} test"
    quoted = shlex.quote(rel_dir)
    if pm == "npm":
        return f"npm --prefix {quoted} test"
    if pm == "yarn":
        return f"yarn --cwd {quoted} test"
    return f"{pm} --dir {quoted} test"


def detect_verify_steps(repo_root: Path) -> list[VerifyStep]:
    steps: list[VerifyStep] = []

    if (repo_root / "Cargo.toml").is_file():
        steps.append(
            VerifyStep(
                run="cargo test --workspace",
                when=["**/*.rs", "**/Cargo.toml", "Cargo.lock"],
            )
        )

    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        tests_dir = repo_root / "tests"
        if tests_dir.is_dir() and any(tests_dir.rglob("test_*.py")):
            steps.append(
                VerifyStep(
                    run="python3 -m unittest discover -s tests",
                    when=["**/*.py"],
                )
            )
    else:
        try:
            pyproject_text = pyproject.read_text(encoding="utf-8")
        except OSError:
            pyproject_text = ""
        if "pytest" in pyproject_text.lower():
            steps.append(
                VerifyStep(
                    run="python3 -m pytest -q",
                    when=["**/*.py"],
                )
            )

    candidate_dirs: list[Path] = [repo_root]
    try:
        subdirs = sorted(
            (
                child
                for child in repo_root.iterdir()
                if child.is_dir() and not child.name.startswith(".") and child.name not in _IGNORED_SUBDIRS
            ),
            key=lambda p: p.name,
        )
    except OSError:
        subdirs = []
    candidate_dirs.extend(subdirs)

    for pkg_dir in candidate_dirs:
        pkg_json = pkg_dir / "package.json"
        if not pkg_json.is_file():
            continue
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        scripts = data.get("scripts")
        if not isinstance(scripts, dict):
            continue
        test_script = scripts.get("test")
        if not isinstance(test_script, str) or not test_script.strip():
            continue

        pm = _detect_node_pm(pkg_dir, repo_root)
        if pkg_dir == repo_root:
            steps.append(VerifyStep(run=_node_test_command(pm, None), when=[]))
        else:
            rel_name = pkg_dir.name
            steps.append(VerifyStep(run=_node_test_command(pm, rel_name), when=[f"{rel_name}/**"]))

    return steps


def render_baton_toml(
    repo_name: str,
    verify_steps: Sequence[VerifyStep],
    required_checks: Sequence[str],
    checks_reason: str,
) -> str:
    lines: list[str] = ["# 자동 추측이다. 검토하고 고친다.", ""]

    if verify_steps:
        for step in verify_steps:
            lines.append("[[verify.step]]")
            lines.append(f"run = {repr_toml_string(step.run)}")
            if step.when:
                when_items = ", ".join(repr_toml_string(w) for w in step.when)
                lines.append(f"when = [{when_items}]")
            lines.append("")
    else:
        lines.append("# [[verify.step]]")
        lines.append('# run = "echo verify"')
        lines.append("")

    if required_checks:
        req_items = ", ".join(repr_toml_string(c) for c in required_checks)
        lines.append("[checks]")
        lines.append(f"required = [{req_items}]")
        lines.append("timeout_minutes = 30")
        lines.append("")
    else:
        lines.append(f"# [checks] 생략: {checks_reason}")
        lines.append("")

    lines.append("[workspace]")
    lines.append(f"worktrees = {repr_toml_string(f'../{repo_name}-baton-wt')}")
    lines.append(f"herdr_space = {repr_toml_string(f'{repo_name}-baton')}")
    lines.append("")
    return "\n".join(lines)


def default_claude_config_path() -> Path:
    return Path.home() / ".claude.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Write JSON to a same-directory temp file and atomically replace target."""
    target_path = path.resolve()
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    mode = target_path.stat().st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.tmp.", dir=str(target_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(payload)
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(data, dict):
        return None, "not_dict"
    return data, None


def _find_claude_project_key(projects: dict[str, Any], target: Path) -> str | None:
    target_str = str(target)
    if target_str in projects:
        return target_str
    for key in projects:
        if not isinstance(key, str) or not key.strip():
            continue
        try:
            if Path(key).expanduser().resolve() == target:
                return key
        except OSError:
            continue
    return None


def _is_agy_workspace_trusted(trusted: Sequence[Any], target: Path) -> bool:
    for item in trusted:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            if Path(item).expanduser().resolve() == target:
                return True
        except OSError:
            if item.strip() == str(target):
                return True
    return False


def ensure_claude_trust(
    repo_root: Path,
    config_path: Path | None = None,
    *,
    dry_run: bool = False,
) -> tuple[str, str]:
    """Ensure repo_root is trusted in Claude ~/.claude.json without clobbering other keys."""
    path = config_path or default_claude_config_path()
    guide = "탭에서 한 번 승인하세요"
    data, err = _read_json_dict(path)
    if err == "missing":
        return "주의", f"Claude 설정 파일을 찾지 못했습니다 ({path}) — {guide}"
    if err == "not_dict":
        return "주의", f"Claude 설정 파일 형식이 예상과 다릅니다 ({path}) — {guide}"
    if err is not None:
        return "주의", f"Claude 설정 파일을 읽지 못했습니다 ({path}: {err}) — {guide}"

    assert data is not None
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return "주의", f"Claude 설정 파일 형식이 예상과 다릅니다 ({path}) — {guide}"

    target = repo_root.resolve()
    matched_key = _find_claude_project_key(projects, target)
    if matched_key is not None:
        entry = projects[matched_key]
        if not isinstance(entry, dict):
            return "주의", f"Claude 설정 파일 형식이 예상과 다릅니다 ({path}) — {guide}"
        if entry.get("hasTrustDialogAccepted") is True:
            return "확인", f"Claude 이미 신뢰됨 ({target})"
        entry_key = matched_key
        updated_entry = dict(entry)
        updated_entry["hasTrustDialogAccepted"] = True
    else:
        entry_key = str(target)
        updated_entry = {"hasTrustDialogAccepted": True}

    if dry_run:
        return "만듦", f"[dry-run] Claude 신뢰 폴더 등록 예정 ({target} -> {path})"

    updated_projects = dict(projects)
    updated_projects[entry_key] = updated_entry
    updated_data = dict(data)
    updated_data["projects"] = updated_projects

    try:
        _atomic_write_json(path, updated_data)
        verified, verify_err = _read_json_dict(path)
        if verify_err is not None or verified is None:
            raise ValueError(verify_err or "재확인 실패")
        verified_projects = verified.get("projects")
        verified_entry = verified_projects.get(entry_key) if isinstance(verified_projects, dict) else None
        if not isinstance(verified_entry, dict) or verified_entry.get("hasTrustDialogAccepted") is not True:
            raise ValueError("hasTrustDialogAccepted=true 확인 실패")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return "주의", f"Claude 신뢰 폴더 등록 실패 ({path}: {exc}) — {guide}"

    return "만듦", f"Claude 신뢰 폴더 등록 ({target})"


def ensure_agy_trust(
    repo_root: Path,
    settings_path: Path | None = None,
    *,
    dry_run: bool = False,
) -> tuple[str, str]:
    """Ensure repo_root is listed in agy settings.json trustedWorkspaces."""
    path = settings_path or default_agy_settings_path()
    data, err = _read_json_dict(path)
    if err == "missing":
        return "주의", f"agy 신뢰 폴더 목록을 찾지 못했습니다 ({path})"
    if err == "not_dict":
        return "주의", f"agy 신뢰 폴더 목록(trustedWorkspaces)을 찾지 못했습니다 ({path})"
    if err is not None:
        return "주의", f"agy 설정 파일을 읽지 못했습니다 ({path}: {err})"

    assert data is not None
    trusted = data.get("trustedWorkspaces")
    if not isinstance(trusted, list):
        return "주의", f"agy 신뢰 폴더 목록(trustedWorkspaces)을 찾지 못했습니다 ({path})"

    target = repo_root.resolve()
    if _is_agy_workspace_trusted(trusted, target):
        return "확인", f"agy 이미 신뢰됨 ({target})"

    if dry_run:
        return "만듦", f"[dry-run] agy 신뢰 폴더 등록 예정 ({target} -> {path})"

    updated_data = dict(data)
    updated_data["trustedWorkspaces"] = [*trusted, str(target)]

    try:
        _atomic_write_json(path, updated_data)
        verified, verify_err = _read_json_dict(path)
        if verify_err is not None or verified is None:
            raise ValueError(verify_err or "재확인 실패")
        verified_trusted = verified.get("trustedWorkspaces")
        if not isinstance(verified_trusted, list) or not _is_agy_workspace_trusted(verified_trusted, target):
            raise ValueError("trustedWorkspaces 등록 확인 실패")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return "주의", f"agy 신뢰 폴더 등록 실패 ({path}: {exc})"

    return "만듦", f"agy 신뢰 폴더 등록 ({target})"


def _build_setup_pr_body(
    *,
    default_branch: str,
    verify_steps: Sequence[VerifyStep],
    required_checks: Sequence[str],
    checks_reason: str,
    repo_name: str,
) -> str:
    verify_desc = ", ".join(f"`{s.run}`" for s in verify_steps) if verify_steps else "자동 추측 항목 없음"
    checks_desc = ", ".join(f"`{c}`" for c in required_checks) if required_checks else f"없음 ({checks_reason})"
    return "\n".join(
        [
            "baton 설정 파일을 더한다.",
            "",
            "## 초안 설명",
            f"- 기본 브랜치: `{default_branch}`",
            f"- 로컬 검증(`[[verify.step]]`): {verify_desc}",
            f"- GitHub 필수 검사(`[checks]`): {checks_desc}",
            f"- 작업 공간(`[workspace]`): `worktrees = \"../{repo_name}-baton-wt\"`, `herdr_space = \"{repo_name}-baton\"`",
        ]
    )


def _create_setup_pr(
    *,
    repo_root: Path,
    repo_slug: str,
    default_branch: str,
    draft_text: str,
    verify_steps: Sequence[VerifyStep],
    required_checks: Sequence[str],
    checks_reason: str,
    gh: GitHubClient,
    git: GitClient,
    out: TextIO,
) -> bool:
    branch = "baton/setup"
    stage = "열린 PR 확인"
    tmp_parent: Path | None = None
    tmp_wt: Path | None = None
    try:
        existing_pr = gh.find_pr_for_branch(repo_slug, branch, state="open")
        if existing_pr is not None:
            ref_label = existing_pr.url or branch
            out.write(f"건너뜀: 이미 있다({ref_label})\n")
            return True

        stage = "로컬 브랜치 확인"
        if git.local_branch_exists(repo_root, branch):
            out.write(f"건너뜀: 이미 있다(로컬 브랜치 {branch})\n")
            return True

        stage = "원격 브랜치 확인"
        if git.remote_branch_exists(repo_root, branch, raise_on_error=True):
            out.write(f"건너뜀: 이미 있다(원격 브랜치 origin/{branch})\n")
            return True

        stage = "기본 브랜치 fetch"
        git.fetch_branch(repo_root, default_branch)
        base_ref = f"origin/{default_branch}"
        if git.remote_file_exists(repo_root, base_ref, "baton.toml"):
            out.write(f"건너뜀: {base_ref}에 baton.toml이 이미 있습니다\n")
            return True

        tmp_parent = Path(tempfile.mkdtemp(prefix="baton-init-"))
        tmp_wt = tmp_parent / "wt"

        stage = "임시 worktree 생성"
        git.create_temp_worktree(repo_root, tmp_wt, base_ref)

        stage = "baton.toml 작성"
        (tmp_wt / "baton.toml").write_text(draft_text, encoding="utf-8")

        stage = "커밋"
        git.commit_files(tmp_wt, ["baton.toml"], "chore: add baton.toml")

        stage = "브랜치 push"
        git.push_ref(tmp_wt, "HEAD", f"refs/heads/{branch}")

        stage = "PR 생성"
        pr_body = _build_setup_pr_body(
            default_branch=default_branch,
            verify_steps=verify_steps,
            required_checks=required_checks,
            checks_reason=checks_reason,
            repo_name=repo_root.name,
        )
        pr = gh.create_pr(
            repo_slug,
            head=branch,
            base=default_branch,
            title="chore: add baton.toml",
            body=pr_body,
            cwd=tmp_wt,
        )
        out.write(f"만듦: baton.toml PR 생성 ({pr.url})\n")
        return True
    except (ExternalCommandError, json.JSONDecodeError, OSError) as exc:
        out.write(f"실패: {stage} {_format_error_reason(exc)}\n")
        return False
    finally:
        if tmp_wt is not None:
            try:
                git.remove_worktree(repo_root, tmp_wt)
            except ExternalCommandError:
                pass
        if tmp_parent is not None:
            shutil.rmtree(tmp_parent, ignore_errors=True)
            git.prune_worktrees(repo_root)


def run_init(
    repo_arg: str,
    *,
    dry_run: bool = False,
    pr: bool = False,
    no_trust: bool = False,
    models_path: Path | None = None,
    projects_path: Path | None = None,
    claude_config_path: Path | None = None,
    agy_settings_path: Path | None = None,
    gh: GitHubClient | None = None,
    git: GitClient | None = None,
    hc: HcClient | None = None,
    which_fn: WhichFn = shutil.which,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    gh = gh or GitHubClient()
    git = git or GitClient()
    hc = hc or HcClient()

    # 1. 도구 점검
    try:
        models_cfg = load_models_config(models_path)
    except ConfigError as exc:
        out.write(f"실패: 모델 설정을 읽지 못했습니다: {exc}\n")
        return 1

    required_tools: list[str] = ["gh", "git", "hc", "herdr-app"]
    for spec in models_cfg.agents.values():
        cmd_name = spec.command[0]
        if cmd_name not in required_tools:
            required_tools.append(cmd_name)

    missing_tools = [tool for tool in required_tools if not which_fn(tool)]
    if missing_tools:
        out.write(f"실패: PATH에 필요한 명령이 없습니다: {', '.join(missing_tools)}\n")
        return 1

    auth_ok, auth_err = gh.check_auth()
    if not auth_ok:
        out.write(f"실패: gh auth status 실패: {auth_err}\n")
        return 1
    out.write(f"확인: 도구 점검 ({', '.join(required_tools)}, gh auth)\n")

    # 2. 저장소 확인
    candidate_path = Path(repo_arg).expanduser()
    if not candidate_path.is_dir():
        out.write(f"실패: 저장소 경로가 없습니다: {candidate_path}\n")
        return 1

    repo_root = git.is_git_repo(candidate_path)
    if repo_root is None:
        out.write(f"실패: git 저장소가 아닙니다: {candidate_path}\n")
        return 1

    origin_url = git.get_remote_url(repo_root, "origin")
    if not origin_url:
        out.write(f"실패: origin 원격이 없습니다: {repo_root}\n")
        return 1
    if not is_github_url(origin_url):
        out.write(f"실패: origin이 GitHub 저장소가 아닙니다: {origin_url}\n")
        return 1

    try:
        repo_info = gh.get_repo_info(repo_root)
    except (ExternalCommandError, json.JSONDecodeError) as exc:
        out.write(f"실패: GitHub 저장소 정보를 읽지 못했습니다: {exc}\n")
        return 1

    vis_label = repo_info.visibility or "UNKNOWN"
    out.write(f"확인: 저장소 {repo_info.name_with_owner} (기본 브랜치: {repo_info.default_branch}, 공개 여부: {vis_label})\n")
    if repo_info.visibility == "PUBLIC":
        out.write("주의: 이슈와 상태판 댓글이 공개된다\n")

    # 3. 필수 검사 알아내기
    checks_result = gh.inspect_required_status_checks(repo_info.name_with_owner, repo_info.default_branch)
    required_checks = checks_result.checks
    checks_reason = checks_result.reason
    if required_checks:
        out.write(f"확인: 필수 검사 {len(required_checks)}개 발견 ({', '.join(required_checks)})\n")
    else:
        out.write(f"확인: 필수 검사 없음 ({checks_reason})\n")
    if checks_result.protection_forbidden:
        out.write("주의: 브랜치 보호를 읽을 권한이 없다\n")

    # 4. baton.toml 초안
    baton_toml_path = repo_root / "baton.toml"
    verify_steps = detect_verify_steps(repo_root)
    draft_text = render_baton_toml(repo_root.name, verify_steps, required_checks, checks_reason)
    draft_cfg = parse_repo_config_text(repo_root, draft_text, str(baton_toml_path))

    if baton_toml_path.exists():
        out.write(f"건너뜀: baton.toml이 이미 있습니다 ({baton_toml_path})\n")
        try:
            effective_cfg: RepoConfig = load_repo_config(repo_root)
            missing_checks = [c for c in required_checks if c not in effective_cfg.checks.required]
            if missing_checks:
                out.write(
                    f"주의: baton.toml의 [checks] required에 필수 검사가 없습니다: {', '.join(missing_checks)}\n"
                )
        except ConfigError as exc:
            out.write(f"주의: 기존 baton.toml을 읽지 못했습니다: {exc}\n")
            effective_cfg = draft_cfg
    else:
        effective_cfg = draft_cfg
        if dry_run:
            if pr:
                out.write(f"만듦: [dry-run] 임시 worktree에서 baton/setup 브랜치로 baton.toml 커밋/push 및 PR 생성 예정\n")
            else:
                out.write(f"만듦: [dry-run] baton.toml 초안 작성 예정 ({baton_toml_path})\n")
            out.write("--- baton.toml 초안 ---\n")
            out.write(draft_text)
            if not draft_text.endswith("\n"):
                out.write("\n")
            out.write("--- 끝 ---\n")
        elif pr:
            pr_ok = _create_setup_pr(
                repo_root=repo_root,
                repo_slug=repo_info.name_with_owner,
                default_branch=repo_info.default_branch,
                draft_text=draft_text,
                verify_steps=verify_steps,
                required_checks=required_checks,
                checks_reason=checks_reason,
                gh=gh,
                git=git,
                out=out,
            )
            if not pr_ok:
                return 1
        else:
            baton_toml_path.write_text(draft_text, encoding="utf-8")
            out.write(f"만듦: baton.toml 초안 작성 ({baton_toml_path})\n")
            out.write("주의: 커밋하지 않았다\n")

    # 5. 라벨
    try:
        if dry_run:
            existing_labels = set(gh.list_labels(repo_info.name_with_owner))
            missing_labels = [name for name, _, _ in BATON_LABELS if name not in existing_labels]
            if missing_labels:
                out.write(f"만듦: [dry-run] baton 라벨 {len(missing_labels)}개 생성 예정 ({', '.join(missing_labels)})\n")
            else:
                out.write(f"건너뜀: baton 라벨 {len(BATON_LABELS)}개 모두 이미 있습니다\n")
        else:
            created_labels, skipped_labels = gh.ensure_labels(repo_info.name_with_owner)
            if created_labels:
                out.write(f"만듦: baton 라벨 {len(created_labels)}개 생성 ({', '.join(created_labels)})\n")
            else:
                out.write(f"건너뜀: baton 라벨 {len(skipped_labels)}개 모두 이미 있습니다\n")
    except (ExternalCommandError, json.JSONDecodeError) as exc:
        out.write(f"실패: 라벨 확인/생성 {_format_error_reason(exc)}\n")
        return 1

    # 6. 등록
    resolved_projects_path = resolve_projects_path(projects_path)
    try:
        existing_projects = load_projects(resolved_projects_path)
        if any(entry.path.resolve() == repo_root for entry in existing_projects):
            out.write(f"건너뜀: projects.toml에 이미 등록되어 있습니다 ({repo_root})\n")
        elif dry_run:
            out.write(f"만듦: [dry-run] projects.toml에 등록 예정 ({repo_root} -> {resolved_projects_path})\n")
        else:
            add_project_entry(repo_root, resolved_projects_path)
            out.write(f"만듦: projects.toml에 저장소 등록 ({repo_root})\n")
    except (ConfigError, OSError) as exc:
        out.write(f"실패: projects.toml 등록 {_format_error_reason(exc)}\n")
        return 1

    # 7. worktree 폴더
    worktrees_dir = effective_cfg.worktrees
    if worktrees_dir.exists():
        if worktrees_dir.is_dir():
            out.write(f"건너뜀: worktree 폴더가 이미 있습니다 ({worktrees_dir})\n")
            non_baton_dirs = _find_non_baton_worktree_dirs(worktrees_dir)
            if non_baton_dirs:
                out.write(
                    f"주의: 사람이 쓰는 것과 겹친다 (worktree 폴더 {worktrees_dir}에 baton이 만들지 않은 폴더: {', '.join(non_baton_dirs)})\n"
                )
        else:
            out.write(f"실패: worktree 경로가 디렉토리가 아닙니다: {worktrees_dir}\n")
            return 1
    elif dry_run:
        out.write(f"만듦: [dry-run] worktree 폴더 생성 예정 ({worktrees_dir})\n")
    else:
        worktrees_dir.mkdir(parents=True, exist_ok=True)
        out.write(f"만듦: worktree 폴더 생성 ({worktrees_dir})\n")

    # 8. Herdr space
    space_name = effective_cfg.herdr_space
    pending_herdr_space = False
    if not space_name:
        out.write("건너뜀: baton.toml에 herdr_space가 설정되어 있지 않습니다\n")
    else:
        ls_ok, spaces, ls_err = hc.list_herdr_spaces()
        if not ls_ok:
            out.write(f"주의: herdr-app ls 조회 실패 ({ls_err})\n")
        else:
            existing_space = next((s for s in spaces if s.get("name") == space_name), None)
            if existing_space is not None:
                sid = existing_space.get("id") or ""
                sid_note = f" (id: {sid})" if sid else ""
                out.write(f"건너뜀: Herdr space '{space_name}'가 이미 있습니다{sid_note}\n")
                raw_tabs = existing_space.get("tabs")
                tabs = [t for t in raw_tabs if isinstance(t, dict)] if isinstance(raw_tabs, list) else []
                if tabs:
                    baton_ids = _collect_baton_terminal_ids(hc, tabs)
                    human_tabs = [
                        t
                        for idx, t in enumerate(tabs)
                        if not _tab_has_baton_terminal(t, baton_ids)
                        and not _is_empty_space_new_first_tab(idx, t)
                    ]
                    if human_tabs:
                        out.write(
                            f"주의: 사람이 쓰는 것과 겹친다 (Herdr space '{space_name}'에 baton 탭이 아닌 탭 {len(human_tabs)}개)\n"
                        )
            elif dry_run:
                pending_herdr_space = True
                out.write(f"만듦: [dry-run] Herdr space '{space_name}' 생성 예정 (folder: {repo_root})\n")
            else:
                created_ok, new_sid, create_err = hc.create_herdr_space(space_name, repo_root, focus=False)
                if created_ok:
                    sid_note = f" (id: {new_sid})" if new_sid else ""
                    out.write(f"만듦: Herdr space '{space_name}' 생성{sid_note}\n")
                else:
                    out.write(f"주의: Herdr space '{space_name}' 생성 실패 ({create_err})\n")

    # 9. 에이전트 신뢰
    if no_trust:
        out.write("건너뜀: Claude·agy 신뢰 폴더 등록 생략 (--no-trust)\n")
    else:
        claude_status, claude_msg = ensure_claude_trust(repo_root, claude_config_path, dry_run=dry_run)
        out.write(f"{claude_status}: {claude_msg}\n")
        agy_status, agy_msg = ensure_agy_trust(repo_root, agy_settings_path, dry_run=dry_run)
        out.write(f"{agy_status}: {agy_msg}\n")

    # 10. 미리보기
    preview_cfg = replace(effective_cfg, herdr_space=None) if pending_herdr_space else effective_cfg
    tick_buf = io.StringIO()
    decisions = run_tick(
        dry_run=True,
        projects_override=[ProjectEntry(path=repo_root)],
        repo_configs_override={repo_root: preview_cfg},
        gh=gh,
        hc=hc,
        out=tick_buf,
        err=err,
    )
    if decisions:
        out.write(f"확인: 미리보기(tick --dry-run, {len(decisions)}건)\n")
        out.write(tick_buf.getvalue())
    else:
        out.write("확인: 미리보기(tick --dry-run) - 대상 티켓 없음\n")

    return 0

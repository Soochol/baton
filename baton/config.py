from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Sequence

BATON_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROJECTS_PATH = Path.home() / ".config" / "baton" / "projects.toml"
DEFAULT_MODELS_PATH = BATON_ROOT / "models.toml"


def baton_state_dir() -> Path:
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state).expanduser() if xdg_state else (Path.home() / ".local" / "state")
    return base / "baton"


def default_issues_root() -> Path:
    return baton_state_dir() / "issues"


def default_agy_settings_path() -> Path:
    cli_home = os.environ.get("ANTIGRAVITY_CLI_HOME", "").strip()
    base = Path(cli_home).expanduser() if cli_home else (Path.home() / ".gemini" / "antigravity-cli")
    return base / "settings.json"


class ConfigError(Exception):
    """Raised when a baton configuration file is invalid or inconsistent."""


@dataclass(frozen=True)
class ProjectEntry:
    path: Path
    worktrees: Path | None = None
    herdr_space: str | None = None
    ticket_space: str | None = None


@dataclass(frozen=True)
class AgentSpec:
    name: str
    command: list[str]


@dataclass(frozen=True)
class RoleModel:
    agent: str
    model: str


@dataclass(frozen=True)
class ModelsConfig:
    agents: dict[str, AgentSpec]
    roles: dict[str, RoleModel]


@dataclass(frozen=True)
class VerifyStep:
    run: str
    when: list[str] = field(default_factory=list)


DEFAULT_LEAD_MODE = "script"
DEFAULT_LEAD_AGENT = "claude"
VALID_LEAD_MODES = ("script", "poteto", "matt", "plain")
SESSION_LEAD_MODES = ("poteto", "matt", "plain")
VALID_LEAD_AGENTS = ("claude", "agy")

DEFAULT_MERGE_METHOD = "queue"
DEFAULT_MERGE_LABEL = "queue"
VALID_MERGE_METHODS = ("queue", "direct")

DEFAULT_POTETO_MODELS: dict[str, str] = {
    "claude": "claude-opus-5-5",
    "agy": "gemini-4-neon-high",
}


@dataclass(frozen=True)
class ChecksConfig:
    required: list[str] = field(default_factory=list)
    timeout_minutes: int = 30


@dataclass(frozen=True)
class LeadConfig:
    mode: str = DEFAULT_LEAD_MODE
    agent: str = DEFAULT_LEAD_AGENT
    model: str = DEFAULT_POTETO_MODELS[DEFAULT_LEAD_AGENT]
    models: Mapping[str, str] = field(default_factory=dict)


LEAD_LABEL_PREFIX = "lead:"
ORCA_RUNNER = "orca"
HERDR_RUNNER = "herdr"
RUNNER_CHOICES = (ORCA_RUNNER, HERDR_RUNNER)
ORCA_LABEL = f"run:{ORCA_RUNNER}"


def lead_label(agent: str) -> str:
    return f"{LEAD_LABEL_PREFIX}{agent}"


MATT_MODE = "matt"
PLAIN_MODE = "plain"
POTETO_MODE = "poteto"
FLOW_LABEL_MODES = (POTETO_MODE, MATT_MODE, PLAIN_MODE)
LEAD_LABEL_CHOICES = (*VALID_LEAD_AGENTS, *FLOW_LABEL_MODES)


def lead_for_labels(lead: LeadConfig, labels: Sequence[str]) -> LeadConfig:
    agents = [agent for agent in VALID_LEAD_AGENTS if lead_label(agent) in labels]
    if len(agents) > 1:
        raise ConfigError(f"리드 라벨이 둘 이상입니다: {', '.join(lead_label(agent) for agent in agents)}")
    flows = [flow for flow in FLOW_LABEL_MODES if lead_label(flow) in labels]
    if len(flows) > 1:
        raise ConfigError(f"흐름 라벨이 둘 이상입니다: {', '.join(lead_label(flow) for flow in flows)}")
    mode = flows[0] if flows else lead.mode
    agent = agents[0] if agents else lead.agent
    model = lead.model if agent == lead.agent else lead.models.get(agent, DEFAULT_POTETO_MODELS[agent])
    return replace(lead, mode=mode, agent=agent, model=model)


@dataclass(frozen=True)
class MergeConfig:
    method: str = DEFAULT_MERGE_METHOD
    label: str = DEFAULT_MERGE_LABEL


@dataclass(frozen=True)
class RepoConfig:
    root: Path
    verify_local: list[str] = field(default_factory=list)
    verify_steps: list[VerifyStep] = field(default_factory=list)
    verify_timeout_minutes: int = 30
    checks: ChecksConfig = field(default_factory=ChecksConfig)
    worktrees: Path = Path()
    herdr_space: str | None = None
    ticket_space: str | None = None
    models: dict[str, dict[str, str]] = field(default_factory=dict)
    issue_risks: list[str] | None = None
    lead: LeadConfig = field(default_factory=LeadConfig)
    merge: MergeConfig = field(default_factory=MergeConfig)


def _parse_ticket_space(raw: object, cfg_path: Path) -> str | None:
    if raw is None:
        return None
    rule = "workspace.ticket_space는 {number}가 들어가고 {title}이 있으면 그보다 앞에 오는 문자열이어야 합니다"
    if not isinstance(raw, str) or "{number}" not in raw:
        raise ConfigError(f"{rule}: {cfg_path}")
    if "{title}" in raw and raw.index("{title}") < raw.index("{number}"):
        raise ConfigError(f"{rule}: {cfg_path}")
    try:
        raw.format(number=1, title="t")
    except (KeyError, IndexError, ValueError) as exc:
        raise ConfigError(f"workspace.ticket_space에는 {{number}}와 {{title}}만 쓸 수 있습니다 ({exc}): {cfg_path}") from exc
    return raw


@lru_cache(maxsize=256)
def _compile_glob_regex(norm_pat: str) -> re.Pattern[str]:
    raw_parts = norm_pat.split("/")
    parts: list[str] = []
    for part in raw_parts:
        if part == "**" and parts and parts[-1] == "**":
            continue
        parts.append(part)
    pat = "/".join(parts)

    regex: list[str] = ["^"]
    idx = 0
    n = len(pat)
    while idx < n:
        if pat[idx : idx + 3] == "**/":
            regex.append("(?:[^/]+/)*")
            idx += 3
        elif pat[idx : idx + 3] == "/**" and idx + 3 == n:
            regex.append("/.+")
            idx += 3
        elif pat[idx : idx + 2] == "**":
            while idx + 1 < n and pat[idx + 1] == "*":
                idx += 1
            regex.append(".*")
            idx += 1
        elif pat[idx] == "*":
            regex.append("[^/]*")
            idx += 1
        elif pat[idx] == "?":
            regex.append("[^/]")
            idx += 1
        else:
            regex.append(re.escape(pat[idx]))
            idx += 1
    regex.append("$")
    return re.compile("".join(regex))


def match_glob(pattern: str, rel_path: str) -> bool:
    """Match a POSIX relative file path against a glob where `**` crosses directories and `*` does not."""
    norm_pat = "/".join(part for part in pattern.replace("\\", "/").split("/") if part and part != ".")
    norm_path = "/".join(part for part in rel_path.replace("\\", "/").split("/") if part and part != ".")
    if not norm_pat or not norm_path:
        return False
    return _compile_glob_regex(norm_pat).match(norm_path) is not None


def _read_toml(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"설정 파일을 읽을 수 없습니다: {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"TOML 형식이 올바르지 않습니다: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"설정 파일 루트가 테이블이 아닙니다: {path}")
    return data


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def resolve_projects_path(path: Path | None = None) -> Path:
    if path is not None:
        return path
    env_path = os.environ.get("BATON_PROJECTS_FILE")
    return Path(env_path).expanduser() if env_path else DEFAULT_PROJECTS_PATH


def load_projects(path: Path | None = None) -> list[ProjectEntry]:
    path = resolve_projects_path(path)
    if not path.exists():
        return []

    data = _read_toml(path)
    raw_projects = data.get("project", [])
    if not isinstance(raw_projects, list):
        raise ConfigError(f"'project'는 배열 테이블([[project]])이어야 합니다: {path}")

    entries: list[ProjectEntry] = []
    for idx, item in enumerate(raw_projects):
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
            raise ConfigError(f"project[{idx}]에 유효한 'path' 문자열이 없습니다: {path}")
        repo_path = _resolve_path(item["path"], path.parent)
        raw_wt = item.get("worktrees")
        if raw_wt is not None and (not isinstance(raw_wt, str) or not raw_wt.strip()):
            raise ConfigError(f"project[{idx}].worktrees는 비어 있지 않은 문자열이어야 합니다: {path}")
        herdr_space = item.get("herdr_space")
        if herdr_space is not None and (not isinstance(herdr_space, str) or not herdr_space.strip()):
            raise ConfigError(f"project[{idx}].herdr_space는 비어 있지 않은 문자열이어야 합니다: {path}")
        entries.append(
            ProjectEntry(
                path=repo_path,
                worktrees=_resolve_path(raw_wt, repo_path) if raw_wt is not None else None,
                herdr_space=herdr_space,
                ticket_space=_parse_ticket_space(item.get("ticket_space"), path),
            )
        )
    return entries


def find_project_entry(repo_path: Path, projects_path: Path | None = None) -> ProjectEntry | None:
    resolved = repo_path.expanduser().resolve()
    return next((entry for entry in load_projects(projects_path) if entry.path.resolve() == resolved), None)


def apply_project_overrides(repo_cfg: RepoConfig, project: ProjectEntry | None) -> RepoConfig:
    if project is None:
        return repo_cfg
    return replace(
        repo_cfg,
        worktrees=project.worktrees or repo_cfg.worktrees,
        herdr_space=project.herdr_space or repo_cfg.herdr_space,
        ticket_space=project.ticket_space or repo_cfg.ticket_space,
    )


def add_project_entry(repo_path: Path, path: Path | None = None) -> bool:
    projects_path = resolve_projects_path(path)
    resolved_repo = repo_path.expanduser().resolve()
    existing = load_projects(projects_path)
    if any(entry.path.resolve() == resolved_repo for entry in existing):
        return False

    projects_path.parent.mkdir(parents=True, exist_ok=True)
    existing_text = projects_path.read_text(encoding="utf-8") if projects_path.exists() else ""
    quoted_path = repr_toml_string(str(resolved_repo))
    block = f"[[project]]\npath = {quoted_path}\n"
    if existing_text:
        sep = "\n" if existing_text.endswith("\n") else "\n\n"
        new_text = f"{existing_text}{sep}{block}"
    else:
        new_text = block
    projects_path.write_text(new_text, encoding="utf-8")
    return True


def repr_toml_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\f", "\\f")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def load_models_config(path: Path | None = None) -> ModelsConfig:
    path = path or DEFAULT_MODELS_PATH
    if not path.exists():
        raise ConfigError(f"모델 설정 파일이 없습니다: {path}")

    data = _read_toml(path)
    raw_agents = data.get("agents", {})
    raw_roles = data.get("roles", {})
    if not isinstance(raw_agents, dict) or not isinstance(raw_roles, dict):
        raise ConfigError(f"'agents'와 'roles'는 테이블이어야 합니다: {path}")

    agents: dict[str, AgentSpec] = {}
    for name, spec in raw_agents.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"agents.{name}는 테이블이어야 합니다: {path}")
        cmd = spec.get("command")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            raise ConfigError(f"agents.{name}.command는 비어 있지 않은 문자열 리스트여야 합니다: {path}")
        agents[name] = AgentSpec(name=name, command=list(cmd))

    roles: dict[str, RoleModel] = {}
    for role, cfg in raw_roles.items():
        if not isinstance(cfg, dict):
            raise ConfigError(f"roles.{role}는 테이블이어야 합니다: {path}")
        agent = cfg.get("agent")
        model = cfg.get("model")
        if not isinstance(agent, str) or not agent.strip():
            raise ConfigError(f"roles.{role}.agent가 비어 있습니다: {path}")
        if not isinstance(model, str) or not model.strip():
            raise ConfigError(f"roles.{role}.model이 비어 있습니다: {path}")
        if agent not in agents:
            raise ConfigError(f"roles.{role}.agent '{agent}'가 [agents]에 정의되어 있지 않습니다: {path}")
        roles[role] = RoleModel(agent=agent, model=model)

    return ModelsConfig(agents=agents, roles=roles)


def parse_repo_config_text(repo_path: Path, text: str, source: str = "<memory>") -> RepoConfig:
    repo_root = repo_path.expanduser().resolve()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"TOML 형식이 올바르지 않습니다: {source}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"설정 파일 루트가 테이블이 아닙니다: {source}")
    return _parse_repo_config_dict(repo_root, data, Path(source))


def load_repo_config(repo_path: Path) -> RepoConfig:
    repo_root = repo_path.expanduser().resolve()
    cfg_path = repo_root / "baton.toml"
    if not cfg_path.exists():
        raise ConfigError(f"저장소 계약 파일이 없습니다: {cfg_path}")

    data = _read_toml(cfg_path)
    return _parse_repo_config_dict(repo_root, data, cfg_path)


def _parse_repo_config_dict(repo_root: Path, data: dict[str, object], cfg_path: Path) -> RepoConfig:

    verify_tbl = data.get("verify", {})
    if not isinstance(verify_tbl, dict):
        raise ConfigError(f"[verify]는 테이블이어야 합니다: {cfg_path}")
    verify_local = verify_tbl.get("local", [])
    if not isinstance(verify_local, list) or not all(isinstance(x, str) for x in verify_local):
        raise ConfigError(f"verify.local은 문자열 리스트여야 합니다: {cfg_path}")
    verify_timeout_minutes = verify_tbl.get("timeout_minutes", 30)
    if (
        isinstance(verify_timeout_minutes, bool)
        or not isinstance(verify_timeout_minutes, int)
        or verify_timeout_minutes <= 0
    ):
        raise ConfigError(f"verify.timeout_minutes는 양의 정수여야 합니다: {cfg_path}")

    verify_steps: list[VerifyStep] = [VerifyStep(run=cmd, when=[]) for cmd in verify_local]
    raw_steps = verify_tbl.get("step", [])
    if raw_steps is not None:
        if not isinstance(raw_steps, list):
            raise ConfigError(f"[[verify.step]]은 배열 테이블이어야 합니다: {cfg_path}")
        for idx, item in enumerate(raw_steps):
            if not isinstance(item, dict):
                raise ConfigError(f"verify.step[{idx}]는 테이블이어야 합니다: {cfg_path}")
            run_cmd = item.get("run")
            if not isinstance(run_cmd, str) or not run_cmd.strip():
                raise ConfigError(f"verify.step[{idx}].run은 비어 있지 않은 문자열이어야 합니다: {cfg_path}")
            when_raw = item.get("when", [])
            if not isinstance(when_raw, list) or not all(isinstance(x, str) and x.strip() for x in when_raw):
                raise ConfigError(f"verify.step[{idx}].when은 문자열 리스트여야 합니다: {cfg_path}")
            verify_steps.append(VerifyStep(run=run_cmd, when=list(when_raw)))

    checks_tbl = data.get("checks", {})
    if not isinstance(checks_tbl, dict):
        raise ConfigError(f"[checks]는 테이블이어야 합니다: {cfg_path}")
    required_checks = checks_tbl.get("required", [])
    if not isinstance(required_checks, list) or not all(isinstance(x, str) and x.strip() for x in required_checks):
        raise ConfigError(f"checks.required는 문자열 리스트여야 합니다: {cfg_path}")
    timeout_minutes = checks_tbl.get("timeout_minutes", 30)
    if isinstance(timeout_minutes, bool) or not isinstance(timeout_minutes, int) or timeout_minutes <= 0:
        raise ConfigError(f"checks.timeout_minutes는 양의 정수여야 합니다: {cfg_path}")
    checks_cfg = ChecksConfig(required=list(required_checks), timeout_minutes=timeout_minutes)

    ws_tbl = data.get("workspace", {})
    if not isinstance(ws_tbl, dict):
        raise ConfigError(f"[workspace]는 테이블이어야 합니다: {cfg_path}")
    raw_wt = ws_tbl.get("worktrees")
    if raw_wt is None:
        worktrees = repo_root.parent / f"{repo_root.name}-wt"
    elif isinstance(raw_wt, str) and raw_wt.strip():
        worktrees = _resolve_path(raw_wt, repo_root)
    else:
        raise ConfigError(f"workspace.worktrees는 비어 있지 않은 문자열이어야 합니다: {cfg_path}")

    herdr_space = ws_tbl.get("herdr_space")
    if herdr_space is not None and (not isinstance(herdr_space, str) or not herdr_space.strip()):
        raise ConfigError(f"workspace.herdr_space는 비어 있지 않은 문자열이어야 합니다: {cfg_path}")
    ticket_space = _parse_ticket_space(ws_tbl.get("ticket_space"), cfg_path)

    raw_models = data.get("models", {})
    if not isinstance(raw_models, dict):
        raise ConfigError(f"[models]는 테이블이어야 합니다: {cfg_path}")
    models_override: dict[str, dict[str, str]] = {}
    for role, tbl in raw_models.items():
        if not isinstance(tbl, dict):
            raise ConfigError(f"models.{role}는 테이블이어야 합니다: {cfg_path}")
        entry: dict[str, str] = {}
        for key in ("agent", "model"):
            if key in tbl:
                val = tbl[key]
                if not isinstance(val, str) or not val.strip():
                    raise ConfigError(f"models.{role}.{key}는 비어 있지 않은 문자열이어야 합니다: {cfg_path}")
                entry[key] = val
        models_override[role] = entry

    issue_risks: list[str] | None = None
    issue_tbl = data.get("issue")
    if issue_tbl is not None:
        if not isinstance(issue_tbl, dict):
            raise ConfigError(f"[issue]는 테이블이어야 합니다: {cfg_path}")
        raw_risks = issue_tbl.get("risks")
        if raw_risks is not None:
            if not isinstance(raw_risks, list) or not all(isinstance(x, str) for x in raw_risks):
                raise ConfigError(f"issue.risks는 문자열 리스트여야 합니다: {cfg_path}")
            issue_risks = list(raw_risks)

    lead_tbl = data.get("lead", {})
    if not isinstance(lead_tbl, dict):
        raise ConfigError(f"[lead]는 테이블이어야 합니다: {cfg_path}")
    deprecated_lead_keys = [key for key in ("permission_mode", "allow") if key in lead_tbl]
    if deprecated_lead_keys:
        keys_str = ", ".join(f"lead.{key}" for key in deprecated_lead_keys)
        raise ConfigError(
            f"{keys_str}는 더는 쓰지 않는 설정입니다. 설정 파일에서 지워 주세요: {cfg_path}"
        )
    lead_mode = lead_tbl.get("mode", DEFAULT_LEAD_MODE)
    if not isinstance(lead_mode, str) or lead_mode not in VALID_LEAD_MODES:
        raise ConfigError(f"lead.mode는 {', '.join(VALID_LEAD_MODES)} 중 하나여야 합니다 (현재: {lead_mode!r}): {cfg_path}")
    lead_agent = lead_tbl.get("agent", DEFAULT_LEAD_AGENT)
    if not isinstance(lead_agent, str) or lead_agent not in VALID_LEAD_AGENTS:
        raise ConfigError(f"lead.agent는 'claude' 또는 'agy'여야 합니다 (현재: {lead_agent!r}): {cfg_path}")
    lead_model = lead_tbl.get("model", DEFAULT_POTETO_MODELS[lead_agent])
    if not isinstance(lead_model, str) or not lead_model.strip():
        raise ConfigError(f"lead.model은 비어 있지 않은 문자열이어야 합니다: {cfg_path}")
    lead_cfg = LeadConfig(
        mode=lead_mode,
        agent=lead_agent,
        model=lead_model.strip(),
    )

    merge_tbl = data.get("merge", {})
    if not isinstance(merge_tbl, dict):
        raise ConfigError(f"[merge]는 테이블이어야 합니다: {cfg_path}")
    merge_method = merge_tbl.get("method", DEFAULT_MERGE_METHOD)
    if not isinstance(merge_method, str) or merge_method not in VALID_MERGE_METHODS:
        raise ConfigError(f"merge.method는 'queue' 또는 'direct'여야 합니다 (현재: {merge_method!r}): {cfg_path}")
    merge_label = merge_tbl.get("label", DEFAULT_MERGE_LABEL)
    if not isinstance(merge_label, str) or not merge_label.strip():
        raise ConfigError(f"merge.label은 비어 있지 않은 문자열이어야 합니다: {cfg_path}")
    merge_cfg = MergeConfig(method=merge_method, label=merge_label.strip())

    return RepoConfig(
        root=repo_root,
        verify_local=list(verify_local),
        verify_steps=verify_steps,
        verify_timeout_minutes=verify_timeout_minutes,
        checks=checks_cfg,
        worktrees=worktrees,
        herdr_space=herdr_space,
        ticket_space=ticket_space,
        models=models_override,
        issue_risks=issue_risks,
        lead=lead_cfg,
        merge=merge_cfg,
    )


def resolve_models(
    models_cfg: ModelsConfig,
    repo_cfg: RepoConfig | None = None,
) -> tuple[dict[str, RoleModel], list[str]]:
    resolved: dict[str, RoleModel] = dict(models_cfg.roles)
    if repo_cfg is not None:
        for role, override in repo_cfg.models.items():
            base = resolved.get(role)
            agent = override.get("agent", base.agent if base else "")
            model = override.get("model", base.model if base else "")
            if not agent:
                raise ConfigError(f"역할 '{role}'에 agent가 지정되지 않았습니다.")
            if not model:
                raise ConfigError(f"역할 '{role}'에 model이 지정되지 않았습니다.")
            if agent not in models_cfg.agents:
                raise ConfigError(f"역할 '{role}'의 agent '{agent}'가 [agents]에 정의되어 있지 않습니다.")
            resolved[role] = RoleModel(agent=agent, model=model)

    warnings: list[str] = []
    impl = resolved.get("implementer")
    rev = resolved.get("reviewer")
    if impl and rev and impl.agent == rev.agent and impl.model == rev.model:
        warnings.append(
            f"경고: implementer와 reviewer가 같은 에이전트/모델({impl.agent} / {impl.model})을 사용합니다."
        )
    return resolved, warnings


def render_agent_command(agent_spec: AgentSpec, model: str, task: str) -> list[str]:
    return [part.replace("{model}", model).replace("{task}", task) for part in agent_spec.command]


@dataclass(frozen=True)
class LeadSettings:
    agent: str | None = None
    models: Mapping[str, str] = field(default_factory=dict)


def resolve_lead_settings_path(path: Path | None = None) -> Path:
    if path is not None:
        return path
    env_path = os.environ.get("BATON_LEAD_FILE")
    return Path(env_path).expanduser() if env_path else Path.home() / ".config" / "baton" / "lead.toml"


def load_lead_settings(path: Path | None = None) -> LeadSettings:
    path = resolve_lead_settings_path(path)
    if not path.exists():
        return LeadSettings()
    data = _read_toml(path)
    agent = data.get("agent")
    if agent is not None and agent not in VALID_LEAD_AGENTS:
        raise ConfigError(f"agent는 {', '.join(VALID_LEAD_AGENTS)} 중 하나여야 합니다 (현재: {agent!r}): {path}")
    raw_models = data.get("models", {})
    if not isinstance(raw_models, dict):
        raise ConfigError(f"[models]는 테이블이어야 합니다: {path}")
    models: dict[str, str] = {}
    for name, model in raw_models.items():
        if name not in VALID_LEAD_AGENTS:
            raise ConfigError(f"models의 키는 {', '.join(VALID_LEAD_AGENTS)} 중 하나여야 합니다 (현재: {name!r}): {path}")
        if not isinstance(model, str) or not model.strip():
            raise ConfigError(f"models.{name}은 비어 있지 않은 문자열이어야 합니다: {path}")
        models[name] = model.strip()
    return LeadSettings(agent=agent, models=models)


def write_lead_settings(settings: LeadSettings, path: Path | None = None) -> Path:
    path = resolve_lead_settings_path(path)
    lines: list[str] = []
    if settings.agent is not None:
        lines.append(f"agent = {repr_toml_string(settings.agent)}")
    if settings.models:
        if lines:
            lines.append("")
        lines.append("[models]")
        lines.extend(f"{name} = {repr_toml_string(model)}" for name, model in sorted(settings.models.items()))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n" if lines else "", encoding="utf-8")
    return path


def apply_lead_settings(lead: LeadConfig, settings: LeadSettings) -> LeadConfig:
    models = {lead.agent: lead.model, **settings.models}
    agent = settings.agent or lead.agent
    return replace(lead, agent=agent, model=models.get(agent, DEFAULT_POTETO_MODELS[agent]), models=models)


def load_effective_repo_config(repo_path: Path, settings: LeadSettings | None = None, project: ProjectEntry | None = None) -> RepoConfig:
    repo_cfg = apply_project_overrides(load_repo_config(repo_path), project or find_project_entry(repo_path))
    lead_settings = settings if settings is not None else load_lead_settings()
    return replace(repo_cfg, lead=apply_lead_settings(repo_cfg.lead, lead_settings))

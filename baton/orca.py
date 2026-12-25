from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from baton.config import LeadConfig, default_issues_root
from baton.github import ExternalCommandError, Issue, Runner, default_runner
from baton.hc import TerminalInfo
from baton.ticket_state import ensure_issue_dir, issue_dir_path, load_json

ORCA_AGENTS: Mapping[str, str] = {"claude": "claude", "agy": "antigravity"}
AGY_EFFORTS = ("low", "medium", "high", "xhigh")
SESSION_FILE = "orca-session.json"
KEPT_COMMENT = "baton: 이슈가 닫혔지만 저장하지 않은 파일이 있어 남겼습니다"


def resolve_orca_bin() -> str:
    """Find Orca's CLI; plain `orca` outside an Orca session is the GNOME screen reader."""
    home = Path.home()
    candidates = (
        os.environ.get("BATON_ORCA_BIN", "").strip(),
        shutil.which("orca-ide") or "",
        str(home / ".local" / "bin" / "orca-ide"),
        str(home / ".config" / "orca" / "linux-orca-cli-shim" / "orca-ide"),
    )
    return next((path for path in candidates if path and os.access(path, os.X_OK)), "orca-ide")


def split_agy_model(model: str) -> tuple[str, str | None]:
    """Split agy's `<model>-<effort>` name into the separate model and effort Orca takes."""
    base, _, effort = model.rpartition("-")
    return (base, effort) if base and effort in AGY_EFFORTS else (model, None)


@dataclass(frozen=True)
class OrcaSession:
    session_id: str
    worktree_id: str


def _session_path(project_name: str, issue_number: int, issues_root: Path | None) -> Path:
    return issue_dir_path(project_name, issue_number, issues_root=issues_root) / SESSION_FILE


def load_sessions(project_name: str, issues_root: Path | None = None) -> dict[int, OrcaSession]:
    project_dir = (issues_root or default_issues_root()) / project_name
    sessions: dict[int, OrcaSession] = {}
    for path in project_dir.glob(f"*/{SESSION_FILE}"):
        data = load_json(path) or {}
        session_id, worktree_id = data.get("session_id"), data.get("worktree_id")
        if path.parent.name.isdigit() and isinstance(session_id, str) and isinstance(worktree_id, str):
            sessions[int(path.parent.name)] = OrcaSession(session_id, worktree_id)
    return sessions


def save_session(project_name: str, issue_number: int, session: OrcaSession, issues_root: Path | None = None) -> None:
    path = ensure_issue_dir(project_name, issue_number, issues_root=issues_root) / SESSION_FILE
    path.write_text(json.dumps(asdict(session), indent=2) + "\n", encoding="utf-8")


def forget_session(project_name: str, issue_number: int, issues_root: Path | None = None) -> None:
    _session_path(project_name, issue_number, issues_root).unlink(missing_ok=True)


def _launched_session_id(result: Mapping[str, Any]) -> str:
    launch = result.get("launch") if isinstance(result.get("launch"), dict) else result
    outcome = launch.get("outcome")
    return str(outcome.get("sessionId") or "") if isinstance(outcome, dict) else ""


class OrcaClient:
    def __init__(self, runner: Runner = default_runner, orca_bin: str | None = None) -> None:
        self._runner = runner
        self._bin = orca_bin or resolve_orca_bin()

    def _call(self, args: Sequence[str]) -> dict[str, Any]:
        cmd = [self._bin, *args, "--json"]
        shown = [token if len(token) <= 200 else f"{token[:200]}…" for token in cmd]
        try:
            res = self._runner(cmd, None)
        except OSError as exc:
            raise ExternalCommandError(shown, 127, str(exc)) from exc
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict) or res.returncode != 0 or data.get("ok") is not True:
            error = data.get("error") if isinstance(data, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
            raise ExternalCommandError(shown, res.returncode or 1, str(message or res.stderr or "Orca 응답을 읽지 못했습니다"))
        result = data.get("result")
        return result if isinstance(result, dict) else {}

    def _listed(self, args: Sequence[str], key: str) -> list[dict[str, Any]]:
        result = self._call(args)
        items = result.get(key)
        if result.get("truncated") or not isinstance(items, list):
            raise ExternalCommandError([self._bin, *args], 1, f"Orca {key} 목록이 잘렸거나 형식이 다릅니다")
        return [item for item in items if isinstance(item, dict)]

    def leads(self, repo_slug: str, sessions: Mapping[int, OrcaSession]) -> dict[str, TerminalInfo]:
        """Describe recorded sessions as lead terminals; a closed chat is reported as exited."""
        if not sessions:
            return {}
        states = {str(agent.get("orcaSessionId")): str(agent.get("state") or "") for agent in self._listed(["agent", "list"], "agents")}
        leads: dict[str, TerminalInfo] = {}
        for number, session in sessions.items():
            ticket = f"{repo_slug}#{number}"
            state = states.get(session.session_id)
            leads[ticket] = TerminalInfo(
                id=session.session_id,
                name=session.worktree_id,
                state="exited" if state is None else "live",
                status="blocked" if state == "waiting" else state,
                labels={"harness.ticket": ticket, "harness.role": "lead", "harness.mode": "poteto"},
            )
        return leads

    def _ensure_repo(self, repo_path: Path) -> None:
        repos = self._listed(["repo", "list"], "repos")
        if not any(Path(str(repo.get("path"))) == repo_path for repo in repos):
            self._call(["repo", "add", "--path", str(repo_path)])

    def _find_workspace(self, repo_path: Path, issue_number: int) -> str | None:
        name = f"baton-{issue_number}"
        worktrees = self._listed(["worktree", "list", "--repo", f"path:{repo_path}", "--limit", "1000"], "worktrees")
        for worktree in worktrees:
            folder = Path(str(worktree.get("path"))).name
            if worktree.get("linkedIssue") == issue_number and (folder == name or folder.startswith(f"{name}-")):
                return str(worktree.get("id"))
        return None

    def _open_chat(self, worktree_id: str) -> str | None:
        agents = [agent for agent in self._listed(["agent", "list"], "agents") if agent.get("worktreeId") == worktree_id]
        for agent in agents:
            if agent.get("kind") == "chat" and agent.get("orcaSessionId"):
                return str(agent["orcaSessionId"])
        if agents:
            raise ExternalCommandError([self._bin, "agent", "list"], 1, "워크스페이스에 채팅이 아닌 세션이 떠 있어 새로 띄우지 않습니다")
        return None

    def _model_args(self, lead: LeadConfig) -> list[str]:
        if lead.agent != "agy":
            return ["--model", lead.model]
        model, effort = split_agy_model(lead.model)
        known = [str(item.get("id")) for item in self._listed(["agent", "models", "--agent", ORCA_AGENTS["agy"]], "models")]
        if model not in known:
            raise ExternalCommandError([self._bin, "agent", "models"], 1, f"이 계정에서 지금 쓸 수 없는 agy 모델입니다: {lead.model} (쓸 수 있는 모델: {', '.join(known)})")
        return ["--model", model, *(["--effort", effort] if effort else [])]

    def launch(self, repo_path: Path, issue: Issue, lead: LeadConfig, prompt: str) -> OrcaSession:
        """Start the ticket's session, reusing the workspace an earlier interrupted launch left behind."""
        agent_args = ["--agent", ORCA_AGENTS[lead.agent], *self._model_args(lead), "--surface", "chat", "--prompt", prompt]
        self._ensure_repo(repo_path)
        worktree_id = self._find_workspace(repo_path, issue.number)
        if worktree_id is not None:
            open_chat = self._open_chat(worktree_id)
            if open_chat is not None:
                return OrcaSession(open_chat, worktree_id)
            result = self._call(["agent", "launch", "--worktree", f"id:{worktree_id}", *agent_args])
        else:
            result = self._call(
                [
                    "worktree", "create", "--repo", f"path:{repo_path}", "--name", f"baton-{issue.number}",
                    "--issue", str(issue.number), "--no-parent", *agent_args,
                ]
            )
            worktree = result.get("worktree")
            worktree_id = str(worktree.get("id") or "") if isinstance(worktree, dict) else ""
        session_id = _launched_session_id(result)
        if not session_id or not worktree_id:
            raise ExternalCommandError([self._bin, "launch", f"#{issue.number}"], 1, "Orca가 채팅 세션 id를 돌려주지 않았습니다")
        self._name_workspace(worktree_id, f"#{issue.number} {issue.title}")
        return OrcaSession(session_id, worktree_id)

    def _name_workspace(self, worktree_id: str, name: str) -> None:
        try:
            self._call(["worktree", "set", "--worktree", f"id:{worktree_id}", "--display-name", name])
        except ExternalCommandError:
            return

    def send(self, session_id: str, text: str) -> None:
        self._call(["agent", "send", session_id, text])

    def close(self, session: OrcaSession) -> str:
        """Remove the workspace, or keep it on the board as completed and return why it was kept."""
        selector = f"id:{session.worktree_id}"
        try:
            self._call(["worktree", "rm", "--worktree", selector, "--delete-branch"])
            return ""
        except ExternalCommandError as exc:
            worktrees = self._listed(["worktree", "list", "--limit", "1000"], "worktrees")
            if not any(worktree.get("id") == session.worktree_id for worktree in worktrees):
                return ""
            self._call(["worktree", "set", "--worktree", selector, "--workspace-status", "completed", "--comment", KEPT_COMMENT])
            return exc.stderr.strip()

    def current_workspace(self) -> dict[str, Any]:
        worktree = self._call(["worktree", "current"]).get("worktree")
        return worktree if isinstance(worktree, dict) else {}

    def show_pr(self, worktree_id: str, pr_number: int) -> None:
        self._call(["worktree", "set", "--worktree", f"id:{worktree_id}", "--pr", str(pr_number), "--workspace-status", "in-review"])

    def worktree_id_at(self, folder: Path) -> str | None:
        for worktree in self._listed(["worktree", "list", "--limit", "1000"], "worktrees"):
            if Path(str(worktree.get("path"))) == folder:
                return str(worktree.get("id"))
        return None

    def create_workspace(self, repo_path: Path, issue_number: int, title: str, branch: str) -> str:
        self._ensure_repo(repo_path)
        result = self._call(
            ["worktree", "create", "--repo", f"path:{repo_path}", "--name", f"ticket-{issue_number}", "--branch", branch, "--base-branch", "origin/main", "--issue", str(issue_number)]
        )
        worktree = result.get("worktree")
        if not isinstance(worktree, dict) or not worktree.get("path"):
            raise ExternalCommandError([self._bin, "worktree", "create"], 1, "Orca가 워크스페이스 폴더를 돌려주지 않았습니다")
        self._name_workspace(str(worktree.get("id")), f"#{issue_number} {title}")
        return str(worktree["path"])

    def chat_in(self, worktree_id: str) -> str | None:
        """Return the only chat living in a workspace; several chats leave no way to tell whose ticket it is."""
        agents = [agent for agent in self._listed(["agent", "list"], "agents") if agent.get("worktreeId") == worktree_id]
        chats = [str(agent["orcaSessionId"]) for agent in agents if agent.get("kind") == "chat" and agent.get("orcaSessionId")]
        return chats[0] if len(chats) == 1 else None

    def release(self, worktree_id: str) -> str:
        """Remove a finished workspace, but only mark it completed while a chat still lives in it."""
        if any(agent.get("worktreeId") == worktree_id for agent in self._listed(["agent", "list"], "agents")):
            self._call(["worktree", "set", "--worktree", f"id:{worktree_id}", "--workspace-status", "completed"])
            return ""
        return self.close(OrcaSession("", worktree_id))

    def link_current_workspace(self, issue_number: int, title: str) -> None:
        self._call(
            [
                "worktree", "set", "--worktree", "active", "--issue", str(issue_number),
                "--display-name", f"#{issue_number} {title}", "--workspace-status", "in-progress",
            ]
        )


def link_direct_workspace(repo: Path, number: int, title: str) -> str:
    try:
        OrcaClient().link_current_workspace(number, title)
    except ExternalCommandError as exc:
        return f"Orca 워크스페이스에 이슈를 연결하지 못했습니다: {exc.stderr.strip()}"
    return "이 Orca 워크스페이스에 이슈를 연결하고 이름을 바꿨습니다."

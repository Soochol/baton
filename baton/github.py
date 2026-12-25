from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence
from urllib.parse import quote

from baton.config import MATT_MODE, ORCA_LABEL, PLAIN_MODE, POTETO_MODE, lead_label


class CommandResult(Protocol):
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], Path | None], CommandResult]


class ExternalCommandError(RuntimeError):
    def __init__(self, cmd: Sequence[str], returncode: int, stderr: str) -> None:
        self.cmd = list(cmd)
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"명령 실패 ({returncode}): {' '.join(cmd)}\n{stderr.strip()}")


def default_runner(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=False,
    )


BATON_LABELS: list[tuple[str, str, str]] = [
    ("baton:ready", "0E8A16", "baton: 접수 대기"),
    ("baton:impl", "1D76DB", "baton: 구현 진행"),
    ("baton:direct", "0052CC", "baton 밖: 대화 중인 세션이 직접 구현 중"),
    ("baton:land", "0E7490", "baton: 세션이 넘김, 머지를 기다려 마무리한다"),
    ("baton:verify", "5319E7", "baton: 검증 진행"),
    ("baton:review", "FBCA04", "baton: 리뷰 진행"),
    ("baton:ship-wait", "006B75", "baton: PR 준비됨, 사람 머지 대기"),
    ("baton:merged", "6F42C1", "baton: PR 머지 완료"),
    ("baton:followup", "C5DEF5", "baton: 리뷰 후속 개선"),
    ("baton:needs-you", "D93F0B", "baton: 사람 차례"),
    ("baton:human", "B60205", "baton: 사람 개입 필요"),
    ("baton:notes", "FEF2C0", "baton: 사람이 알 것이 있음, 확인하면 뗀다"),
]

LEAD_LABELS: list[tuple[str, str, str]] = [
    (lead_label("claude"), "D4C5F9", "baton: poteto 리드를 claude로"),
    (lead_label("agy"), "BFD4F2", "baton: poteto 리드를 agy로"),
    (lead_label(POTETO_MODE), "FEF2C0", "baton: poteto-mode 세션으로"),
    (lead_label(MATT_MODE), "C2E0C6", "baton: Matt Pocock 스킬 세션으로"),
    (lead_label(PLAIN_MODE), "EDEDED", "baton: 방법론 없는 세션으로"),
]

BATON_LABELS: list[tuple[str, str, str]] = [*BATON_LABELS, *LEAD_LABELS, (ORCA_LABEL, "0B7285", "baton: 세션을 Herdr 대신 Orca에 띄움")]


@dataclass(frozen=True)
class IssueRef:
    number: int
    url: str
    held_reason: str = ""


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    author: str
    labels: list[str]
    state: str
    url: str
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class IssueProgress:
    state: str
    state_reason: str
    labels: list[str]
    closed_at: str = ""


@dataclass(frozen=True)
class Comment:
    id: int
    body: str
    author: str = ""


@dataclass(frozen=True)
class RepoInfo:
    name_with_owner: str
    default_branch: str
    visibility: str


@dataclass(frozen=True)
class RequiredChecksResult:
    checks: list[str]
    reason: str
    protection_forbidden: bool = False


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    state: str
    head_ref: str
    head_oid: str
    base_ref: str = "main"
    title: str = ""
    merge_commit_oid: str = ""
    mergeable: str = ""
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckRunInfo:
    name: str
    status: str
    conclusion: str
    details_url: str = ""
    workflow_name: str = ""
    started_at: str = ""
    completed_at: str = ""


@dataclass(frozen=True)
class PrChecks:
    head_oid: str
    checks: list[CheckRunInfo]


_ISSUE_URL_RE = re.compile(r"/issues/(\d+)\s*$")
_PR_URL_RE = re.compile(r"/pull/(\d+)\s*$")
_JOB_URL_RE = re.compile(r"/actions/runs/\d+/job/(\d+)")
_RUN_URL_RE = re.compile(r"/actions/runs/(\d+)")


def extract_job_id(details_url: str) -> str | None:
    match = _JOB_URL_RE.search(details_url or "")
    return match.group(1) if match else None


def extract_run_id(details_url: str) -> str | None:
    match = _RUN_URL_RE.search(details_url or "")
    return match.group(1) if match else None


def parse_iso_utc(raw: str) -> datetime | None:
    """Parse an ISO 8601 timestamp string into a UTC-aware datetime."""
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class GitHubClient:
    def __init__(self, runner: Runner = default_runner) -> None:
        self._runner = runner

    def _run(self, args: list[str], cwd: Path | None = None) -> str:
        cmd = ["gh", *args]
        res = self._runner(cmd, cwd)
        if res.returncode != 0:
            raise ExternalCommandError(cmd, res.returncode, res.stderr)
        return res.stdout

    def _run_json(self, args: list[str], cwd: Path | None = None) -> Any:
        out = self._run(args, cwd)
        if not out.strip():
            return None
        return json.loads(out)

    def resolve_repo_slug(self, repo_path: Path) -> str:
        data = self._run_json(["repo", "view", "--json", "nameWithOwner"], cwd=repo_path)
        if not isinstance(data, dict) or not data.get("nameWithOwner"):
            raise ExternalCommandError(["gh", "repo", "view"], 1, f"저장소 이름을 찾을 수 없습니다: {repo_path}")
        return str(data["nameWithOwner"])

    def check_auth(self) -> tuple[bool, str]:
        res = self._runner(["gh", "auth", "status"], None)
        if res.returncode == 0:
            return True, ""
        msg = (res.stderr or res.stdout or "").strip()
        return False, msg or f"종료 코드 {res.returncode}"

    def get_repo_info(self, repo_path: Path) -> RepoInfo:
        data = self._run_json(["repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility"], cwd=repo_path)
        if not isinstance(data, dict) or not data.get("nameWithOwner"):
            raise ExternalCommandError(["gh", "repo", "view"], 1, f"저장소 정보를 읽을 수 없습니다: {repo_path}")
        ref = data.get("defaultBranchRef")
        default_branch = str(ref["name"]) if isinstance(ref, dict) and ref.get("name") else "main"
        visibility = str(data.get("visibility") or "").upper()
        return RepoInfo(
            name_with_owner=str(data["nameWithOwner"]),
            default_branch=default_branch,
            visibility=visibility,
        )

    @staticmethod
    def _extract_protection_checks(data: Any) -> list[str]:
        if not isinstance(data, dict):
            return []
        rsc = data.get("required_status_checks")
        if not isinstance(rsc, dict):
            return []
        out: list[str] = []
        seen: set[str] = set()
        contexts = rsc.get("contexts")
        if isinstance(contexts, list):
            for item in contexts:
                if isinstance(item, str) and item.strip() and item not in seen:
                    seen.add(item)
                    out.append(item)
        checks = rsc.get("checks")
        if isinstance(checks, list):
            for item in checks:
                if isinstance(item, dict):
                    ctx = item.get("context")
                    if isinstance(ctx, str) and ctx.strip() and ctx not in seen:
                        seen.add(ctx)
                        out.append(ctx)
        return out

    @staticmethod
    def _extract_rules_checks(data: Any) -> list[str]:
        if not isinstance(data, list):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for rule in data:
            if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
                continue
            params = rule.get("parameters")
            if not isinstance(params, dict):
                continue
            raw_checks = params.get("required_status_checks")
            if isinstance(raw_checks, list):
                for item in raw_checks:
                    if isinstance(item, dict):
                        ctx = item.get("context")
                        if isinstance(ctx, str) and ctx.strip() and ctx not in seen:
                            seen.add(ctx)
                            out.append(ctx)
            raw_contexts = params.get("contexts")
            if isinstance(raw_contexts, list):
                for ctx in raw_contexts:
                    if isinstance(ctx, str) and ctx.strip() and ctx not in seen:
                        seen.add(ctx)
                        out.append(ctx)
        return out

    @staticmethod
    def _is_forbidden_response(res: CommandResult) -> bool:
        if res.returncode == 0:
            return False
        text = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
        lower = text.lower()
        return (
            "403" in text
            or "upgrade to github pro" in lower
            or "forbidden" in lower
            or "must have admin rights" in lower
        )

    @staticmethod
    def _summarize_api_failure(res: CommandResult) -> str:
        text = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
        lower = text.lower()
        if "403" in text or "upgrade to github pro" in lower or "forbidden" in lower or "must have admin rights" in lower:
            return "GitHub API 권한 제한(403: 비공개 무료 플랜 등)"
        if "404" in text or "not found" in lower or "branch not protected" in lower:
            return "브랜치 보호 규칙 없음(404)"
        return text.splitlines()[0].strip() if text else f"API 오류({res.returncode})"

    def inspect_required_status_checks(self, repo: str, branch: str) -> RequiredChecksResult:
        encoded_branch = quote(branch, safe="")
        prot_res = self._runner(["gh", "api", f"repos/{repo}/branches/{encoded_branch}/protection"], None)
        prot_forbidden = self._is_forbidden_response(prot_res)
        if prot_res.returncode == 0 and prot_res.stdout.strip():
            try:
                prot_data = json.loads(prot_res.stdout)
            except json.JSONDecodeError:
                prot_data = None
            checks = self._extract_protection_checks(prot_data)
            if checks:
                return RequiredChecksResult(checks, "protection", False)

        rules_res = self._runner(["gh", "api", f"repos/{repo}/rules/branches/{encoded_branch}"], None)
        if rules_res.returncode == 0 and rules_res.stdout.strip():
            try:
                rules_data = json.loads(rules_res.stdout)
            except json.JSONDecodeError:
                rules_data = None
            checks = self._extract_rules_checks(rules_data)
            if checks:
                return RequiredChecksResult(checks, "rules", prot_forbidden)
            if prot_forbidden:
                return RequiredChecksResult([], self._summarize_api_failure(prot_res), True)
            return RequiredChecksResult([], f"기본 브랜치 '{branch}'에 필수 상태 검사가 설정되어 있지 않음", False)

        if prot_res.returncode == 0:
            return RequiredChecksResult([], f"기본 브랜치 '{branch}'에 필수 상태 검사가 설정되어 있지 않음", False)
        if prot_forbidden:
            return RequiredChecksResult([], self._summarize_api_failure(prot_res), True)
        return RequiredChecksResult([], self._summarize_api_failure(rules_res), False)

    def get_required_status_checks(self, repo: str, branch: str) -> tuple[list[str], str]:
        result = self.inspect_required_status_checks(repo, branch)
        return result.checks, result.reason

    def get_repo_owner(self, repo: str) -> str:
        data = self._run_json(["repo", "view", repo, "--json", "owner"])
        if isinstance(data, dict):
            owner = data.get("owner")
            if isinstance(owner, dict) and owner.get("login"):
                return str(owner["login"])
        return repo.split("/", 1)[0]

    def get_default_branch(self, repo: str) -> str:
        data = self._run_json(["repo", "view", repo, "--json", "defaultBranchRef"])
        if isinstance(data, dict):
            ref = data.get("defaultBranchRef")
            if isinstance(ref, dict) and ref.get("name"):
                return str(ref["name"])
        return "main"

    def list_labels(self, repo: str) -> list[str]:
        data = self._run_json(["label", "list", "-R", repo, "--limit", "200", "--json", "name"])
        if not isinstance(data, list):
            return []
        return [str(item["name"]) for item in data if isinstance(item, dict) and "name" in item]

    def create_label(self, repo: str, name: str, color: str, description: str) -> None:
        self._run(["label", "create", name, "-R", repo, "--color", color, "--description", description])

    def ensure_label(self, repo: str, name: str) -> None:
        if name in self.list_labels(repo):
            return
        _, color, description = next(label for label in BATON_LABELS if label[0] == name)
        self.create_label(repo, name, color, description)

    def ensure_labels(self, repo: str) -> tuple[list[str], list[str]]:
        existing = set(self.list_labels(repo))
        created: list[str] = []
        skipped: list[str] = []
        for name, color, desc in BATON_LABELS:
            if name in existing:
                skipped.append(name)
            else:
                self.create_label(repo, name, color, desc)
                created.append(name)
        return created, skipped

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: Sequence[str] = (),
    ) -> IssueRef:
        args = ["issue", "create", "-R", repo, "--title", title, "--body", body]
        for label in labels:
            args.extend(["--label", label])
        out = self._run(args).strip()
        match = _ISSUE_URL_RE.search(out)
        if not match:
            raise ExternalCommandError(["gh", *args], 1, f"생성된 이슈 번호를 파싱할 수 없습니다: {out!r}")
        return IssueRef(number=int(match.group(1)), url=out.splitlines()[-1].strip())

    def close_issue(self, repo: str, number: int) -> None:
        self._run(["issue", "close", str(number), "-R", repo])

    def assign_issue(self, repo: str, number: int, assignee: str) -> None:
        self._run(["issue", "edit", str(number), "-R", repo, "--add-assignee", assignee])

    def list_issue_threads(self, repo: str, *, label: str, limit: int = 1000) -> list[tuple[int, str, list[str]]]:
        data = self._run_json(
            ["issue", "list", "-R", repo, "--state", "all", "--limit", str(limit), "--label", label, "--json", "number,title,comments"]
        )
        if not isinstance(data, list):
            return []
        threads: list[tuple[int, str, list[str]]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            comments = item.get("comments") or []
            bodies = [str(comment.get("body", "")) for comment in comments if isinstance(comment, dict)]
            threads.append((int(item["number"]), str(item.get("title", "")), bodies))
        return threads

    @staticmethod
    def _parse_issue(raw: dict[str, Any]) -> Issue:
        author_obj = raw.get("author")
        author = str(author_obj.get("login", "")) if isinstance(author_obj, dict) else str(author_obj or "")
        labels_raw = raw.get("labels", [])
        labels: list[str] = []
        if isinstance(labels_raw, list):
            for item in labels_raw:
                if isinstance(item, dict) and "name" in item:
                    labels.append(str(item["name"]))
                elif isinstance(item, str):
                    labels.append(item)
        return Issue(
            number=int(raw["number"]),
            title=str(raw.get("title", "")),
            body=str(raw.get("body", "")),
            author=author,
            labels=labels,
            state=str(raw.get("state", "OPEN")),
            url=str(raw.get("url", "")),
            created_at=str(raw.get("createdAt", "")),
            updated_at=str(raw.get("updatedAt", "")),
        )

    def list_issues(
        self,
        repo: str,
        *,
        labels: Sequence[str] = (),
        state: str = "open",
        limit: int = 100,
    ) -> list[Issue]:
        args = [
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            state,
            "--limit",
            str(limit),
            "--json",
            "number,title,body,author,labels,state,url,createdAt,updatedAt",
        ]
        for label in labels:
            args.extend(["--label", label])
        data = self._run_json(args)
        if not isinstance(data, list):
            return []
        return [self._parse_issue(item) for item in data if isinstance(item, dict)]

    def get_issue(self, repo: str, number: int) -> Issue:
        data = self._run_json(
            [
                "issue",
                "view",
                str(number),
                "-R",
                repo,
                "--json",
                "number,title,body,author,labels,state,url,createdAt,updatedAt",
            ]
        )
        if not isinstance(data, dict):
            raise ExternalCommandError(["gh", "issue", "view"], 1, f"이슈 #{number} 정보를 읽을 수 없습니다")
        return self._parse_issue(data)

    def get_issue_progress(self, repo: str, number: int) -> IssueProgress:
        data = self._run_json(["issue", "view", str(number), "-R", repo, "--json", "state,stateReason,labels,closedAt"])
        if not isinstance(data, dict):
            raise ExternalCommandError(["gh", "issue", "view"], 1, f"이슈 #{number} 정보를 읽을 수 없습니다")
        labels = [str(label.get("name", "")) for label in data.get("labels") or [] if isinstance(label, dict)]
        return IssueProgress(
            state=str(data.get("state") or ""),
            state_reason=str(data.get("stateReason") or ""),
            labels=labels,
            closed_at=str(data.get("closedAt") or ""),
        )

    def edit_issue_labels(
        self,
        repo: str,
        number: int,
        *,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
    ) -> None:
        if not add and not remove:
            return
        args = ["issue", "edit", str(number), "-R", repo]
        for label in add:
            args.extend(["--add-label", label])
        for label in remove:
            args.extend(["--remove-label", label])
        self._run(args)

    def list_comments(self, repo: str, number: int) -> list[Comment]:
        data = self._run_json(["api", "--method", "GET", f"repos/{repo}/issues/{number}/comments", "--paginate"])
        if not isinstance(data, list):
            return []
        comments: list[Comment] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            user = item.get("user")
            author = str(user.get("login", "")) if isinstance(user, dict) else ""
            comments.append(Comment(id=int(item["id"]), body=str(item.get("body", "")), author=author))
        return comments

    def add_comment(self, repo: str, number: int, body: str) -> int | None:
        data = self._run_json(
            ["api", "--method", "POST", f"repos/{repo}/issues/{number}/comments", "-f", f"body={body}"]
        )
        if isinstance(data, dict) and "id" in data:
            return int(data["id"])
        return None

    def update_comment(self, repo: str, comment_id: int, body: str) -> None:
        self._run(["api", "--method", "PATCH", f"repos/{repo}/issues/comments/{comment_id}", "-f", f"body={body}"])

    def get_latest_unlabeled_at(self, repo: str, number: int, label: str = "baton:human") -> str | None:
        """Return the latest created_at timestamp for an unlabeled event on the given label."""
        data = self._run_json(
            [
                "api",
                "--method",
                "GET",
                f"repos/{repo}/issues/{number}/timeline?per_page=100",
                "--paginate",
                "--slurp",
            ]
        )
        if not isinstance(data, list):
            return None
        events: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, list):
                events.extend(ev for ev in item if isinstance(ev, dict))
            elif isinstance(item, dict):
                events.append(item)

        best_dt: datetime | None = None
        best_raw: str | None = None
        for ev in events:
            if ev.get("event") != "unlabeled":
                continue
            lbl = ev.get("label")
            lbl_name = lbl.get("name") if isinstance(lbl, dict) else (lbl if isinstance(lbl, str) else "")
            if lbl_name != label:
                continue
            created_at = str(ev.get("created_at") or "").strip()
            dt = parse_iso_utc(created_at)
            if dt is None:
                continue
            if best_dt is None or dt > best_dt:
                best_dt = dt
                best_raw = created_at
        return best_raw

    @staticmethod
    def _parse_pr(raw: dict[str, Any]) -> PullRequest:
        merge_commit = raw.get("mergeCommit")
        merge_oid = str(merge_commit.get("oid", "")) if isinstance(merge_commit, dict) else ""
        return PullRequest(
            number=int(raw["number"]),
            url=str(raw.get("url", "")),
            state=str(raw.get("state", "")).upper(),
            head_ref=str(raw.get("headRefName", "")),
            head_oid=str(raw.get("headRefOid", "")),
            base_ref=str(raw.get("baseRefName", "main")),
            title=str(raw.get("title", "")),
            merge_commit_oid=merge_oid,
            mergeable=str(raw.get("mergeable") or "").upper(),
            labels=tuple(str(label.get("name", "")) for label in raw.get("labels") or [] if isinstance(label, dict)),
        )

    def create_pr(
        self,
        repo: str,
        *,
        head: str,
        base: str,
        title: str,
        body: str,
        cwd: Path | None = None,
    ) -> PullRequest:
        out = self._run(
            ["pr", "create", "-R", repo, "--head", head, "--base", base, "--title", title, "--body", body],
            cwd=cwd,
        ).strip()
        url = out.splitlines()[-1].strip() if out else ""
        match = _PR_URL_RE.search(url)
        pr_ref: str | int = int(match.group(1)) if match else url or head
        pr = self.get_pr(repo, pr_ref)
        if pr is not None:
            return pr
        if match:
            return PullRequest(number=int(match.group(1)), url=url, state="OPEN", head_ref=head, head_oid="")
        raise ExternalCommandError(["gh", "pr", "create"], 1, f"생성된 PR 정보를 확인할 수 없습니다: {out!r}")

    def get_pr(self, repo: str, pr_ref: str | int) -> PullRequest | None:
        cmd = [
            "gh",
            "pr",
            "view",
            str(pr_ref),
            "-R",
            repo,
            "--json",
            "number,url,state,headRefName,headRefOid,baseRefName,title,mergeCommit,mergeable,labels",
        ]
        res = self._runner(cmd, None)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        data = json.loads(res.stdout)
        if not isinstance(data, dict):
            return None
        return self._parse_pr(data)

    def find_pr_for_branch(self, repo: str, branch: str, *, state: str = "all") -> PullRequest | None:
        data = self._run_json(
            [
                "pr",
                "list",
                "-R",
                repo,
                "--head",
                branch,
                "--state",
                state,
                "--json",
                "number,url,state,headRefName,headRefOid,baseRefName,title,mergeCommit,mergeable",
            ]
        )
        if not isinstance(data, list) or not data:
            return None
        prs = [self._parse_pr(item) for item in data if isinstance(item, dict)]
        if not prs:
            return None
        priority = {"OPEN": 0, "MERGED": 1, "CLOSED": 2}
        prs.sort(key=lambda p: (priority.get(p.state, 3), -p.number))
        return prs[0]

    def add_pr_label(self, repo: str, number: int, label: str) -> None:
        self._run(["pr", "edit", str(number), "-R", repo, "--add-label", label])

    def merge_pr(self, repo: str, number: int, *, head: str) -> None:
        self._run(["pr", "merge", str(number), "-R", repo, "--squash", "--match-head-commit", head])

    def get_pr_diff(self, repo: str, pr_ref: str | int) -> str:
        return self._run(["pr", "diff", str(pr_ref), "-R", repo])

    def get_pr_checks(self, repo: str, pr_ref: str | int) -> PrChecks | None:
        cmd = [
            "gh",
            "pr",
            "view",
            str(pr_ref),
            "-R",
            repo,
            "--json",
            "headRefOid,statusCheckRollup",
        ]
        res = self._runner(cmd, None)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        head_oid = str(data.get("headRefOid", ""))
        raw_rollup = data.get("statusCheckRollup")
        checks: list[CheckRunInfo] = []
        if isinstance(raw_rollup, list):
            for item in raw_rollup:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or item.get("context") or "")
                if not name:
                    continue
                if "status" in item:
                    status = str(item.get("status") or "").upper()
                    conclusion = str(item.get("conclusion") or "").upper()
                    started_at = str(item.get("startedAt") or "")
                    completed_at = str(item.get("completedAt") or "")
                else:
                    state = str(item.get("state") or "").upper()
                    if state == "SUCCESS":
                        status, conclusion = "COMPLETED", "SUCCESS"
                    elif state in ("FAILURE", "ERROR"):
                        status, conclusion = "COMPLETED", "FAILURE"
                    else:
                        status, conclusion = "IN_PROGRESS", ""
                    started_at = str(item.get("startedAt") or item.get("createdAt") or "")
                    completed_at = str(item.get("completedAt") or "")
                checks.append(
                    CheckRunInfo(
                        name=name,
                        status=status,
                        conclusion=conclusion,
                        details_url=str(item.get("detailsUrl") or item.get("targetUrl") or ""),
                        workflow_name=str(item.get("workflowName") or ""),
                        started_at=started_at,
                        completed_at=completed_at,
                    )
                )
        return PrChecks(head_oid=head_oid, checks=checks)

    def get_job_failed_log(self, repo: str, job_id: str) -> str | None:
        res = self._runner(
            ["gh", "run", "view", "--job", str(job_id), "--log-failed", "-R", repo],
            None,
        )
        if res.returncode != 0:
            return None
        return res.stdout

    def rerun_failed(self, repo: str, run_id: str) -> None:
        self._run(["run", "rerun", str(run_id), "--failed", "-R", repo])


class GitClient:
    def __init__(self, runner: Runner = default_runner) -> None:
        self._runner = runner

    def _run(self, args: list[str], cwd: Path) -> str:
        cmd = ["git", *args]
        res = self._runner(cmd, cwd)
        if res.returncode != 0:
            raise ExternalCommandError(cmd, res.returncode, res.stderr)
        return res.stdout

    def fetch(self, repo_path: Path, remote: str = "origin") -> None:
        self._run(["fetch", remote], cwd=repo_path)

    def fetch_branch(self, repo_path: Path, branch: str, remote: str = "origin") -> None:
        refspec = f"refs/heads/{branch}:refs/remotes/{remote}/{branch}"
        self._run(["fetch", remote, refspec], cwd=repo_path)

    def is_git_repo(self, repo_path: Path) -> Path | None:
        res = self._runner(["git", "rev-parse", "--show-toplevel"], repo_path)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return Path(res.stdout.strip()).resolve()

    def get_remote_url(self, repo_path: Path, remote: str = "origin") -> str | None:
        res = self._runner(["git", "remote", "get-url", remote], repo_path)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return res.stdout.strip()

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        ref = self._branch_ref(branch)
        cmd = ["git", "show-ref", "--verify", "--quiet", ref]
        res = self._runner(cmd, repo_path)
        if res.returncode == 0:
            return True
        if res.returncode == 1:
            return False
        raise ExternalCommandError(cmd, res.returncode, res.stderr)

    def remote_file_exists(self, repo_path: Path, ref: str, file_path: str) -> bool:
        res = self._runner(["git", "cat-file", "-e", f"{ref}:{file_path}"], repo_path)
        return res.returncode == 0

    def create_temp_worktree(self, repo_path: Path, worktree_path: Path, base: str) -> None:
        self._runner(["git", "worktree", "prune"], repo_path)
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        self._run(["worktree", "add", "--detach", str(worktree_path), base], cwd=repo_path)

    def prune_worktrees(self, repo_path: Path) -> None:
        self._runner(["git", "worktree", "prune"], repo_path)

    def commit_files(self, worktree_path: Path, files: Sequence[str], message: str) -> None:
        self._run(["add", "--", *files], cwd=worktree_path)
        self._run(["commit", "-m", message], cwd=worktree_path)

    def worktree_exists(self, repo_path: Path, worktree_path: Path) -> bool:
        if not worktree_path.exists():
            return False
        target = str(worktree_path.resolve())
        res = self._runner(["git", "worktree", "list", "--porcelain"], repo_path)
        if res.returncode != 0:
            return (worktree_path / ".git").exists()
        for line in res.stdout.splitlines():
            if line.startswith("worktree "):
                wt = line[len("worktree ") :].strip()
                if str(Path(wt).resolve()) == target:
                    return True
        return False

    def ensure_worktree(
        self,
        repo_path: Path,
        worktree_path: Path,
        branch: str,
        base: str = "origin/main",
    ) -> bool:
        if self.worktree_exists(repo_path, worktree_path):
            return False

        if worktree_path.exists():
            if worktree_path.is_dir() and not any(worktree_path.iterdir()):
                worktree_path.rmdir()
            else:
                raise ExternalCommandError(
                    ["git", "worktree", "add"],
                    1,
                    f"worktree 경로가 비어 있지 않은 비-worktree 디렉토리입니다: {worktree_path}",
                )

        self._runner(["git", "worktree", "prune"], repo_path)
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        if base.startswith("origin/"):
            self.fetch(repo_path, "origin")

        branch_check = self._runner(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo_path)
        if branch_check.returncode == 0:
            self._run(["worktree", "add", str(worktree_path), branch], cwd=repo_path)
        else:
            self._run(["worktree", "add", "--no-track", "-b", branch, str(worktree_path), base], cwd=repo_path)
        return True

    def remove_worktree(self, repo_path: Path, worktree_path: Path) -> None:
        if worktree_path.exists():
            res = self._runner(["git", "worktree", "remove", str(worktree_path)], repo_path)
            if res.returncode != 0:
                self._run(["worktree", "remove", "--force", str(worktree_path)], cwd=repo_path)
        self._run(["worktree", "prune"], cwd=repo_path)

    def delete_local_branch(self, repo_path: Path, branch: str) -> None:
        check = self._runner(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo_path)
        if check.returncode == 0:
            self._run(["branch", "-D", branch], cwd=repo_path)

    @staticmethod
    def _branch_ref(branch: str) -> str:
        return branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"

    def remote_branch_exists(
        self,
        repo_path: Path,
        branch: str,
        remote: str = "origin",
        *,
        raise_on_error: bool = False,
    ) -> bool:
        ref = self._branch_ref(branch)
        cmd = ["git", "ls-remote", "--heads", remote, ref]
        res = self._runner(cmd, repo_path)
        if res.returncode != 0:
            if raise_on_error:
                raise ExternalCommandError(cmd, res.returncode, res.stderr)
            return False
        return bool(res.stdout.strip())

    def delete_remote_branch(self, repo_path: Path, branch: str, remote: str = "origin") -> None:
        ref = self._branch_ref(branch)
        res = self._runner(["git", "push", remote, "--delete", ref], repo_path)
        if res.returncode != 0:
            if not self.remote_branch_exists(repo_path, branch, remote=remote):
                return
            raise ExternalCommandError(["git", "push", remote, "--delete", ref], res.returncode, res.stderr)

    def main_checkout(self, folder: Path) -> Path:
        common_dir = self._run(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=folder).strip()
        return Path(common_dir).parent

    def start_branch(self, folder: Path, branch: str, base: str = "origin/main") -> None:
        self._run(["switch", "--no-track", "-c", branch, base], cwd=folder)

    def has_branch(self, repo_path: Path, branch: str) -> bool:
        return self._runner(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo_path).returncode == 0

    def current_branch(self, folder: Path) -> str:
        return self._run(["branch", "--show-current"], cwd=folder).strip()

    def linked_worktree(self, folder: Path) -> Path | None:
        """Return the worktree holding `folder`, or None when it is the repository's main checkout."""
        out = self._run(["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"], cwd=folder)
        top, git_dir, common_dir = out.splitlines()[:3]
        return None if git_dir == common_dir else Path(top)

    def remove_clean_worktree(self, repo_path: Path, worktree_path: Path) -> str:
        """Remove a worktree without forcing; return why git refused, or an empty string."""
        res = self._runner(["git", "worktree", "remove", str(worktree_path)], repo_path)
        return "" if res.returncode == 0 else (res.stderr.strip() or f"종료 코드 {res.returncode}")

    def delete_branch_at(self, repo_path: Path, branch: str, sha: str) -> None:
        """Delete a local branch only while it still points at `sha` and no worktree has it checked out."""
        tip = self._runner(["git", "rev-parse", "--verify", "--quiet", self._branch_ref(branch)], repo_path)
        if tip.returncode == 0 and tip.stdout.strip() == sha:
            self._runner(["git", "branch", "-D", branch], repo_path)

    def delete_remote_branch_at(self, repo_path: Path, branch: str, sha: str, remote: str = "origin") -> None:
        """Delete a remote branch only while it still points at `sha`; an already deleted branch is fine."""
        ref = self._branch_ref(branch)
        res = self._runner(["git", "push", f"--force-with-lease={ref}:{sha}", remote, f":{ref}"], repo_path)
        if res.returncode != 0 and self._run(["ls-remote", "--heads", remote, ref], cwd=repo_path).startswith(sha):
            raise ExternalCommandError(["git", "push", remote, "--delete", ref], res.returncode, res.stderr)

    def is_dirty(self, worktree_path: Path) -> bool:
        return bool(self._run(["status", "--porcelain"], cwd=worktree_path).strip())

    def push_branch(self, worktree_path: Path, branch: str, remote: str = "origin") -> None:
        self._run(["push", "-u", remote, branch], cwd=worktree_path)

    def push_ref(self, worktree_path: Path, local_ref: str, remote_ref: str, remote: str = "origin") -> None:
        self._run(["push", remote, f"{local_ref}:{remote_ref}"], cwd=worktree_path)

    def head_sha(self, worktree_path: Path) -> str:
        return self._run(["rev-parse", "HEAD"], cwd=worktree_path).strip()

    def changed_files_against_base(self, worktree_path: Path, base_branch: str) -> list[str]:
        self._run(["fetch", "origin", base_branch], cwd=worktree_path)
        out = self._run(
            ["-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", f"origin/{base_branch}...HEAD"],
            cwd=worktree_path,
        )
        return [line.strip() for line in out.splitlines() if line.strip()]

    def is_ancestor(self, worktree_path: Path, ancestor: str, descendant: str) -> bool:
        res = self._runner(["git", "merge-base", "--is-ancestor", ancestor, descendant], worktree_path)
        return res.returncode == 0

    def is_only_base_merge(
        self,
        worktree_path: Path,
        prev_head: str,
        new_head: str,
        base_ref: str,
    ) -> bool:
        if not prev_head or not new_head or prev_head == new_head:
            return False
        res = self._runner(["git", "log", "--format=%H%x20%P", f"{prev_head}..{new_head}"], worktree_path)
        if res.returncode != 0:
            return False

        non_base_commits: list[tuple[str, list[str]]] = []
        for raw_line in res.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split()
            commit_sha = parts[0]
            parents = parts[1:]
            if self.is_ancestor(worktree_path, commit_sha, base_ref):
                continue
            non_base_commits.append((commit_sha, parents))

        if len(non_base_commits) != 1:
            return False
        _, parents = non_base_commits[0]
        if len(parents) != 2:
            return False
        p0, p1 = parents
        return (self._sha_matches(p0, prev_head) and self.is_ancestor(worktree_path, p1, base_ref)) or (
            self._sha_matches(p1, prev_head) and self.is_ancestor(worktree_path, p0, base_ref)
        )

    @staticmethod
    def _sha_matches(a: str, b: str) -> bool:
        sa = a.strip().lower()
        sb = b.strip().lower()
        if not sa or not sb:
            return False
        if sa == sb:
            return True
        return min(len(sa), len(sb)) >= 7 and (sa.startswith(sb) or sb.startswith(sa))

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from baton.config import ConfigError, LeadConfig, lead_for_labels, lead_label, load_repo_config
from baton.github import GitHubClient, IssueRef

VALID_KINDS = ("bug", "feature", "chore")
VALID_SIZES = ("S", "M", "L")
REQUIRED_SECTIONS = ("종류", "목표", "수락 기준", "크기", "위험")
KNOWN_SECTIONS = ("종류", "목표", "수락 기준", "결정", "범위 밖", "관련 위치", "재현", "크기", "위험")

_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[[ xX]\]\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


@dataclass(frozen=True)
class ParsedIssue:
    title: str | None
    kind: str
    goal: str
    acceptance_criteria: list[str]
    decisions: str
    out_of_scope: str
    locations: str
    repro: str
    size: str
    risk: str
    body: str


@dataclass(frozen=True)
class LintResult:
    ok: bool
    errors: list[str]
    issue: ParsedIssue | None = None


def _parse_markdown(text: str) -> tuple[str | None, dict[str, str], list[str], str]:
    lines = text.splitlines()
    title: str | None = None
    body_start = 0

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# ") and not stripped.startswith("## "):
            title = stripped[2:].strip() or None
            body_start = idx + 1
        break

    sections: dict[str, list[str]] = {}
    duplicates: list[str] = []
    current_section: str | None = None
    in_fence = False
    fence_char = ""

    for line in lines[body_start:]:
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
            elif marker[0] == fence_char:
                in_fence = False
                fence_char = ""

        if not in_fence and line.startswith("## ") and not line.startswith("### "):
            heading = line[3:].strip()
            if heading in sections:
                duplicates.append(heading)
            else:
                sections[heading] = []
            current_section = heading
            continue

        if current_section is not None:
            sections[current_section].append(line)

    joined = {name: "\n".join(buf).strip() for name, buf in sections.items()}
    body = "\n".join(lines[body_start:]).lstrip("\n")
    return title, joined, duplicates, body


def lint_issue(text: str, *, allowed_risks: Sequence[str] | None = None) -> LintResult:
    title, sections, duplicates, body = _parse_markdown(text)
    errors: list[str] = []

    for dup in duplicates:
        errors.append(f"중복된 절이 있습니다: '## {dup}'")

    for sec in REQUIRED_SECTIONS:
        if sec not in sections:
            errors.append(f"필수 절이 없습니다: '## {sec}'")

    kind = sections.get("종류", "").strip()
    if "종류" in sections and kind not in VALID_KINDS:
        errors.append(f"'종류'는 {', '.join(VALID_KINDS)} 중 하나여야 합니다 (현재: {kind!r})")

    goal = sections.get("목표", "").strip()
    if "목표" in sections and not goal:
        errors.append("'목표' 절이 비어 있습니다")

    criteria_raw = sections.get("수락 기준", "")
    criteria: list[str] = []
    for line in criteria_raw.splitlines():
        m = _CHECKBOX_RE.match(line)
        if m:
            criteria.append(m.group(1).strip())
    if "수락 기준" in sections and not criteria:
        errors.append("'수락 기준'에 '- [ ] ...' 항목이 하나 이상 있어야 합니다")

    repro = sections.get("재현", "").strip()
    if kind == "bug":
        if "재현" not in sections:
            errors.append("'종류'가 bug일 때는 '## 재현' 절이 필수입니다")
        elif not repro or repro == "(bug만 필수)":
            errors.append("'종류'가 bug일 때는 '## 재현' 절이 비어 있으면 안 됩니다")

    size = sections.get("크기", "").strip()
    if "크기" in sections and size not in VALID_SIZES:
        errors.append(f"'크기'는 {', '.join(VALID_SIZES)} 중 하나여야 합니다 (현재: {size!r})")

    risk = sections.get("위험", "").strip()
    if "위험" in sections:
        if not risk:
            errors.append("'위험' 절이 비어 있습니다")
        elif allowed_risks is not None and risk != "없음" and risk not in allowed_risks:
            allowed_str = ", ".join(["없음", *allowed_risks])
            errors.append(f"'위험'은 {allowed_str} 중 하나여야 합니다 (현재: {risk!r})")

    if errors:
        return LintResult(ok=False, errors=errors, issue=None)

    parsed = ParsedIssue(
        title=title,
        kind=kind,
        goal=goal,
        acceptance_criteria=criteria,
        decisions=sections.get("결정", "").strip(),
        out_of_scope=sections.get("범위 밖", "").strip(),
        locations=sections.get("관련 위치", "").strip(),
        repro=repro,
        size=size,
        risk=risk,
        body=body.strip(),
    )
    return LintResult(ok=True, errors=[], issue=parsed)


def _is_repo_slug(value: str) -> bool:
    if Path(value).expanduser().exists():
        return False
    parts = value.split("/")
    return len(parts) == 2 and all(parts) and not value.startswith((".", "/", "~"))


def resolve_repo_target(gh: GitHubClient, repo_arg: str) -> tuple[str, list[str] | None]:
    if _is_repo_slug(repo_arg):
        return repo_arg, None

    repo_path = Path(repo_arg).expanduser().resolve()
    if not repo_path.exists():
        raise ConfigError(f"저장소 경로가 없습니다: {repo_path}")
    allowed_risks: list[str] | None = None
    if (repo_path / "baton.toml").exists():
        allowed_risks = load_repo_config(repo_path).issue_risks
    slug = gh.resolve_repo_slug(repo_path)
    return slug, allowed_risks


def create_issue_from_file(
    gh: GitHubClient,
    repo_arg: str,
    file_path: Path,
    *,
    title: str | None = None,
    lead: Sequence[str] = (),
    hold: bool = False,
) -> tuple[IssueRef, LintResult]:
    text = file_path.read_text(encoding="utf-8")
    repo_slug, allowed_risks = resolve_repo_target(gh, repo_arg)
    result = lint_issue(text, allowed_risks=allowed_risks)
    if not result.ok or result.issue is None:
        return IssueRef(number=0, url=""), result

    effective_title = (title or result.issue.title or "").strip()
    if not effective_title:
        return (
            IssueRef(number=0, url=""),
            LintResult(ok=False, errors=["이슈 제목이 없습니다. 파일 첫 줄 '# 제목' 또는 --title을 지정하세요."]),
        )

    labels = ["h:followup" if hold else "h:ready", *(lead_label(value) for value in lead)]
    try:
        lead_for_labels(LeadConfig(), labels)
    except ConfigError as exc:
        return IssueRef(number=0, url=""), LintResult(ok=False, errors=[str(exc)])
    ref = gh.create_issue(repo_slug, effective_title, result.issue.body, labels=labels)
    return ref, result

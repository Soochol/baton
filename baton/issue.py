from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Sequence

from baton.config import FLOW_LABEL_MODES, PLAIN_MODE, POTETO_MODE, RUNNER_LABELS, ConfigError, LeadConfig, lead_for_labels, lead_label, load_repo_config
from baton.github import ExternalCommandError, GitHubClient, Issue, IssueRef

VALID_KINDS = ("bug", "feature", "chore")
TITLE_LIMIT = 20
VALID_SIZES = ("S", "M", "L")
SMALL_SIZE = "S"
LARGE_SIZE = "L"
NO_RISK = "없음"
REQUIRED_SECTIONS = ("종류", "목표", "수락 기준", "크기", "위험")
PREDECESSOR_SECTION = "선행"
ORIGIN_SECTION = "출처"
MAX_FOLLOWUP_DEPTH = 3
ORIGIN_PLACEHOLDER = "(선택) 이 이슈를 남긴 이슈 '- #번호' 한 줄. 세션이 issue create --from으로 채운다. 쓰지 않으면 절을 지운다"
PREDECESSOR_PLACEHOLDER = "(선택) 먼저 머지돼야 하는 같은 저장소 이슈를 한 줄에 '- #번호' 하나씩. baton은 이 이슈들이 머지되기 전에는 받지 않는다. 쓰지 않으면 절을 지운다"
REPRO_STATUSES = ("재현함:", "재현 전:", "재현 불필요:")
REPRO_PLACEHOLDER = "(bug만 필수. 첫 줄은 증상을 직접 봤는지 밝힌다. '재현함: 본 곳(origin/main 커밋과 명령·화면)'이면 아래에 절차를 적는다. 직접 돌려 보지 않았으면 '재현 전: 근거(사용자 보고, 코드 추적)와 의심 조건', 재현이 필요 없으면 '재현 불필요: 이유와 고친 뒤 확인 방법')"
TEMPLATE_SECTIONS: tuple[tuple[str, str], ...] = (
    ("종류", " | ".join(VALID_KINDS)),
    ("목표", "무엇이 잘못됐는지, 또는 무엇을 원하는지 한두 문장"),
    ("수락 기준", "- [ ] 남이 예/아니오로 판정할 수 있는 기준 — 증거: 통과로 칠 명령 출력, 전후 수치, 동작 확인 결과"),
    ("아는 정보와 제약", "(선택) 로그, 관련 이슈, \"repro first\"·\"동작 변화 없음\" 같은 제약. 쓰지 않으면 절을 지운다"),
    ("결정", "(선택) 이미 정한 것. 쓰지 않으면 절을 지운다"),
    ("범위 밖", "(선택) 하지 않을 것. 쓰지 않으면 절을 지운다"),
    ("관련 위치", "(선택) 파일, 함수. 쓰지 않으면 절을 지운다"),
    (PREDECESSOR_SECTION, PREDECESSOR_PLACEHOLDER),
    (ORIGIN_SECTION, ORIGIN_PLACEHOLDER),
    ("재현", REPRO_PLACEHOLDER),
    ("크기", " | ".join(VALID_SIZES)),
    ("위험", "없음"),
)

_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[[ xX]\]\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_PREDECESSOR_RE = re.compile(r"^\s*[-*]\s+#(\d+)\s*$")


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
    predecessors: tuple[int, ...] = ()
    origin: int | None = None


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


def title_errors(title: str) -> list[str]:
    length = len(" ".join(title.split()))
    if length <= TITLE_LIMIT:
        return []
    return [f"제목은 {TITLE_LIMIT}자 이내 명사형으로 짓습니다 (현재 {length}자). 할 일은 '## 목표'에 적습니다"]


def _issue_numbers(sections: dict[str, str], name: str, placeholder: str, errors: list[str]) -> list[int]:
    if name not in sections or sections[name] == placeholder:
        return []
    lines = [line for line in sections[name].splitlines() if line.strip()]
    if not lines:
        errors.append(f"'{name}' 절이 비어 있습니다. 쓰지 않으면 절을 지웁니다")
    numbers: list[int] = []
    for line in lines:
        m = _PREDECESSOR_RE.match(line)
        if m:
            numbers.append(int(m.group(1)))
        else:
            errors.append(f"'{name}'은 한 줄에 '- #번호' 하나씩 적습니다 (현재: {line.strip()!r})")
    return numbers


def origin_of(text: str) -> int | None:
    origins = _issue_numbers(_parse_markdown(text)[1], ORIGIN_SECTION, ORIGIN_PLACEHOLDER, [])
    return origins[0] if origins else None


def size_of(text: str) -> str:
    return _parse_markdown(text)[1].get("크기", "").strip()


def risk_of(text: str) -> str:
    return _parse_markdown(text)[1].get("위험", "").strip()


def lead_for_issue(lead: LeadConfig, issue: Issue) -> LeadConfig:
    chosen = lead_for_labels(lead, issue.labels)
    small_model = lead.small_models.get(chosen.agent)
    is_small = size_of(issue.body) == SMALL_SIZE and risk_of(issue.body) == NO_RISK
    if small_model is None or not is_small or lead_label(POTETO_MODE) in issue.labels:
        return chosen
    return replace(chosen, mode=PLAIN_MODE, model=small_model)


def lint_issue(text: str, *, allowed_risks: Sequence[str] | None = None, require_repro_status: bool = False) -> LintResult:
    title, sections, duplicates, body = _parse_markdown(text)
    errors: list[str] = []

    for dup in duplicates:
        errors.append(f"중복된 절이 있습니다: '## {dup}'")

    if title is not None:
        errors.extend(title_errors(title))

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
        elif not repro or repro.startswith("(bug만 필수"):
            errors.append("'종류'가 bug일 때는 '## 재현' 절이 비어 있으면 안 됩니다")
        elif require_repro_status and not repro.startswith(REPRO_STATUSES):
            errors.append(f"'## 재현' 첫 줄은 {', '.join(repr(status) for status in REPRO_STATUSES)} 중 하나로 시작해 증상을 직접 봤는지 밝힙니다. 직접 돌려 보지 않았으면 '재현 전:'으로 적습니다")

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

    predecessors = _issue_numbers(sections, PREDECESSOR_SECTION, PREDECESSOR_PLACEHOLDER, errors)
    origins = _issue_numbers(sections, ORIGIN_SECTION, ORIGIN_PLACEHOLDER, errors)
    if len(origins) > 1:
        errors.append(f"'{ORIGIN_SECTION}'에는 이슈 하나만 적습니다 (현재: {len(origins)}개)")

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
        predecessors=tuple(dict.fromkeys(predecessors)),
        origin=origins[0] if origins else None,
    )
    return LintResult(ok=True, errors=[], issue=parsed)


def with_issue_section(text: str, name: str, numbers: Sequence[int]) -> str:
    listed = "\n".join(f"- #{number}" for number in dict.fromkeys(numbers))
    return f"{text.rstrip()}\n\n## {name}\n{listed}\n"


def render_issue_template() -> str:
    blocks = ["# 제목", *(f"## {name}\n{guide}" for name, guide in TEMPLATE_SECTIONS)]
    return "\n\n".join(blocks) + "\n"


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
    after: Sequence[int] = (),
    origin: int | None = None,
    direct: bool = False,
    runner: str | None = None,
) -> tuple[IssueRef, LintResult]:
    text = file_path.read_text(encoding="utf-8")
    for name, flag, numbers in ((PREDECESSOR_SECTION, "--after", list(after)), (ORIGIN_SECTION, "--from", [origin] if origin else [])):
        if not numbers:
            continue
        if name in _parse_markdown(text)[1]:
            return (
                IssueRef(number=0, url=""),
                LintResult(ok=False, errors=[f"파일에 '## {name}' 절이 있으면 {flag}를 함께 쓰지 않습니다"]),
            )
        text = with_issue_section(text, name, numbers)
    repo_slug, allowed_risks = resolve_repo_target(gh, repo_arg)
    result = lint_issue(text, allowed_risks=allowed_risks, require_repro_status=True)
    if not result.ok or result.issue is None:
        return IssueRef(number=0, url=""), result

    effective_title = (title or result.issue.title or "").strip()
    if title and title_errors(title):
        return IssueRef(number=0, url=""), LintResult(ok=False, errors=title_errors(title))
    if not effective_title:
        return (
            IssueRef(number=0, url=""),
            LintResult(ok=False, errors=["이슈 제목이 없습니다. 파일 첫 줄 '# 제목' 또는 --title을 지정하세요."]),
        )

    held_reason = ""
    if not hold and not direct and result.issue.origin is not None:
        held_reason = risky_followup_reason(result.issue.risk) or chained_followup_reason(gh, repo_slug, result.issue.origin)
        hold = bool(held_reason)
    if not any(value in FLOW_LABEL_MODES for value in lead):
        lead = (*lead, *default_flow(result.issue))
    if POTETO_MODE in lead:
        gh.ensure_label(repo_slug, lead_label(POTETO_MODE))
    labels = ["baton:direct"] if direct else ["baton:followup" if hold else "baton:ready", *(lead_label(value) for value in lead)]
    try:
        lead_for_labels(LeadConfig(), labels)
    except ConfigError as exc:
        return IssueRef(number=0, url=""), LintResult(ok=False, errors=[str(exc)])
    if runner is None and result.issue.origin is not None:
        runner = _labelled_runner(gh, repo_slug, result.issue.origin)
    if runner is not None:
        gh.ensure_label(repo_slug, RUNNER_LABELS[runner])
        labels.append(RUNNER_LABELS[runner])
    ref = gh.create_issue(repo_slug, effective_title, result.issue.body, labels=labels)
    return replace(ref, held_reason=held_reason), result


def default_flow(issue: ParsedIssue) -> tuple[str, ...]:
    safe_chore = issue.kind == "chore" and issue.risk == NO_RISK
    return (PLAIN_MODE,) if issue.origin is not None or safe_chore else ()


def _labelled_runner(gh: GitHubClient, repo_slug: str, number: int) -> str | None:
    try:
        labels = gh.get_issue(repo_slug, number).labels
    except ExternalCommandError:
        return None
    return next((runner for runner, label in RUNNER_LABELS.items() if label in labels), None)


def risky_followup_reason(risk: str) -> str:
    return "" if risk == NO_RISK else f"위험이 {NO_RISK}이 아니어서 자동 실행하지 않고 보류로 올렸습니다(위험: {risk})"


def chained_followup_reason(gh: GitHubClient, repo_slug: str, origin: int) -> str:
    depth = 1
    ancestor = origin
    while True:
        try:
            ancestor_issue = gh.get_issue(repo_slug, ancestor)
        except ExternalCommandError as exc:
            return f"출처 #{ancestor}을 읽지 못해 자동 실행하지 않고 보류로 올렸습니다: {exc}"
        parent = origin_of(ancestor_issue.body)
        if parent is None:
            return ""
        depth += 1
        if depth > MAX_FOLLOWUP_DEPTH:
            return f"후속 이슈가 {MAX_FOLLOWUP_DEPTH}단계를 넘어 자동 실행하지 않고 보류로 올렸습니다(출처 #{origin})"
        ancestor = parent

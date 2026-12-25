from __future__ import annotations

import re

from baton.config import BATON_ROOT, ConfigError

ROLES_DIR = BATON_ROOT / "roles"
_PLACEHOLDER_RE = re.compile(r"\{([a-z]+)\}")


def read_role(name: str) -> str:
    path = ROLES_DIR / f"{name}.md"
    if not path.is_file():
        raise ConfigError(f"규칙 파일을 찾을 수 없습니다: {path}")
    return path.read_text(encoding="utf-8").strip()


def _fill(template: str, values: dict[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda match: values.get(match.group(1), match.group(0)), template)


def _ticket_values(repo_slug: str, number: int) -> dict[str, str]:
    return {"repo": repo_slug, "issue": str(number), "baton": str(BATON_ROOT / "bin" / "baton")}


def place_rule(kind: str, *, folder: str = "", branch: str = "", pr: int = 0) -> str:
    places = dict(line.split(": ", 1) for line in read_role("place").splitlines())
    return _fill(places[kind], {"folder": folder or "(기록 없음)", "branch": branch, "pr": str(pr)})


def work_rules(repo_slug: str, number: int, place: str) -> str:
    return _fill(read_role("work"), {**_ticket_values(repo_slug, number), "place": place})


def flow_rules(name: str, repo_slug: str, number: int) -> str:
    return _fill(read_role(name), _ticket_values(repo_slug, number))


def followup_guide(repo_slug: str, number: int) -> str:
    return _fill(read_role("followup"), _ticket_values(repo_slug, number))

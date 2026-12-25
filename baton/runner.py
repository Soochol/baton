from __future__ import annotations

import os
from typing import Mapping

from baton.config import HERDR_RUNNER, ORCA_RUNNER, ConfigError

ORCA_SESSION_VARIABLES = ("ORCA_AGENT_SESSION_ID", "ORCA_TERMINAL_HANDLE")
HERDR_SESSION_VARIABLE = "HC_TERMINAL_ID"
RUNNER_NAMES = {ORCA_RUNNER: "Orca", HERDR_RUNNER: "Herdr"}


def session_runner(env: Mapping[str, str] | None = None) -> str:
    """Tell which app this session lives in; a session started from the other app's terminal carries both marks."""
    values = os.environ if env is None else env
    in_orca = any(values.get(name) for name in ORCA_SESSION_VARIABLES)
    if in_orca and values.get(HERDR_SESSION_VARIABLE):
        raise ConfigError("이 세션이 Orca와 Herdr 중 어디에서 도는지 알 수 없습니다. --runner orca 또는 --runner herdr를 붙입니다")
    return ORCA_RUNNER if in_orca else HERDR_RUNNER

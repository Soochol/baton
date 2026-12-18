from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from baton.ticket_space import move_to_ticket_space


class TicketSpaceTest(unittest.TestCase):
    def test_a_session_outside_herdr_is_left_where_it_is(self) -> None:
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": ""}):
            message = move_to_ticket_space(Path("/nonexistent/repo"), 7, "합계 줄 누락")
        self.assertIn("옮기지 않았습니다", message)


if __name__ == "__main__":
    unittest.main()

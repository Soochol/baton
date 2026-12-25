from __future__ import annotations

import argparse
import re
import unittest
from pathlib import Path
from typing import Iterator

from baton.cli import build_parser

SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_NAME_RE = re.compile(r"^name:\s*(\S+)\s*$", re.MULTILINE)


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser] | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return None


def _baton_invocations(text: str) -> Iterator[tuple[str, list[str]]]:
    for span in _CODE_SPAN_RE.findall(text):
        tokens = span.split()
        for index, token in enumerate(tokens):
            if token == "baton" or token.endswith("/bin/baton"):
                yield span, tokens[index + 1 :]
                break


class SkillTest(unittest.TestCase):
    def test_skill_names_match_their_folders(self) -> None:
        paths = sorted(SKILLS_DIR.glob("*/SKILL.md"))
        self.assertEqual({p.parent.name for p in paths}, {"baton", "ticket", "setup-baton", "orca-baton", "orca-ticket"})
        for path in paths:
            match = _NAME_RE.search(path.read_text(encoding="utf-8"))
            self.assertIsNotNone(match, path)
            self.assertEqual(match.group(1), path.parent.name)

    def test_baton_commands_in_skills_exist_in_cli(self) -> None:
        root = build_parser()
        checked = 0
        for path in sorted(SKILLS_DIR.glob("*/SKILL.md")):
            for span, args in _baton_invocations(path.read_text(encoding="utf-8")):
                parser = root
                for token in args:
                    if token.startswith(("-", "<")):
                        break
                    choices = _subcommands(parser)
                    if choices is None:
                        break
                    self.assertIn(token, choices, f"{path.parent.name}: `{span}`")
                    parser = choices[token]
                options = {opt for action in parser._actions for opt in action.option_strings}
                for token in args:
                    if token.startswith("--"):
                        self.assertIn(token.split("=")[0], options, f"{path.parent.name}: `{span}`")
                checked += 1
        self.assertGreater(checked, 10)


if __name__ == "__main__":
    unittest.main()

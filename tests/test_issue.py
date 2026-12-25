from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from baton.github import GitHubClient
from baton.issue import create_issue_from_file, lint_issue, render_issue_template


VALID_FEATURE = """# 새 기능 추가

## 종류
feature

## 목표
사용자가 상태 요약을 볼 수 있게 한다.

## 수락 기준
- [ ] status 명령이 표를 출력한다

## 결정
표준 라이브러리만 사용한다.

## 범위 밖
웹 UI

## 관련 위치
baton/tick.py

## 재현

## 크기
S

## 위험
없음
"""


class FakeResult:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class IssueTest(unittest.TestCase):
    def test_valid_feature_passes(self) -> None:
        res = lint_issue(VALID_FEATURE)
        self.assertTrue(res.ok, res.errors)
        assert res.issue is not None
        self.assertEqual(res.issue.title, "새 기능 추가")
        self.assertEqual(res.issue.kind, "feature")
        self.assertEqual(res.issue.size, "S")
        self.assertEqual(res.issue.risk, "없음")
        self.assertEqual(res.issue.acceptance_criteria, ["status 명령이 표를 출력한다"])

    def test_bug_requires_repro(self) -> None:
        text = VALID_FEATURE.replace("feature", "bug")
        res = lint_issue(text)
        self.assertFalse(res.ok)
        self.assertTrue(any("재현" in e for e in res.errors))

        text_with_repro = text.replace("## 재현\n", "## 재현\n1. 명령 실행\n2. 실패 확인\n")
        res2 = lint_issue(text_with_repro)
        self.assertTrue(res2.ok, res2.errors)

    def test_invalid_kind_and_size_rejected(self) -> None:
        bad = VALID_FEATURE.replace("feature", "enhancement").replace("\nS\n", "\nXL\n")
        res = lint_issue(bad)
        self.assertFalse(res.ok)
        self.assertTrue(any("종류" in e for e in res.errors))
        self.assertTrue(any("크기" in e for e in res.errors))

    def test_missing_acceptance_checkbox_rejected(self) -> None:
        bad = VALID_FEATURE.replace("- [ ] status 명령이 표를 출력한다", "표 출력")
        res = lint_issue(bad)
        self.assertFalse(res.ok)
        self.assertTrue(any("수락 기준" in e for e in res.errors))

    def test_fenced_headings_ignored(self) -> None:
        body = VALID_FEATURE + "\n```markdown\n## 종류\ninvalid\n```\n"
        res = lint_issue(body)
        self.assertTrue(res.ok, res.errors)

    def test_allowed_risks_enforced(self) -> None:
        bad = VALID_FEATURE.replace("\n없음\n", "\n결제\n")
        res = lint_issue(bad, allowed_risks=["데이터", "배포 설정"])
        self.assertFalse(res.ok)
        res_ok = lint_issue(VALID_FEATURE.replace("\n없음\n", "\n데이터\n"), allowed_risks=["데이터", "배포 설정"])
        self.assertTrue(res_ok.ok, res_ok.errors)

    def test_create_issue_from_file_uses_fake_runner(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            calls.append(cmd)
            if cmd[:3] == ["gh", "issue", "create"]:
                return FakeResult(0, "https://github.com/vally/baton-sandbox/issues/7\n")
            return FakeResult(1, "", "unexpected command")

        gh = GitHubClient(runner=fake_runner)
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "draft.md"
            draft.write_text(VALID_FEATURE, encoding="utf-8")
            ref, lint = create_issue_from_file(gh, "vally/baton-sandbox", draft)

        self.assertTrue(lint.ok)
        self.assertEqual(ref.number, 7)
        self.assertEqual(len(calls), 1)
        self.assertIn("--label", calls[0])
        self.assertIn("baton:ready", calls[0])
        self.assertIn("새 기능 추가", calls[0])

    def test_create_issue_skips_gh_when_lint_fails(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            calls.append(cmd)
            return FakeResult(0, "")

        gh = GitHubClient(runner=fake_runner)
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "bad.md"
            draft.write_text("## 종류\nunknown\n", encoding="utf-8")
            ref, lint = create_issue_from_file(gh, "vally/baton-sandbox", draft, title="제목")

        self.assertFalse(lint.ok)
        self.assertEqual(ref.number, 0)
        self.assertEqual(calls, [])

    def test_predecessors_are_read_as_issue_numbers(self) -> None:
        res = lint_issue(VALID_FEATURE + "\n## 선행\n- #12\n- #9\n- #12\n")
        self.assertTrue(res.ok, res.errors)
        assert res.issue is not None
        self.assertEqual(res.issue.predecessors, (12, 9))
        self.assertEqual(lint_issue(VALID_FEATURE).issue.predecessors, ())  # type: ignore[union-attr]

    def test_predecessor_lines_other_than_issue_numbers_are_rejected(self) -> None:
        for section in ("## 선행\n#12 머지 뒤\n", "## 선행\n- Soochol/other#3\n", "## 선행\n"):
            res = lint_issue(VALID_FEATURE + "\n" + section)
            self.assertFalse(res.ok, section)
            self.assertTrue(any("선행" in e for e in res.errors), res.errors)

    def test_template_offers_the_predecessor_section_and_its_untouched_guide_means_none(self) -> None:
        template = render_issue_template()
        self.assertIn("## 선행\n", template)
        guide = template.split("## 선행\n", 1)[1].split("\n", 1)[0]
        res = lint_issue(VALID_FEATURE + "\n## 선행\n" + guide + "\n")
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.issue.predecessors, ())  # type: ignore[union-attr]

    def test_create_with_after_adds_the_predecessor_section(self) -> None:
        bodies: list[str] = []

        def fake_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            if cmd[:3] == ["gh", "issue", "create"]:
                bodies.append(cmd[cmd.index("--body") + 1])
                return FakeResult(0, "https://github.com/vally/baton-sandbox/issues/8\n")
            return FakeResult(1, "", "unexpected command")

        gh = GitHubClient(runner=fake_runner)
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "draft.md"
            draft.write_text(VALID_FEATURE, encoding="utf-8")
            ref, lint = create_issue_from_file(gh, "vally/baton-sandbox", draft, after=[5, 6])
            draft.write_text(VALID_FEATURE + "\n## 선행\n- #5\n", encoding="utf-8")
            _, both = create_issue_from_file(gh, "vally/baton-sandbox", draft, after=[6])

        self.assertTrue(lint.ok, lint.errors)
        self.assertEqual(ref.number, 8)
        self.assertEqual(lint_issue(bodies[0]).issue.predecessors, (5, 6))  # type: ignore[union-attr]
        self.assertFalse(both.ok)
        self.assertEqual(len(bodies), 1)

    def test_origin_takes_a_single_issue_number(self) -> None:
        res = lint_issue(VALID_FEATURE + "\n## 출처\n- #40\n")
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.issue.origin, 40)  # type: ignore[union-attr]
        self.assertFalse(lint_issue(VALID_FEATURE + "\n## 출처\n- #40\n- #41\n").ok)

    def _create_from(self, origin_body: str | None, ancestors: dict[int, str] | None = None, lead: tuple[str, ...] = (), text: str = VALID_FEATURE) -> tuple[list[list[str]], object]:
        calls: list[list[str]] = []
        bodies = {40: origin_body, **(ancestors or {})}

        def fake_runner(cmd: list[str], cwd: Path | None = None) -> FakeResult:
            calls.append(cmd)
            if cmd[:3] == ["gh", "issue", "view"]:
                number = int(cmd[3])
                body = bodies.get(number)
                if body is None:
                    return FakeResult(1, "", "Could not resolve to an issue")
                return FakeResult(0, json.dumps({"number": number, "title": "o", "body": body, "author": {"login": "vally"}, "labels": [], "state": "OPEN", "url": ""}))
            if cmd[:3] == ["gh", "issue", "create"]:
                return FakeResult(0, "https://github.com/vally/baton-sandbox/issues/41\n")
            if cmd[:3] == ["gh", "label", "list"]:
                return FakeResult(0, json.dumps([{"name": "lead:poteto"}]))
            return FakeResult(1, "", "unexpected command")

        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "draft.md"
            draft.write_text(text, encoding="utf-8")
            ref, lint = create_issue_from_file(GitHubClient(runner=fake_runner), "vally/baton-sandbox", draft, origin=40, lead=lead)
        self.assertTrue(lint.ok, lint.errors)
        created = [c for c in calls if c[:3] == ["gh", "issue", "create"]]
        self.assertEqual(len(created), 1)
        self.assertEqual(lint_issue(created[0][created[0].index("--body") + 1]).issue.origin, 40)  # type: ignore[union-attr]
        return created, ref

    def test_followup_of_a_first_hand_issue_is_ready(self) -> None:
        created, ref = self._create_from(VALID_FEATURE)
        self.assertIn("baton:ready", created[0])
        self.assertEqual(ref.held_reason, "")  # type: ignore[attr-defined]

    def test_followup_runs_plain_unless_a_flow_is_given(self) -> None:
        self.assertIn("lead:plain", self._create_from(VALID_FEATURE)[0][0])
        self.assertIn("lead:plain", self._create_from(None)[0][0])
        with_agent = self._create_from(VALID_FEATURE, lead=("agy",))[0][0]
        self.assertIn("lead:agy", with_agent)
        self.assertIn("lead:plain", with_agent)
        with_flow = self._create_from(VALID_FEATURE, lead=("poteto",))[0][0]
        self.assertIn("lead:poteto", with_flow)
        self.assertNotIn("lead:plain", with_flow)

    def test_risky_followup_is_held_without_the_hold_flag(self) -> None:
        created, ref = self._create_from(VALID_FEATURE, text=VALID_FEATURE.replace("## 위험\n없음", "## 위험\n주문"))
        self.assertIn("baton:followup", created[0])
        self.assertNotIn("baton:ready", created[0])
        self.assertIn("위험: 주문", ref.held_reason)  # type: ignore[attr-defined]

    def test_followups_run_up_to_the_depth_limit(self) -> None:
        followup = lambda origin: VALID_FEATURE + f"\n## 출처\n- #{origin}\n"
        created, ref = self._create_from(followup(39), {39: followup(38), 38: VALID_FEATURE})
        self.assertIn("baton:ready", created[0])
        self.assertEqual(ref.held_reason, "")  # type: ignore[attr-defined]

    def test_followup_beyond_the_depth_limit_is_held(self) -> None:
        followup = lambda origin: VALID_FEATURE + f"\n## 출처\n- #{origin}\n"
        created, ref = self._create_from(followup(39), {39: followup(38), 38: followup(37), 37: VALID_FEATURE})
        self.assertIn("baton:followup", created[0])
        self.assertNotIn("baton:ready", created[0])
        self.assertIn("3단계를 넘어", ref.held_reason)  # type: ignore[attr-defined]

    def test_followup_whose_ancestor_cannot_be_read_is_held(self) -> None:
        created, ref = self._create_from(VALID_FEATURE + "\n## 출처\n- #39\n")
        self.assertIn("baton:followup", created[0])
        self.assertIn("#39을 읽지 못해", ref.held_reason)  # type: ignore[attr-defined]

    def test_followup_whose_origin_cannot_be_read_is_held(self) -> None:
        created, ref = self._create_from(None)
        self.assertIn("baton:followup", created[0])
        self.assertIn("읽지 못해", ref.held_reason)  # type: ignore[attr-defined]

    def test_title_must_fit_twenty_characters(self) -> None:
        self.assertTrue(lint_issue(VALID_FEATURE.replace("# 새 기능 추가", "# " + "가" * 20)).ok)
        res = lint_issue(VALID_FEATURE.replace("# 새 기능 추가", "# " + "가" * 21))
        self.assertFalse(res.ok)
        self.assertTrue(any("20자" in e for e in res.errors), res.errors)
        self.assertTrue(lint_issue(VALID_FEATURE.split("\n", 1)[1]).ok, "제목 없는 본문(tick이 읽는 이슈 본문)은 길이를 보지 않는다")


if __name__ == "__main__":
    unittest.main()

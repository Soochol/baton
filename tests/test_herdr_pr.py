from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parent.parent / "herdr" / "pr-state.js"


def pr(number=1, state="OPEN", rollup="SUCCESS", mergeable="MERGEABLE", labels=(), updated="2026-01-01T00:00:00Z"):
    checks = rollup and {
        "state": rollup,
        "contexts": {"totalCount": 2, "nodes": [{"conclusion": "SUCCESS"}, {"state": rollup}]},
    }
    return {
        "number": number, "title": f"제목 {number}", "url": f"https://example.test/{number}", "state": state, "mergeable": mergeable,
        "updatedAt": updated, "isInMergeQueue": False, "labels": {"nodes": [{"name": n} for n in labels]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": checks}}]},
    }


@unittest.skipUnless(shutil.which("node"), "node가 없다")
class PrStateTest(unittest.TestCase):
    def call(self, name, *args, module=MODULE):
        source = module.read_text(encoding="utf-8")
        script = f"{source}\nconsole.log(JSON.stringify({name}(...{json.dumps(args)})));"
        run = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, check=True)
        return json.loads(run.stdout)

    def test_kind(self):
        cases = {
            "running": pr(rollup="PENDING"),
            "passed": pr(),
            "failed": pr(rollup="FAILURE", labels=["queue"]),
            "queued": pr(rollup="PENDING", labels=["queue"]),
            "merged": pr(state="MERGED", rollup="FAILURE"),
            "unchecked": pr(rollup=None),
        }
        for kind, value in cases.items():
            with self.subTest(kind):
                self.assertEqual(self.call("describePr", value)["kind"], kind)
        self.assertEqual(self.call("describePr", pr(mergeable="CONFLICTING", labels=["queue"]))["kind"], "failed")
        self.assertEqual(self.call("describePr", pr(rollup="PENDING"))["tip"], "#1 제목 1\nCI 도는 중 · 검사 1/2 통과")

    def test_pick(self):
        old = pr(1, "MERGED", updated="2026-01-01T00:00:00Z")
        new = pr(2, "MERGED", updated="2026-01-02T00:00:00Z")
        self.assertEqual(self.call("pickPr", [old, new])["number"], 2)
        self.assertEqual(self.call("pickPr", [new, pr(3)])["number"], 3)
        self.assertIsNone(self.call("pickPr", [pr(4, "CLOSED")]))

    def test_branch_before_issue(self):
        repository = {"b0": {"nodes": [pr(5)]}, "i7": {"closedByPullRequestsReferences": {"nodes": [pr(6)]}}, "i8": pr(8), "i9": None}
        for target, number in (({"branch": "x", "issue": 7}, 5), ({"issue": 7}, 6), ({"issue": 8}, 8)):
            self.assertEqual(self.call("prFor", target, repository, ["x"])["number"], number)
        self.assertIsNone(self.call("prFor", {"issue": 9}, repository, ["x"]))

    def test_ticket(self):
        self.assertEqual(self.call("ticketFrom", "a/b#12", "vally #3"), {"slug": "a/b", "issue": 12})
        self.assertEqual(self.call("ticketFrom", None, "vally #3"), {"slug": None, "issue": 3})
        self.assertEqual(self.call("ticketFrom", None, "server"), {"slug": None, "issue": None})


    def test_session(self):
        made = [{"slug": "o/a", "pr": pr(1, "MERGED")}, {"slug": "o/b", "pr": pr(2)}, {"slug": "o/a", "pr": pr(3, "CLOSED")}]
        shown = self.call("describeSession", made)
        self.assertEqual((shown["number"], shown["kind"]), (2, "passed"))
        self.assertEqual(shown["tip"].split("\n\n"), ["이 세션의 PR 3개", "a #3 제목 3\n머지 없이 닫힘", "b #2 제목 2\nCI 통과 · 검사 2/2 통과", "a #1 제목 1\n머지됨"])
        self.assertEqual(self.call("describeSession", made[:1])["tip"], "이 세션의 PR 1개\n\n#1 제목 1\n머지됨")
        self.assertIsNone(self.call("describeSession", made[2:]))


    def test_names(self):
        names = MODULE.parent / "names.js"
        for name, shown in (("vally #2579", "vally"), ("repo #3 제목", "repo 제목"), ("psa-stm32-firmware", "psa-stm32-firmware"), ("#7", "#7"), (None, "")):
            self.assertEqual(self.call("projectOf", name, module=names), shown)
        for title in ("개장 전 응답 확인 #2588", "개장 전 응답 확인 (#2588)"):
            self.assertEqual(self.call("purposeOf", title, module=names), "개장 전 응답 확인")
        for title, path in (("~/code/app", True), ("✳ /home/dev", True), ("C:\\Program Files", True), ("/backtest 영상 전략", False), ("제목", False), (None, False)):
            self.assertEqual(self.call("isPath", title, module=names), path)


class SessionPrsTest(unittest.TestCase):
    def test_collect(self):
        spec = importlib.util.spec_from_file_location("session_prs", MODULE.parent / "session-prs.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        outer, inner = "a" * 36, "b" * 36
        with tempfile.TemporaryDirectory() as tmp:
            claude, proc = Path(tmp, "claude"), Path(tmp, "proc")
            (claude / "sessions").mkdir(parents=True)
            (claude / "projects" / "p").mkdir(parents=True)
            for pid, session, started in ((1, outer, 10), (2, inner, 20), (3, "c" * 36, 5)):
                (claude / "sessions" / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": session, "startedAt": started}))
            (claude / "sessions" / "4.json").write_text("{")
            for pid in (1, 2):
                (proc / str(pid)).mkdir(parents=True)
                (proc / str(pid) / "environ").write_bytes(b"A=1\0HC_TERMINAL_ID=t1\0")
            links = [{"type": "pr-link", "prNumber": n, "prRepository": "o/r"} for n in (7, 8, 7)]
            lines = [json.dumps(x, separators=(",", ":")) for x in ({"type": "user", "text": '"type":"pr-link"'}, *links)]
            (claude / "projects" / "p" / f"{outer}.jsonl").write_text("\n".join([*lines, '{"type":"pr-link"']))
            self.assertEqual(module.collect(claude, proc), {"t1": [{"slug": "o/r", "number": 7}, {"slug": "o/r", "number": 8}]})


if __name__ == "__main__":
    unittest.main()

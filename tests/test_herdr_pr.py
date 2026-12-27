from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parent.parent / "herdr" / "pr-state.js"


def pr(number=1, state="OPEN", rollup="SUCCESS", mergeable="MERGEABLE", labels=(), updated="2026-01-01T00:00:00Z"):
    checks = rollup and {
        "state": rollup,
        "contexts": {"totalCount": 2, "nodes": [{"conclusion": "SUCCESS"}, {"state": rollup}]},
    }
    return {
        "number": number, "url": f"https://example.test/{number}", "state": state, "mergeable": mergeable,
        "updatedAt": updated, "isInMergeQueue": False, "labels": {"nodes": [{"name": n} for n in labels]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": checks}}]},
    }


@unittest.skipUnless(shutil.which("node"), "node가 없다")
class PrStateTest(unittest.TestCase):
    def call(self, name, *args):
        source = MODULE.read_text(encoding="utf-8")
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
        self.assertEqual(self.call("describePr", pr(rollup="PENDING"))["tip"], "#1 · CI 도는 중 · 검사 1/2 통과")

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


if __name__ == "__main__":
    unittest.main()

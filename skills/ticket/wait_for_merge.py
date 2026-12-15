#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from typing import Callable

GH_TIMEOUT_SECONDS = 30


def fetch_pr(repo: str, pr: int) -> dict | None:
    cmd = ["gh", "pr", "view", str(pr), "-R", repo, "--json", "state,labels"]
    try:
        res = subprocess.run(cmd, text=True, capture_output=True, check=False, timeout=GH_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"조회 실패: {exc}", file=sys.stderr)
        return None
    if res.returncode != 0:
        print(f"조회 실패: {res.stderr.strip()}", file=sys.stderr)
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        print(f"조회 실패: {exc}", file=sys.stderr)
        return None


def outcome(data: dict, label: str) -> str | None:
    if data["state"] == "MERGED":
        return "merged"
    if data["state"] == "CLOSED":
        return "closed"
    if label not in {item["name"] for item in data["labels"]}:
        return "label-removed"
    return None


def wait_for_merge(
    fetch: Callable[[], dict | None],
    label: str,
    interval: float,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    deadline = clock() + timeout
    label_was_missing = False
    while True:
        data = fetch()
        if data is not None:
            result = outcome(data, label)
            if result in ("merged", "closed") or (result == "label-removed" and label_was_missing):
                return result
            label_was_missing = result == "label-removed"
        if clock() + interval > deadline:
            return "timeout"
        sleep(interval)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="PR이 머지되거나 닫히거나 큐 라벨이 떨어질 때까지 기다리고 결과 한 줄을 출력한다"
    )
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--label", default="queue")
    parser.add_argument("--interval", type=float, default=60)
    parser.add_argument("--timeout", type=float, default=7200)
    args = parser.parse_args()
    print(wait_for_merge(lambda: fetch_pr(args.repo, args.pr), args.label, args.interval, args.timeout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

---
name: orca-ticket
description: 할 일을 baton 양식의 GitHub 이슈로 등록하고 Orca에서 구현한다. 기본은 baton이 Orca 워크스페이스에 세션을 띄우고, direct면 이 Orca 세션이 직접 구현해 PR 머지까지 한다. "orca 티켓", "Orca로 티켓 만들어", /orca-ticket, "/orca-ticket direct"에 쓴다. Orca 안에서 도는 세션이면 "티켓 만들어", "이슈로 만들어", "할 일 올려"에도 ticket 대신 이 스킬을 쓴다.
---

# orca-ticket

`/home/dev/code/baton/skills/ticket/SKILL.md`를 읽고 그대로 따른다. 누가 할지, 네 가지 채우기, 이슈 본문, 여러 티켓, 승인, 하지 않는 것은 모두 그 문서가 정한다. 이 문서는 Orca에서 다른 점만 적고, 둘이 다르면 이 문서를 따른다.

## 등록

- 그 문서가 baton 스킬을 읽으라고 하는 곳에서는 `/home/dev/code/baton/skills/orca-baton/SKILL.md`를 읽는다. 등록 명령에 `--runner orca`가 붙는다.
- 승인을 받을 때 세션이 Orca 워크스페이스에 뜬다는 것을 함께 알린다.

## direct로 하기

그 문서의 단계에서 아래만 바꾼다.

1. **작업 폴더를 정한다.** `orca worktree current --json`으로 지금 워크스페이스를 본다.
   - **그대로 쓴다**: `isMainWorktree`가 false이고, 커밋하지 않은 변경과 `origin/main`에 없는 커밋이 없고, 다른 이슈가 연결돼 있지 않다.
   - **새 브랜치로 다시 쓴다**: 연결된 이슈가 닫혔고, 지금 브랜치의 PR이 `MERGED`이고, 그 PR의 `headRefOid`가 지금 `HEAD`와 같고(`gh pr view <브랜치> --json state,headRefOid`), 커밋하지 않은 변경이 없다. `git fetch origin` 뒤 `git switch --no-track -c <새 브랜치> origin/main`을 돌린다.
   - **새로 만든다**: 나머지.
2. **시작**: 지금 워크스페이스를 쓰면 `direct start`에 `--runner orca`를 붙인다. 브랜치 이름은 지금 브랜치로 기록된다. 새로 만들면 `--new-workspace`를 붙인다. baton이 이슈가 연결된 워크스페이스를 만들고 폴더를 작업 규칙에 적어 준다.
3. **PR을 올린 뒤** `orca worktree set --worktree <작업 워크스페이스> --pr <PR 번호> --workspace-status in-review`를 돌린다. 작업 워크스페이스는 지금 것이면 `active`, 새로 만든 것이면 `path:<폴더>`다.
4. **넘긴 뒤**: 머지되면 baton이 이 대화가 도는 워크스페이스는 completed로 바꾸고, 채팅이 없는 워크스페이스는 지운다.

일을 나눠 맡길 때는 `orchestration` 스킬을 쓴다. herdr-delegate는 쓰지 않는다.

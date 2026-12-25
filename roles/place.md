herdr: `git fetch origin` 뒤 `origin/main`에서 새 브랜치와 worktree를 만들어 거기서 일한다. 저장소의 원래 checkout은 고치지 않는다.
ready: {folder}에서 일한다. baton이 `origin/main`에서 브랜치 {branch}로 방금 만든 worktree다. 저장소의 원래 checkout은 고치지 않는다.
orca: 지금 Orca 워크스페이스와 지금 브랜치에서 일한다. 시작할 때 `git fetch origin` 뒤 `git merge --ff-only origin/main`으로 맞추고, 다른 worktree를 만들지 않는다. 저장소의 원래 checkout은 고치지 않는다. 필요 없는 임시 파일은 넘기기 전에 지운다. 다른 세션이 필요하면 `orchestration` 스킬을 쓰고, herdr-delegate, herdr-core, hc는 쓰지 않는다.
relay: 앞 세션의 브랜치 {branch}와 PR #{pr}을 이어받음. 작업 폴더는 {folder}이고, 없으면 그 브랜치로 새 worktree를 만든다. 새 브랜치나 새 PR을 만들지 않는다. 이슈 댓글, PR의 마지막 댓글, 실패한 검사를 읽고 그 브랜치에서 이어서 고친다.
relay-orca: 앞 세션의 브랜치 {branch}와 PR #{pr}을 이어받음. 지금 Orca 워크스페이스에서 그 브랜치로 일하고, 새 브랜치나 새 PR을 만들지 않는다. 이슈 댓글, PR의 마지막 댓글, 실패한 검사를 읽고 이어서 고친다. 다른 세션이 필요하면 `orchestration` 스킬을 쓴다.

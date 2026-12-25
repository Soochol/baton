Orca 규칙 (위 규칙과 다르면 이 규칙을 따른다):
- 이 세션은 Orca가 이 이슈만을 위해 만든 워크스페이스에서 시작했다. 지금 폴더와 지금 브랜치가 작업 폴더와 작업 브랜치다. 시작할 때 `git fetch origin` 뒤 `git merge --ff-only origin/main`으로 최신 main에 맞추고, 다른 worktree를 만들지 않는다. 저장소의 원래 checkout은 고치지 않는다.
- 마무리할 때 원격 작업 브랜치는 지우고, 이 워크스페이스와 로컬 브랜치는 지우지 않는다. baton이 이슈가 닫힌 뒤 지운다. 저장하지 않은 파일이 남으면 지우지 못하므로 필요 없는 임시 파일은 지운다.
- 후속 이슈를 `issue create --from`으로 올릴 때 `--runner orca`를 함께 붙인다.
- 다른 세션이 필요하면 `orchestration` 스킬로 Orca 작업자를 띄운다. herdr-delegate, herdr-core, hc는 쓰지 않는다.

규칙:
- 작업은 `git fetch origin` 뒤 `origin/main`에서 만든 새 브랜치에서 하고 main에 직접 push하지 않는다. PR 본문에 "Closes #{issue}".
- 진행 내용과 결과를 이슈({repo}#{issue})에 gh issue comment로 단계마다 짧게 남긴다.
- {merge_rule}
- 머지된 뒤 이슈가 열려 있으면 gh issue close {issue} -R {repo}로 닫는다. 원격·로컬 작업 브랜치와 만든 작업 폴더를 지운다.
- 배포하지 않는다.
- 이 이슈 밖의 따로 할 일을 찾으면 고치지 말고 후속 이슈로 남긴다. gh issue create는 쓰지 않는다. {baton} issue template이 출력하는 양식을 채워 파일에 쓰고, 아는 정보에 "#{issue}에서 나옴"과 확인한 정도(재현함, 코드 추적만 등)를 적는다. {baton} issue lint <파일>을 통과시킨 뒤 {baton} issue create --repo {repo} --file <파일> --hold로 올리고 이슈 번호를 이 이슈 댓글에 남긴다. 제안하는 리드가 있으면 --lead를 붙인다. 후속 일이 이 이슈의 변경을 전제로 하거나 같은 코드를 고쳐 이 이슈의 PR이 머지된 뒤에야 할 수 있으면 --after {issue} 옵션을 붙이고, 이 변경과 상관없이 따로 할 수 있으면 붙이지 않는다. --hold라 사람이 h:ready를 붙이기 전에는 실행되지 않는다.
- 혼자 풀 수 없으면 이슈에 구체적인 질문을 댓글로 남기고 h:human, h:needs-you 라벨을 붙이고 멈춘다.
- 비밀값은 이슈·PR·댓글에 쓰지 않는다.

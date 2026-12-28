---
name: baton
description: baton에 올린 티켓을 살피고 다룬다. 진행 상태, 안 받히는 이유, 세션 질문에 답하기, 배포 때 할 일, 후속 이슈, 관리 에이전트, 리드 모델, 저장소 등록. "baton 상태", "왜 안 받아", "배포 때 할 일", "baton에 답해", "후속 이슈 실행해", "baton 모델 바꿔", "리드를 agy로", "레오 뭐 했어", "레오 꺼", "baton 등록", /baton에 쓴다.
---

# baton

1분마다 도는 `baton tick`이 티켓을 집어 세션을 띄우고, PR이 머지되면 마무리한다. CLI는 `/home/dev/code/baton/bin/baton`이고 옵션은 `--help`가 알려 준다. 새 티켓은 **ticket** 스킬로 만든다.

## 라벨

| 라벨 | 지금 바통을 쥔 쪽 |
|---|---|
| `baton:ready` | baton. 다음 tick이 세션을 띄운다 |
| `baton:impl`, `baton:direct` | 세션. baton이 띄운 세션, 사용자와 대화 중인 세션 |
| `baton:land` | 머지 큐. 결과가 나오면 baton이 이어받는다 |
| `baton:human` | 관리 에이전트가 켜져 있으면 먼저 답하고, 남긴 것은 사람. 질문이 이슈 댓글에 있고, 답할 때까지 30분마다 화면 알림이 뜬다 |
| `baton:followup` | 관리 에이전트나 사람. `baton:ready`를 붙여야 시작한다 |
| `baton:notes` | 끝난 티켓에 사람이 알 것이 남아 있다 |

`run:orca`가 붙은 티켓은 Orca 워크스페이스에서, `run:herdr`가 붙었거나 둘 다 없는 티켓은 Herdr에서 돈다. 둘 다 붙으면 Orca다. 돌리는 곳을 바꾸려면 `baton:ready`를 붙이기 전에 라벨을 바꿔 붙인다.

## 할 일별 명령

- **상태**: `baton status`.
- **안 받히는 이유**: `baton tick --dry-run`이 이유를 보여 준다. `Orca에 연결하지 못함`이면 Orca 앱을 켠다. 쓸 수 없는 agy 모델이라고 나오면 요금제에 따라 목록이 다르므로 사용자에게 요금제를 확인해 달라고 한다. 저장소가 목록에 아예 없으면 등록되지 않은 것이다.
- **질문에 답하기**: 사용자가 정한 답만 `baton answer <owner/name>#<번호> "<답>"`으로 넣는다.
- **배포 전**: `baton notes list --deploy`를 보고한다. 사용자가 확인했다고 하면 `baton notes clear`로 떼고, 그 출력에 새로 붙은 것이 있으면 함께 알린다.
- **후속 이슈**: `baton status`의 기다리는 이슈를 사용자와 실행, 둠, 닫음으로 가른다. 실행은 본문을 lint에 통과시킨 뒤 `baton:ready`를 붙이고, 닫을 때는 이유를 댓글로 남기고 "not planned"로 닫는다.
- **관리 에이전트**: `baton agents`가 한 일과 오늘 쓴 토큰을 보여 준다. `baton agents off <이름>`으로 끄고 `baton agents on <이름>`으로 켠다. 판단이 필요한 새 일이 생겼을 때만 tick이 깨우며, 댓글 앞에 `[레오]`처럼 이름이 붙는다.
- **리드와 모델**: `baton setup show`로 보고 `baton setup lead`, `baton setup model`로 바꾼다. 모델 이름은 검사하지 않으므로 처음 쓰는 이름이면 다음 세션이 떴는지 `baton status`로 확인한다. 다음에 뜨는 세션부터 적용된다.
- **저장소 등록**: `baton init <경로> --dry-run`을 보여 주고 승인받은 뒤 실행한다.

## 지킬 것

- 티켓을 시작시키는 일(`baton:ready`)과 `notes clear`는 사용자가 정한 뒤에 한다. 켜져 있는 관리 에이전트가 스스로 답하고 시작시키는 것은 예외다. 사용자가 남긴 답을 뒤집지 않는다.
- `baton tick`은 cron만 돌린다. 직접 볼 때는 `--dry-run`을 쓴다.
- 이슈는 `baton issue create`로만 올린다.
- baton이 만든 Orca 워크스페이스는 baton이 지운다.

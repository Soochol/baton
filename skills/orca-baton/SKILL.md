---
name: orca-baton
description: baton 이슈를 Herdr가 아니라 Orca 워크스페이스의 세션에서 돌리고, 그 진행 상태와 안 받히는 이유를 확인한다. "orca baton에 올려", "baton을 Orca로 돌려", "Orca baton 상태", /orca-baton에 쓴다. Orca 안에서 도는 세션이면 "baton에 올려", "baton 상태"에도 baton 대신 이 스킬을 쓴다. /orca-ticket이 등록할 때도 쓴다.
---

# orca-baton

`/home/dev/code/baton/skills/baton/SKILL.md`를 읽고 그대로 따른다. 라벨, 리드 정하기, 등록 승인, 사람이 알 것, 후속 이슈 정리, 하지 않는 것은 모두 그 문서가 정한다. 이 문서는 Orca에서 다른 점만 적고, 둘이 다르면 이 문서를 따른다.

## 등록

등록 명령에 `--runner orca`를 붙인다: `baton issue create --repo <저장소 경로> --file <issue.md> --runner orca`. 이 옵션이 `run:orca` 라벨을 붙이고, 다음 tick이 그 이슈만 Orca에 띄운다. 라벨이 없는 이슈는 Herdr에 뜬다.

이미 등록된 이슈를 Orca에서 돌리려면 `baton:ready`를 붙이기 전에 `run:orca`를 붙인다. 이미 Herdr 세션이 진행 중인 이슈에는 붙이지 않는다.

## Orca에서 보이는 것

| 때 | 일어나는 일 |
|---|---|
| 접수 | 새 worktree 워크스페이스 `#<번호> <제목>`이 생기고 이슈가 연결된다. 세션은 채팅으로 뜬다 |
| 질문 | 이슈에 `baton:human`이 붙는다. `baton answer <owner/name>#<번호> "<답>"`으로 답하면 다음 tick이 같은 채팅에 알린다. 채팅이 닫혔으면 같은 워크스페이스에 새 채팅을 띄운다 |
| 이슈 닫힘 | 마무리 댓글이 올라오면 워크스페이스를 지운다. 저장하지 않은 파일이 있으면 지우지 않고 completed로 옮긴다 |

사람은 그 워크스페이스의 채팅에서 세션과 바로 대화해도 된다.

## 상태와 안 받히는 이유

`baton status`의 리드 칸에 `Orca`가 붙은 줄이 Orca 티켓이다. 세션이 지금 하는 일은 `orca worktree ps`로 본다. `baton tick --dry-run`의 이유 가운데 Orca 것은 셋이다.

- `Orca에 연결하지 못함`: Orca 앱이 꺼져 있다. 켜면 다음 tick에 이어간다. 새 티켓의 `Orca 실행 실패`도 같은 원인일 수 있다.
- `이 계정에서 지금 쓸 수 없는 agy 모델입니다`: 설정된 모델이 `agy models` 목록에 없다. 요금제에 따라 목록이 달라지므로(neon은 유료 Google AI Pro·Ultra) 먼저 사용자에게 요금제를 확인해 달라고 한다. 모델을 바꾸기로 하면 **setup-baton** 스킬을 쓴다. 이름은 `gemini-4-hydrogen-high`처럼 끝에 effort를 붙인다.
- `script 리드는 Orca에서 돌리지 않음`: 저장소 `[lead] mode`가 `script`다.

## 하지 않는 것

- baton이 만든 워크스페이스를 손으로 지우지 않는다. 이슈가 닫히면 baton이 지운다.
- `herdr-core`, `herdr-delegate`, `hc`를 쓰지 않는다. 다른 세션이 필요하면 `orchestration` 스킬을 쓴다.

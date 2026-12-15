---
name: baton
description: baton CLI(/home/dev/code/baton/bin/baton)로 이슈를 baton에 올리고, 리드(흐름·에이전트)를 고르고, 진행 상태와 안 받히는 이유를 확인하고, 후속 이슈를 실행시키고, 저장소를 등록한다. "baton에 올려", "baton 상태", "왜 baton이 안 받아", "후속 이슈 실행해", "baton 등록", /baton에 쓴다. /ticket이 등록할 때도 쓴다.
---

# baton

baton은 `/home/dev/code/baton/bin/baton`에 있는 CLI다. Hermes cron이 1분마다 `baton tick`을 돌려, 등록된 저장소에서 `h:ready` 이슈를 집어 리드 세션을 띄운다. 이 스킬은 그 CLI를 쓰는 법이다. 옵션 상세는 `baton <명령> --help`와 `/home/dev/code/baton/README.md`를 본다.

## 라벨

| 라벨 | 뜻 |
|---|---|
| `h:ready` | baton이 받을 차례. 다음 tick이 세션을 띄운다 |
| `h:impl` | 세션 진행 중 |
| `h:direct` | baton이 아니라 사용자와 대화 중인 세션이 직접 구현 중(`/ticket direct`). baton은 받지 않는다 |
| `h:human`, `h:needs-you` | 세션이 질문을 남기고 멈춤. 사람이 답한 뒤 `h:human`을 떼면 이어간다 |
| `h:followup` | 보류된 이슈. 사람이 `h:ready`를 붙이기 전에는 실행되지 않는다. 세션은 후속 이슈를 보통 바로 실행(`h:ready`)으로 올리고, 결정·위험이 필요한 일과 후속의 후속만 보류한다 |
| `h:notes` | 사람이 알 것이 있다(배포 때 할 일, 에이전트가 대신 정한 것, 또는 세션이 알림 댓글을 남기지 않음). 이슈 마지막 댓글을 확인하고 사람이 뗀다 |
| `lead:claude`, `lead:agy` | 세션 에이전트. 없으면 저장소 `[lead] agent` |
| `lead:matt`, `lead:plain` | 흐름. matt는 Matt Pocock 스킬 세션, plain은 방법론 없는 세션. 없으면 저장소 `[lead] mode` |

## 리드 정하기

대상 저장소 `baton.toml`의 `[lead] mode`가 `poteto`나 `matt`일 때만 정한다. `script`면 건너뛰고 `--lead`를 쓰지 않는다.

고르는 것은 둘이다. 흐름: `poteto`(pstack 한 세션), `plain`(방법론 스킬 없이 이슈와 규칙만 주는 세션, 독립 리뷰 없이 필수 검사와 수락 기준 증거로 머지), `matt`(Matt Pocock 스킬 한 세션). 에이전트: `claude` 또는 `agy`.

리드 하나를 이유와 함께 제안하고, 사용자가 고른 값을 쓴다. 저장소 기본 에이전트와 모델을 바꾸는 일은 **setup-baton** 스킬이 맡는다. 사용자가 고르지 않으면 등록하지 않는다.

| 티켓 | 제안 | 이유 |
|---|---|---|
| 종류 chore, 또는 크기 S(주문·돈·인증이 걸리지 않은 일) | plain · `claude` | 작은 일이라 방법론 없이 바로 처리한다 |
| 크기 M, 또는 주문·돈·인증이 걸린 일 | poteto · `claude` | pstack의 재현·검증·독립 리뷰를 거친다 |
| 원인·범위가 넓은 일, 크기 L | poteto · `claude` | pstack의 조사·병렬 서브에이전트가 필요하다 |

baton은 plain을 종류·크기·위험으로 막지 않는다. 크기 M·L이거나 주문·돈·인증이 걸린 이슈에는 사용자가 정했을 때만 `lead:plain`을 붙인다. plain은 독립 리뷰 없이 머지된다.

matt 흐름은 제안하지 않는다. 사용자가 직접 고를 때만 쓴다.

## 등록

이슈 본문 양식은 `baton issue template` 출력이다. 형식 검사와 같은 상수에서 나오므로 다른 곳에 양식을 베껴 두지 않는다. 초안 파일이 있어야 한다.

1. `baton issue lint <issue.md>`를 통과할 때까지 고친다. bug는 `## 재현` 절이 필수다. 절차를 모르면 "재현 전: 근거와 의심 조건", 필요 없으면 "재현 불필요: 이유"를 적는다. 재현 절차를 지어내지 않는다.
2. 초안 전문과 제안 리드를 보여주고 등록 승인과 리드 선택을 받는다. 등록하면 `h:ready`가 붙어 baton이 바로 구현을 시작한다는 것, 대상 저장소가 `~/.config/baton/projects.toml`에 없으면 아무도 집어 가지 않는다는 것을 함께 알린다.
3. 승인받으면 `baton issue create --repo <저장소 경로> --file <issue.md> --lead <claude|agy>`로 올린다. plain이나 matt 흐름이면 `--lead plain` 또는 `--lead matt`를 하나 더 붙인다. 저장소 기본값과 같은 값은 빼도 된다.
4. 먼저 머지돼야 하는 티켓이 있으면 초안의 `## 선행` 절에 `- #번호`로 적거나 `--after <번호>`를 붙인다(둘 중 하나). 순서 있는 묶음도 모두 `h:ready`로 올린다. baton은 선행 이슈가 머지(`h:merged` 또는 완료로 닫힘)되기 전에는 받지 않고, 머지되면 다음 tick에 받는다. 앞 티켓부터 올려 번호를 받은 뒤 뒤 티켓에 적는다.
5. 바로 실행하지 않고 사람이 나중에 정할 일이면 `--hold`를 붙인다. `h:ready` 대신 `h:followup`이 붙는다.
6. 이슈 URL과 고른 흐름·에이전트, 선행이 있으면 그 순서를 보고한다.

## 상태와 안 받히는 이유

- `baton status`: 진행 중인 티켓(단계, 경과, 사람 차례, 리드), 기다리는 후속 이슈, 사람이 알 것(`h:notes`). 배포 전에는 "사람이 알 것" 목록의 이슈 마지막 댓글에서 배포 때 할 일을 확인한다.
- `baton tick --dry-run`: 이번 tick이 무엇을 할지와 건너뛰는 이유. 실제로는 아무것도 하지 않는다.

`h:ready`인데 안 받히면 `--dry-run`의 이유를 보고, 흔한 원인을 확인한다.

- 형식 검사 실패: `gh issue view <n> --json body --jq .body`를 파일로 받아 `baton issue lint`로 오류를 본다. 고친 본문은 `gh issue edit <n> --body-file <파일>`로 넣는다.
- 저장소가 `~/.config/baton/projects.toml`에 없다.
- `## 선행`의 이슈가 아직 머지되지 않았다(`선행 #N 머지 대기`). 선행이 완료 없이 닫혔으면 절을 고치거나 그 이슈를 다시 연다.
- 이슈 작성자가 저장소 주인이 아니다.
- 동시 실행 상한(20)이 찼다.
- 에이전트 라벨이 둘이다(`lead:claude`와 `lead:agy`).
- 흐름 라벨이 둘이다(`lead:matt`와 `lead:plain`).

## 후속 이슈 실행

`baton status`의 "기다리는 후속 이슈"에서 고른다. 본문이 lint를 통과하는지 먼저 확인하고, 사용자가 실행을 정하면 `gh issue edit <n> -R <owner/name> --add-label h:ready`를 붙인다. 리드를 바꿀 때는 `--add-label lead:<값>`, `--remove-label lead:<값>`을 함께 쓴다.

## 저장소 등록

`baton init <저장소 경로>`가 `baton.toml` 초안, 라벨, `projects.toml` 항목, worktree 폴더, Herdr space를 만든다. 먼저 `--dry-run`으로 보여주고 승인받는다. `baton.toml`을 PR로 올리려면 `--pr`. 라벨만 다시 만들 때는 `baton labels ensure --repo <경로>`.

## 하지 않는 것

- `baton tick`을 `--dry-run` 없이 직접 돌리지 않는다. cron이 돌린다.
- `gh issue create`로 baton 이슈를 올리지 않는다. 양식 검사를 거치지 않는다.
- 사용자가 정하지 않았는데 `h:ready`를 붙이지 않는다. 붙이는 순간 세션이 뜬다.
- 비밀값을 이슈·댓글에 쓰지 않는다.

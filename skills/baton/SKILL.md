---
name: baton
description: baton CLI(/home/dev/code/baton/bin/baton)로 이슈를 baton에 올리고, 리드(흐름·에이전트)를 고르고, 진행 상태와 안 받히는 이유를 확인하고, 배포 전 사람이 알 것을 모아 보고, 후속 이슈를 정리하고, 저장소를 등록한다. "baton에 올려", "baton 상태", "왜 baton이 안 받아", "배포 때 할 일 뭐 있어", "후속 이슈 실행해", "baton 등록", /baton에 쓴다. /ticket이 등록할 때도 쓴다.
---

# baton

baton은 `/home/dev/code/baton/bin/baton`에 있는 CLI다. Hermes cron이 1분마다 `baton tick`을 돌려, 등록된 저장소에서 `baton:ready` 이슈를 집어 리드 세션을 띄운다. 이 스킬은 그 CLI를 쓰는 법이다. 옵션 상세는 `baton <명령> --help`와 `/home/dev/code/baton/README.md`를 본다.

## 라벨

| 라벨 | 뜻 |
|---|---|
| `baton:ready` | baton이 받을 차례. 다음 tick이 세션을 띄운다 |
| `baton:impl` | 세션 진행 중 |
| `baton:direct` | baton이 아니라 사용자와 대화 중인 세션이 직접 구현 중(`/ticket direct`). baton은 받지 않는다 |
| `baton:land` | 세션이 PR을 넘기고 끝남. baton이 머지를 확인해 마무리한다. 머지되지 못하면 원래 세션에 돌려주고, 세션이 없으면 새 세션이 같은 PR에서 이어 간다. 세 번 돌아오면 `baton:human`으로 묻는다 |
| `baton:human`, `baton:needs-you` | 세션이 질문을 남기고 멈춤. `baton answer <owner/name>#<번호> "<답>"`이 답을 댓글로 남기고 `baton:human`을 떼면 다음 tick에 이어간다. 답은 사용자가 정한 것만 넣는다 |
| `baton:followup` | 보류된 이슈. 사람이 `baton:ready`를 붙이기 전에는 실행되지 않는다. 세션은 후속 이슈를 보통 바로 실행(`baton:ready`)으로 올리고, 위험·운영 서버·비밀값·배포·실계좌를 건드리는 일, 실제 장·실서비스에서만 잴 수 있는 측정이 먼저인 일, 3단계를 넘는 후속의 후속만 보류한다. 정책·제품 결정은 세션이 정해 바로 실행하고 `baton:notes`로 알린다 |
| `baton:notes` | 사람이 알 것이 있다(배포 때 사람이 손으로 할 일, 이슈와 다르게 정한 것, 또는 세션이 마무리 댓글을 남기지 않음). 아래 "사람이 알 것" 절에서 모아 보고 뗀다 |
| `lead:claude`, `lead:agy` | 세션 에이전트. 없으면 저장소 `[lead] agent` |
| `lead:matt`, `lead:plain` | 흐름. matt는 Matt Pocock 스킬 세션, plain은 방법론 없는 세션. 없으면 저장소 `[lead] mode` |

## 리드 정하기

대상 저장소 `baton.toml`의 `[lead] mode`가 `poteto`나 `matt`일 때만 정한다. `script`면 건너뛰고 `--lead`를 쓰지 않는다.

제안하는 것은 흐름 하나다. 이유와 함께 제안하고 사용자가 고른 값을 쓴다. 사용자가 고르지 않으면 등록하지 않는다.

| 티켓 | 제안 흐름 | 붙이는 옵션 | 이유 |
|---|---|---|---|
| 종류 chore이고 주문·돈·인증이 걸리지 않은 일 | plain | `--lead plain` | 방법론 스킬 없이 이슈와 규칙만으로 바로 처리한다. 필수 검사와 수락 기준 증거로 머지되고, 크기 L만 독립 리뷰를 한 번 거친다 |
| 그 밖 | 저장소 기본 흐름 | 없음 | 기본이 poteto면 pstack 한 세션이 재현·검증·독립 리뷰를 거친다 |

사용자가 chore가 아닌 티켓에 plain을 고르면 그대로 붙인다. baton은 plain을 종류·크기·위험으로 막지 않는다. matt(Matt Pocock 스킬 한 세션)는 사용자가 직접 고를 때만 `--lead matt`로 붙인다.

진행 중인 세션이 `--from`으로 올리는 후속 이슈는 종류와 상관없이 baton이 `lead:plain`을 붙인다. 이 표로 정하지 않는다. `## 위험`이 `없음`이 아니면 `--hold` 없이도 보류로 올라간다.

에이전트와 모델은 사용자가 정해 둔 기본값을 쓴다. `baton setup show`가 저장소별 실제 값을 보여 준다. 이슈의 `lead:claude`·`lead:agy` 라벨은 그 기본값보다 앞서므로, `--lead <claude|agy>`는 사용자가 이 티켓만 다른 에이전트로 하자고 할 때 붙인다. 기본값을 바꾸는 일은 **setup-baton** 스킬이 맡는다.

## 등록

이슈 본문 양식은 `baton issue template` 출력이다. 형식 검사와 같은 상수에서 나오므로 다른 곳에 양식을 베껴 두지 않는다. 초안 파일이 있어야 한다.

1. `baton issue lint --repo <저장소 경로> <issue.md>`를 통과할 때까지 고친다. bug는 `## 재현` 첫 줄이 `재현함:`, `재현 전:`, `재현 불필요:` 중 하나로 시작해야 한다. `재현함:`은 `origin/main`에서 증상을 직접 본 경우에만 쓰고 본 곳(커밋, 명령·화면)을 적는다. 사용자 보고나 코드 추적만 있으면 `재현 전: 근거와 의심 조건`으로 적는다.
2. 초안 전문과 제안 리드를 보여주고 등록 승인과 리드 선택을 받는다. 등록하면 `baton:ready`가 붙어 baton이 바로 구현을 시작한다는 것, 대상 저장소가 `~/.config/baton/projects.toml`에 없으면 아무도 집어 가지 않는다는 것을 함께 알린다.
3. 승인받으면 `baton issue create --repo <저장소 경로> --file <issue.md>`로 올린다. "리드 정하기"에서 정한 옵션이 있으면 붙인다(`--lead plain`, `--lead matt`, `--lead <claude|agy>`).
4. 먼저 머지돼야 하는 티켓이 있으면 초안의 `## 선행` 절에 `- #번호`로 적거나 `--after <번호>`를 붙인다(둘 중 하나). 순서 있는 묶음도 모두 `baton:ready`로 올린다. baton은 선행 이슈가 머지(`baton:merged` 또는 완료로 닫힘)되기 전에는 받지 않고, 머지되면 다음 tick에 받는다. 앞 티켓부터 올려 번호를 받은 뒤 뒤 티켓에 적는다.
5. 바로 실행하지 않고 사람이 나중에 정할 일이면 `--hold`를 붙인다. `baton:ready` 대신 `baton:followup`이 붙는다.
6. 이슈 URL과 고른 흐름·에이전트, 선행이 있으면 그 순서를 보고한다.

## 상태와 안 받히는 이유

- `baton status`: 진행 중인 티켓(단계, 경과, 사람 차례, 리드), 기다리는 후속 이슈, 사람이 알 것(`baton:notes`) 건수.
- `baton tick --dry-run`: 이번 tick이 무엇을 할지와 건너뛰는 이유. 실제로는 아무것도 하지 않는다.

`baton:ready`인데 안 받히면 `--dry-run`의 이유를 보고, 흔한 원인을 확인한다.

- 형식 검사 실패: `--dry-run`이 오류를 함께 보여 준다. `gh issue view <n> --json body --jq .body`를 파일로 받아 고치고 `gh issue edit <n> --body-file <파일>`로 넣는다.
- 저장소가 `~/.config/baton/projects.toml`에 없다.
- `## 선행`의 이슈가 아직 머지되지 않았다(`선행 #N 머지 대기`). 선행이 완료 없이 닫혔으면 절을 고치거나 그 이슈를 다시 연다.
- 이슈 작성자가 저장소 주인이 아니다.
- 동시 실행 상한(20)이 찼다.
- 에이전트 라벨이 둘이다(`lead:claude`와 `lead:agy`).
- 흐름 라벨이 둘이다(`lead:matt`와 `lead:plain`).

## 사람이 알 것

`baton notes list`가 `baton:notes` 이슈의 마무리 댓글에서 "배포 때 할 일"과 "에이전트가 대신 정한 것"을 한 목록으로 모은다. 저장소 하나만 보려면 `--repo <저장소 경로>`. 배포 전에는 `baton notes list --deploy`로 "배포 때 할 일"만 뽑아 사용자에게 보고한다.

사용자가 목록을 확인했다고 하면 `baton notes clear`로 뗀다. 일부만 확인했으면 `baton notes clear <owner/name>#<번호> ...`로 그 이슈만 뗀다. 이 명령은 떼는 이슈의 목록을 다시 출력하므로, 그 사이 새로 붙은 이슈가 있으면 그 내용도 보고한다.

## 후속 이슈 정리

`baton status`의 "기다리는 후속 이슈"를 사용자와 함께 셋으로 가른다.

- **실행**: `gh issue view <n> --json body --jq .body`를 파일로 받아 `baton issue lint --repo <저장소 경로> <파일>`을 통과시킨다. 전에 올라온 bug는 `## 재현` 첫 줄이 없어 걸리므로 확인 정도를 채워 `gh issue edit <n> --body-file <파일>`로 고친다. 그 뒤 `gh issue edit <n> -R <owner/name> --add-label baton:ready`를 붙인다. 리드를 바꿀 때는 `--add-label lead:<값>`, `--remove-label lead:<값>`을 함께 쓴다.
- **둠**: 그대로 둔다.
- **닫음**: 하지 않기로 한 일은 이유를 댓글로 남기고 `gh issue close <n> -R <owner/name> --reason "not planned"`로 닫는다.

## 저장소 등록

`baton init <저장소 경로>`가 `baton.toml` 초안, 라벨, `projects.toml` 항목, worktree 폴더, Herdr space를 만든다. 먼저 `--dry-run`으로 보여주고 승인받는다. `baton.toml`을 PR로 올리려면 `--pr`. 라벨만 다시 만들 때는 `baton labels ensure --repo <경로>`.

## 하지 않는 것

- `baton tick`을 `--dry-run` 없이 직접 돌리지 않는다. cron이 돌린다.
- `gh issue create`로 baton 이슈를 올리지 않는다. 양식 검사를 거치지 않는다.
- 사용자가 정하지 않았는데 `baton:ready`를 붙이지 않는다. 붙이는 순간 세션이 뜬다.
- 사용자가 목록을 확인하기 전에 `baton notes clear`를 돌리지 않는다. 떼면 배포 때 할 일이 목록에서 사라진다.
- 비밀값을 이슈·댓글에 쓰지 않는다.

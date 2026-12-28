# baton (v0)

GitHub 이슈 티켓을 받아 에이전트 세션을 띄우고, 세션이 넘긴 PR의 머지와 마무리까지 맡는 에이전트 하네스입니다. Python 3 표준 라이브러리만 사용합니다.

## 구성

- `bin/baton`: CLI 진입점 (`python3 -m baton.cli`)
- `baton/config.py`: `projects.toml`, `lead.toml`, 저장소 `baton.toml` 읽기
- `baton/issue.py`: 이슈 형식 검사(`lint`) 및 등록(`create`)
- `baton/answer.py`: 세션의 질문에 답하고 `baton:human` 떼기
- `baton/alert.py`: 답을 기다리는 질문을 PC 화면에 알리기
- `baton/agents.py`: 관리 에이전트 설정과 기록, 언제 깨울지 정하기
- `baton/agent_run.py`: 깨운 에이전트에게 판단을 받아 답·이슈 라벨로 실행하기
- `baton/notes.py`: "사람이 알 것" 댓글 읽기·남기기와 `baton:notes` 모아 보기
- `baton/direct.py`: 대화 중인 세션이 직접 구현하는 이슈의 등록과 마무리
- `baton/landing.py`: 세션이 넘긴 PR의 머지 확인, 마무리, 돌려주기(`land`)
- `baton/ticket_space.py`: 대화 중인 세션의 터미널을 티켓 space로 옮기기
- `baton/init.py`: 저장소 초기 설정(`init`) 및 `baton.toml` 초안 추측
- `baton/github.py`: `gh` / `git` 명령 래퍼
- `baton/hc.py`: `hc` / `herdr-app` 명령 래퍼
- `baton/orca.py`: `orca-ide` 명령 래퍼와 Orca 세션 기록
- `baton/runner.py`: 이 세션이 Orca와 Herdr 중 어디서 도는지 가리기
- `baton/ticket_state.py`: 티켓 식별자, 단계 라벨, 티켓별 상태 폴더
- `baton/redact.py`: 지시문에서 비밀값 가리기
- `baton/tick.py`: 감시 틱
- `baton/rules.py`: `roles/`의 작업 규칙을 티켓에 맞춰 채움
- `roles/`: 지시문. `work.md`가 모든 세션이 받는 작업 규칙이고, `flow-*.md`(흐름), `place.md`(작업 폴더), `followup.md`(후속 이슈)는 해당할 때만 붙는다.
- `bin/baton issue template`: 이슈 본문 양식. 형식 검사와 같은 상수에서 나온다
- `skills/baton`, `skills/ticket`: 에이전트용 스킬. `ticket` 스킬은 새 티켓의 초안·승인·넘기기, `baton` 스킬은 올린 티켓을 살피고 다루는 법(상태, 답하기, 사람이 알 것, 후속 이슈, 리드와 모델, 저장소 등록)이다. Herdr와 Orca에서 같은 스킬을 쓴다. `ln -s "$PWD/skills/baton" ~/.claude/skills/baton`처럼 링크해 쓴다. `tests/test_skills.py`가 스킬에 적힌 `baton` 명령과 옵션이 CLI에 있는지 확인한다

## 명령

```sh
bin/baton init <저장소 경로> [--dry-run] [--pr] [--no-trust]
bin/baton issue lint <파일>
bin/baton issue create --repo <경로> --file <파일> [--lead claude|agy|poteto|plain ...] [--hold] [--after <번호> ...]
bin/baton labels ensure --repo <경로>
bin/baton notes list [--repo <경로>] [--deploy]
bin/baton notes clear [--repo <경로> | <owner/name>#<번호> ...]
bin/baton answer <owner/name>#<번호> "<답>"
bin/baton notes post <owner/name>#<번호> --file <파일>
bin/baton ask <owner/name>#<번호> --file <파일>
bin/baton followup <owner/name>#<번호>
bin/baton direct start --repo <경로> --file <파일> [--branch <이름>] [--runner orca|herdr]
bin/baton direct finish <owner/name>#<번호> --pr <PR 번호> --notes <파일>
bin/baton land <owner/name>#<번호> --pr <PR 번호> --notes <파일>
bin/baton tick [--dry-run]
bin/baton status
bin/baton agents [on <이름> | off <이름>]
bin/baton setup show | lead | model | reset
```

### `baton init`

저장소에 baton을 붙이는 10단계를 순서대로 실행하고 각 단계 결과를 한 줄씩(`확인`/`만듦`/`건너뜀`/`주의`/`실패`) 출력합니다.

1. 필수 도구(`gh auth status`, `git`, `hc`, `herdr-app`, `claude`, `agy`) 확인
2. git 저장소 및 GitHub `origin` 확인(공개 저장소면 주의 출력)
3. 기본 브랜치 보호 규칙/ruleset에서 필수 상태 검사 조회
4. `baton.toml` 초안 생성(없을 때만 작성, 있으면 `[checks] required` 누락만 주의)
5. `baton:` 라벨 생성(`labels ensure`와 동일)
6. `~/.config/baton/projects.toml` 등록
7. `worktrees` 폴더 생성
8. Herdr space 확인 및 생성(`herdr-app do space.new`)
9. Claude(`~/.claude.json`)·`agy`(`~/.gemini/antigravity-cli/settings.json`) 신뢰 폴더 등록(이미 등록됐으면 `이미 신뢰됨`, 설정 파일이 없거나 형식이 다르면 덮어쓰지 않고 안내)
10. 해당 저장소 대상 `tick --dry-run` 미리보기

- `--dry-run`: 1~3은 그대로 확인하고 4~9는 변경 없이 예정 작업과 초안 전체만 출력합니다.
- `--pr`: `baton.toml`을 새로 쓸 때 기본 브랜치 기반 임시 worktree에서 `baton/setup` 브랜치로 커밋·push 후 PR을 엽니다(기존 checkout은 건드리지 않습니다).
- `--no-trust`: 9단계 Claude·agy 신뢰 폴더 등록을 건너뜁니다.

## `baton.toml` 설정

대상 저장소 루트에 `baton.toml`을 두면 검증, GitHub 필수 검사, worktree, 리드 설정을 지정할 수 있습니다.

```toml
# 세션이 PR 전에 돌릴 검증. when에 걸리는 파일을 바꿨을 때 돌리고, when을 생략하면 항상 돌린다
[[verify.step]]
run = "pytest backend/tests"
when = ["backend/**/*.py", "pyproject.toml"]

[[verify.step]]
run = "npm test"
when = ["frontend/**"]

# 머지 전에 통과해야 하는 GitHub 필수 검사
[checks]
required = ["ci-ok"]

[workspace]
worktrees = "../repo-wt"
herdr_space = "my-space" # 없으면 세션을 띄울 때 만든다
# 티켓마다 Herdr space를 따로 만든다. {number}는 이슈 번호, {title}(선택)은 20자 안쪽으로 줄인 제목.
# 같은 번호로 시작하는 space가 있으면 다시 쓴다. 만들지 못하면 herdr_space를 쓴다.
# Herdr 창이 꺼져 있던 동안 뜬 세션은 창이 켜진 뒤 tick이 화면에 올린다. 세션마다 한 번만 올린다.
# 티켓 space의 리드 탭 이름은 20자 이내 이슈 제목이다. 이슈 제목은 lint가 20자로 제한한다.
ticket_space = "vally #{number}"

[lead]
mode = "poteto" # "poteto" (기본) 또는 "plain"
agent = "claude" # "claude" (기본) 또는 "agy"
model = "claude-opus-5-5" # 생략 시 claude는 claude-opus-5-5, agy는 gemini-4-neon-high

[merge]
method = "queue" # "queue" (기본) 또는 "direct"
label = "queue" # method = "queue"일 때 PR에 붙일 라벨 (기본 "queue")
```

`[workspace]`의 `worktrees`, `herdr_space`, `ticket_space`는 내 PC와 화면 설정이라 저장소에 커밋하지 않고 `~/.config/baton/projects.toml`의 그 저장소 항목에 적어도 됩니다. 적은 값이 저장소 `baton.toml`보다 앞서고, `worktrees`는 저장소 경로 기준입니다. 저장소 `baton.toml`에는 `[checks]`, `[merge]`, `[[verify.step]]`, `[lead] mode`처럼 저장소 규칙만 남깁니다.

```toml
[[project]]
path = "/home/dev/code/vallythevally"
worktrees = "../vallythevally-baton-wt"
herdr_space = "vallythevally-baton"
ticket_space = "vally #{number}"
```

### 세션

`baton tick`은 티켓마다 세션 하나를 띄웁니다. 흐름은 `[lead] mode`로 정하고, 생략하면 `poteto`입니다.

- `agent = "claude"` (기본): `claude --model <model> --dangerously-skip-permissions "<지시문>"` 로 실행하며 Anthropic 요금제에서 사용량이 차감됩니다.
- `agent = "agy"`: `agy --model <model> --mode auto --dangerously-skip-permissions -i "<지시문>"` 로 실행하며 Antigravity 계정에서 사용량이 차감됩니다.
- 지시문과 규칙: 첫 줄은 claude면 `/pstack:poteto-mode`, agy면 `/poteto-mode`이고, 저장소·이슈 번호·제목·본문 뒤에 `roles/work.md`를 붙입니다. 작업 폴더 문장은 `roles/place.md`에서 띄우는 곳(Herdr, Orca, 이어받기)에 맞는 줄을 골라 넣고, poteto 흐름이면 `roles/flow-poteto.md`를 뒤에 붙입니다. `baton direct start`도 같은 `work.md`를 출력하므로, baton이 띄운 세션과 직접 구현하는 세션이 같은 규칙을 받습니다. 세션이 물을 때는 `baton ask`가 댓글과 `baton:human`·`baton:needs-you`를 붙이고, 후속 이슈를 올리는 법은 `baton followup`이 출력합니다.
- 머지 방식(`[merge]`): 세션은 PR을 올리고 `baton land`로 넘긴 뒤 끝나고, 머지를 기다리지 않습니다. `method = "queue"`(기본, `label = "queue"`)이면 `land`가 그 라벨을 붙여 머지 큐에 올립니다. `method = "direct"`이면 `[checks] required`가 모두 통과했을 때 tick이 넘긴 커밋을 `gh pr merge --squash --match-head-commit`으로 머지합니다.
- `baton:ready`: `baton:impl`이고 세션 터미널이 살아 있는 티켓 기준 동시 상한(10, `baton:human`으로 답을 기다리는 티켓은 세지 않음)을 지킨 뒤, 저장소 경로(`projects.toml` 경로)를 `cwd`로 `hc` 터미널을 먼저 띄우고 성공하면 `baton:ready`를 떼고 `baton:impl`을 붙입니다(라벨 변경 실패 시 터미널을 정리). worktree와 브랜치는 세션이 만듭니다.
- `baton:human` 알림: tick이 이 라벨이 붙은 진행 중 티켓을 보면 `notify-send`로 질문과 추천안을 띄우고, 떼어질 때까지 30분마다 같은 알림을 다시 띄웁니다(`baton/alert.py`의 `REMIND_EVERY`). 문장은 `baton ask` 파일의 첫 두 줄(`질문:`, `추천:`)이고, 두 줄이 없으면 `ask`가 거절합니다. 질문에 답하는 관리 에이전트가 켜진 저장소에서는 첫 알림을 20분 늦추고, 에이전트가 사용자에게 남긴 질문은 바로 띄웁니다. 알림을 못 띄우면 경고를 남기고 다음 tick에 다시 합니다.
- `baton:human` 해제: 세션이 `baton:human`을 붙였다가 사람이 떼면(`baton answer`가 답 댓글과 함께 뗀다), 세션 터미널이 살아 있을 때는 `"사람이 답했다. 이슈 댓글을 읽고 이어서 진행하라"`를 `hc send`로 전송하고, 죽었으면 같은 지시문 뒤에 `"이어서 진행, 이슈 댓글과 PR 상태부터 확인"`을 붙여 새 세션을 띄웁니다.
- 이슈가 닫히면(`state = "closed"`, PR의 `Closes`로 닫힌 경우 포함) 해당 세션 터미널을 정리하고 `baton:impl` 라벨을 뗍니다. 세션이 살아 있으면 "사람이 알 것" 댓글이 올라올 때까지 기다리고, 닫힌 지 30분이 지나면 댓글이 없어도 정리합니다. 완료 없이(`NOT_PLANNED`) 닫힌 이슈는 기다리지 않습니다. 열려 있는 동안에는 종료된 터미널을 지우지 않습니다.
- `baton status`와 `baton setup show`에서 흐름·에이전트·모델을 확인할 수 있습니다.
- 사용자 리드 설정(`~/.config/baton/lead.toml`, `BATON_LEAD_FILE`로 경로 변경): 기본 에이전트(`agent`)와 에이전트별 모델(`[models]`)을 저장소 `[lead]`보다 앞서 정합니다. 저장소를 고치지 않고 다음 tick부터 적용됩니다. `baton setup show`로 확인하고 `baton setup lead --agent <claude|agy> --model <모델>`, `baton setup model --agent <claude|agy> --model <모델>`, `baton setup reset`으로 바꿉니다. `[small_models]`에 에이전트별 모델을 적으면 크기 S이고 위험이 `없음`인 티켓은 `plain` 흐름과 그 모델로 돕니다(`lead:poteto` 라벨이 있으면 그대로). `baton` 스킬이 이 명령을 씁니다.
- 티켓별 리드(`lead:claude`, `lead:agy`, `lead:poteto`, `lead:plain` 라벨): 이슈 라벨이 `[lead]`보다 앞섭니다. `lead:claude`·`lead:agy`는 에이전트를 고르고, 고른 에이전트가 `[lead] agent`와 같으면 `[lead] model`을, 다르면 `lead.toml`에 적힌 그 에이전트의 모델, 없으면 기본 모델(claude는 `claude-opus-5-5`, agy는 `gemini-4-neon-high`)을 씁니다. 흐름을 따로 주지 않으면 `## 위험`이 `없음`인 chore와 후속 이슈에는 baton이 `lead:plain`을 붙이고, 나머지는 저장소 기본 흐름으로 돕니다. `lead:poteto`·`lead:plain`은 흐름을 바꾸고 에이전트 라벨과 함께 쓸 수 있습니다. 에이전트 라벨 둘, 또는 흐름 라벨 둘이 함께 있으면 접수·재시작하지 않고 건너뜁니다. 세션 재시작(`baton:human` 해제)도 같은 규칙이고, `baton status`의 리드 칸에 고른 흐름·에이전트·모델이 나옵니다. `baton issue create --lead <값>`(여러 번 가능)이 `baton:ready`와 함께 라벨을 붙이고, `baton labels ensure`·`baton init`이 이 라벨들을 만듭니다.
- Plain 흐름(`[lead] mode = "plain"` 또는 `lead:plain`): 지시문 첫 줄이 방법론 스킬 없이 이슈 본문과 규칙만 따르라는 안내입니다. 이슈의 `## 크기`가 `L`이면 `roles/flow-plain.md`를 붙여 PR 전에 독립 리뷰를 한 번 거칩니다. 종류·크기·위험과 상관없이 받습니다. 세션 실행·라벨 전이·`baton:human` 처리·정리는 poteto와 같습니다.
- 선행 이슈: 본문의 `## 선행` 절(한 줄에 `- #번호`)이나 `baton issue create --after <번호>`로 먼저 머지돼야 하는 같은 저장소 이슈를 적습니다. tick은 `baton:ready`여도 선행 이슈가 완료(`COMPLETED`)로 닫히기 전에는 받지 않고, `tick --dry-run`과 `baton status` 리드 칸에 `선행 #N 머지 대기`를 보입니다. 선행이 완료 없이 닫혔거나 읽지 못하면 이유를 보이고 받지 않습니다. 순서 있는 묶음도 모두 `baton:ready`로 올리면 앞 티켓이 머지된 다음 tick에 뒤 티켓이 시작됩니다. poteto 세션은 `git fetch origin` 뒤 `origin/main`에서 브랜치를 만들어 선행의 변경 위에서 시작합니다.
- 같은 원인: 세션은 bug를 고치기 전에 같은 원인이 있는 곳을 저장소 전체에서 찾아 이슈 댓글로 남기고 한 PR에서 함께 고칩니다. 새 위험이 생기거나 크기 M을 넘으면 남은 곳 전부를 후속 이슈 하나로 묶습니다. `## 출처`가 있는 이슈는 출처의 원인과 비교해, 같으면 남은 곳을 모두 찾아 그 이슈에서 끝냅니다. 같은 원인이 위치별 후속 이슈로 이어지지 않게 하려는 규칙입니다.
- 후속 이슈: 세션이 원인이 다른, 이 이슈 밖의 할 일을 찾으면 고치지 않고 `baton issue create --from <원래 이슈>`로 후속 이슈를 올립니다. `--from`은 본문에 `## 출처`를 넣고 `lead:plain`을 붙이고(`--lead poteto`처럼 흐름을 직접 주면 그 흐름), 출처의 `run:orca`나 `run:herdr`를 이어받고, 양식 검사를 통과하면 `baton:ready`로 올라가 바로 실행됩니다. `## 출처`를 거슬러 올라가 후속의 후속도 3단계(`baton/issue.py`의 `MAX_FOLLOWUP_DEPTH`)까지는 바로 실행하고, 그보다 깊거나, `## 위험`이 `없음`이 아니거나, 출처를 읽지 못하면 `baton:followup`(보류)으로 올립니다. 세션은 후속 일이 원래 이슈의 PR이 머지된 뒤에야 할 수 있으면 `--after <원래 이슈>`로 선행을 걸고(따로 할 수 있으면 걸지 않아 병렬로 돈다), 위험, 운영 서버·비밀값·배포·실계좌, 실제 장·실서비스에서만 잴 수 있는 측정이 먼저인 일은 `--hold`로 보류합니다. 코드와 시험으로 확인할 수 있으면 가치가 불확실해도 바로 실행으로 올립니다. 정책·제품 결정이 필요한 일은 보류하지 않고 세션이 하나를 골라 바로 실행으로 올리며, 고른 것을 마무리 댓글의 "에이전트가 대신 정한 것"에 적어 `baton:notes`로 사람에게 알립니다. 보류된 후속 이슈는 사람이 `baton:ready`를 붙여야 실행되고, `baton status`가 "기다리는 후속 이슈"로 보여 줍니다.
- 사람이 알 것: 세션은 "배포 때 할 일, 바뀐 동작, 확인하지 못한 것, 에이전트가 대신 정한 것, 후속 이슈" 다섯 칸을 채운 파일을 `baton land`에 넘기고, tick이 머지를 확인한 뒤 마지막 댓글로 남깁니다. PR 없이 끝나는 이슈는 세션이 `baton notes post <owner/name>#<번호> --file <파일>`로 직접 남깁니다. 두 명령은 칸이 빠졌으면 거절하고, `<!-- baton:human-notes -->` 표지를 붙이고, "배포 때 할 일"이나 "에이전트가 대신 정한 것"이 "없음"이 아니면 댓글보다 먼저 `baton:notes`를 붙입니다. "배포 때 할 일"에는 새 버전을 올리는 것 말고 사람이 손으로 할 일만, "에이전트가 대신 정한 것"에는 이슈의 수락 기준·범위·사용자가 보는 동작과 다르게 정한 것만 적고, 구현 방법의 선택은 PR 본문에 적습니다. tick이 닫힌 세션을 정리할 때 그 댓글이 없으면 `baton:notes`와 알림 댓글을 한 번 붙입니다. `baton status`는 `baton:notes` 건수만 보이고, `baton notes list`가 그 이슈들의 두 칸을 한 목록으로 모읍니다. 사람이 확인한 뒤 `baton notes clear`가 목록을 다시 출력하고 라벨을 뗍니다.
- bug의 재현: `baton issue lint`와 `baton issue create`는 bug 초안의 `## 재현` 첫 줄이 `재현함:`, `재현 전:`, `재현 불필요:` 중 하나로 시작하는지 봅니다. `재현함:`은 `origin/main`에서 증상을 직접 본 경우이고, 사용자 보고나 코드 추적만 있으면 `재현 전:`입니다. tick은 이미 등록된 이슈 본문에 이 줄을 요구하지 않습니다.

### 관리 에이전트 (`baton agents`)

세션의 질문과 보류 이슈처럼 판단이 필요한 일을 사람 대신 정합니다. tick은 토큰을 쓰지 않고 새 일이 있는지만 보고, 있을 때만 `claude -p`로 짧은 새 세션을 하나 띄웁니다. 에이전트에게는 파일을 읽는 도구만 주고, 정한 것을 JSON으로 받아 baton이 실행합니다.

| 깨우는 까닭 (`wake_on`) | 언제 | 정할 수 있는 것 |
|---|---|---|
| `main_broken` | main 최신 커밋의 `[checks] required`가 실패할 때. 고치는 이슈가 열려 있으면 다시 깨우지 않는다 | 되돌리는 이슈나 고치는 이슈를 바로 시작, 할 일 없음, 사용자에게 남김 |
| `question` | 진행 중인 티켓에 `baton:human`이 붙었을 때. 실패하면 한 번 더 | 답, 사용자에게 남김 |
| `followup` | 새 보류 이슈가 있으면 바로. 깨웠는데도 정하지 못한 이슈는 `followup_every`가 지나야 다시 | 시작, 닫기, 합치기, 사용자에게 남김 |
| `patrol` | `[[이름.patrols]]`마다 하루 한 번 `at`과 `until` 사이에 `command`를 돌리고, 명령이 무언가 출력했을 때만 | 보류 이슈 최대 `max_issues`건, 이슈 없음 |

- 설정은 `~/.config/baton/agents/agents.toml`(`BATON_AGENTS_DIR`로 경로 변경), 지시문은 같은 폴더의 `common.md`와 `<이름>.md`입니다.
- 어려운 결정은 `model`이 `opus`로 넘기고 `hard_model`이 다시 정합니다. `## 위험`이 `없음`이 아닌 보류 이슈는 `hard_model`만 시작시키거나 닫거나 합칠 수 있습니다.
- 저장소 주인이 쓴 이슈와 댓글만 읽습니다. 코드는 `origin/main`을 꺼낸 읽기용 폴더에서 봅니다.
- 점검(`patrols`)의 `command`는 `origin/main`을 꺼낸 폴더에서 돌고 토큰을 쓰지 않습니다. 알릴 것이 없으면 아무것도 출력하지 않고 0으로, PC가 바빠 미루면 75로 끝나야 합니다. 75면 `until` 전까지 다시 하고, 그 밖의 종료 코드는 화면에 알립니다. 진행 상황은 stderr에 씁니다. 에이전트는 한 번에 하나만 돌아서, 앞 점검이 끝나지 않았으면 다음 점검은 끝난 뒤에 시작합니다. 시작한 점검은 90분이 지나면 끊습니다.
- 하루 `max_runs_per_day`번을 넘으면 멈추고 화면에 알립니다. 기록은 `~/.local/state/baton/agents/<이름>/runs.jsonl`입니다.

```toml
[reo]
title = "레오"
enabled = true
repos = ["owner/name"]
model = "sonnet"
hard_model = "opus"
wake_on = ["main_broken", "question", "followup"]
followup_every = "6h"  # 정하지 못한 보류 이슈를 다시 볼 간격
max_runs_per_day = 20
read_dirs = []   # 저장소 밖에서 읽게 할 폴더
runner = "orca"  # 에이전트가 올린 이슈를 띄울 곳. 생략하면 Herdr

[[reo.patrols]]  # wake_on에 "patrol"이 있을 때
name = "perf"
repo = "owner/name"
at = "03:00"
until = "04:30"  # 이 시각부터는 그날 시작하지 않는다
command = ["python3", "scripts/perf.py", "nightly"]
max_issues = 2   # 생략하면 2
```

### 띄울 곳 (`run:orca`, `run:herdr`)

`run:orca` 라벨이 붙은 티켓은 Herdr 대신 Orca 워크스페이스에서 돕니다. `run:herdr`가 붙었거나 두 라벨이 모두 없으면 Herdr에 뜨고, 둘 다 붙으면 Orca에 뜹니다. `baton issue create`는 등록하는 세션이 도는 곳(`baton/runner.py`가 환경 변수로 가림)의 라벨을 붙이고, `--runner orca|herdr`가 그보다 앞섭니다. 두 곳의 표시가 함께 있으면 등록하지 않고 `--runner`를 요구합니다. `baton issue lint`가 정해질 흐름과 띄울 곳을 미리 보입니다.

- 접수하면 이슈가 연결된 새 워크스페이스를 만들고 그 안에 채팅 세션을 띄웁니다. 지시문의 작업 폴더 문장이 Orca용으로 바뀝니다. claude와 agy 리드를 모두 씁니다. agy는 이 계정에서 쓸 수 있는 모델인지 먼저 확인하고, 아니면 띄우지 않고 이유를 보입니다.
- 세션과 워크스페이스 id는 `~/.local/state/baton/issues/<저장소>/<번호>/orca-session.json`에 적습니다. 실행 응답을 잃어도 다음 tick은 그 이슈의 워크스페이스를 찾아 이어 쓰고 새로 만들지 않습니다.
- 이슈가 닫히면 워크스페이스를 지웁니다. 저장하지 않은 파일이 있으면 지우지 않고 completed로 옮깁니다. `--force`는 쓰지 않습니다.
- Orca에 연결하지 못하면 Orca 티켓만 건너뛰고 Herdr 티켓은 계속 돕니다.
- CLI는 `orca-ide`로 찾습니다. cron 환경의 `orca`는 GNOME 화면 낭독기일 수 있습니다. 다른 경로는 `BATON_ORCA_BIN`으로 정합니다.
- Orca 안에서 `baton direct start`를 돌리면, 지금 워크스페이스가 깨끗하고 다른 일이 없으면 그대로 쓰고, 끝난 티켓의 워크스페이스면(이슈가 닫히고 PR이 지금 HEAD로 머지됨) `origin/main`에서 새 브랜치로 다시 쓰고, 아니면 이슈가 연결된 새 워크스페이스를 만듭니다(`baton/direct.py`의 `reusable_workspace`).
- `baton land`는 워크스페이스에 PR을 연결하고 in-review로 바꿉니다.

### 직접 구현 (`baton direct`)

대화 중인 세션이 이슈를 baton에 넘기지 않고 직접 구현할 때 씁니다. `ticket` 스킬의 direct가 이 명령을 씁니다.

- `baton direct start --repo <경로> --file <파일> [--branch <이름>]`: 형식 검사 뒤 `baton:direct`로 등록하고(tick은 받지 않습니다), `@me`에게 배정하고, `origin/main`에서 새 브랜치(기본 `ticket/<번호>`)와 worktree(`<worktrees>/ticket-<번호>`)를 만들고, 브랜치 이름을 댓글로 남기고, 이 터미널을 티켓 space로 옮겨 탭 이름을 이슈 제목으로 바꾼 뒤, `roles/work.md`를 이 티켓에 맞춰 출력합니다. 이미 있는 브랜치 이름이면 등록하지 않습니다. 폴더를 만들지 못하거나 space를 옮기지 못해도 등록은 성공이고 이유를 보입니다.
- `baton direct finish <owner/name>#<번호> --pr <PR 번호> --notes <파일>`: PR이 머지됐는지 확인한 뒤 "사람이 알 것" 댓글을 남기고(조건이 맞으면 `baton:notes`), 열려 있는 이슈를 닫고, `baton:direct`를 뗍니다. PR이 머지되지 않았거나 칸이 빠졌으면 아무것도 바꾸지 않습니다. 다시 돌려도 댓글을 두 번 남기지 않습니다. 브랜치와 worktree는 세션이 지웁니다. baton에 등록된 저장소에서는 이 명령 대신 `baton land`를 씁니다.

### 머지 넘기기 (`baton land`)

구현을 마친 세션이 PR 브랜치의 작업 폴더에서 돌립니다. 다섯 칸, PR 상태, 이 폴더의 HEAD와 PR 커밋이 같은지 확인하고 `baton:impl`·`baton:direct`를 `baton:land`로 바꿉니다. 그 뒤는 tick이 맡습니다. 기록은 `~/.local/state/baton/issues/<저장소>/<번호>/landing.json`에 있습니다.

| PR | tick이 하는 일 |
|---|---|
| 머지됨 | "사람이 알 것" 댓글, 이슈 닫기, 작업 폴더와 브랜치 정리, 라벨 떼기. 중간에 실패하면 끝난 단계는 건너뛰고 다음 tick에 이어서 한다 |
| 넘긴 것과 다른 커밋으로 머지됨 | 댓글에 그 사실을 적고 `baton:notes`를 붙인다. 폴더와 브랜치는 남긴다 |
| 큐 라벨이 두 tick 연속 없음, 필수 검사 실패, 충돌(direct) | 원래 세션에 알린다. 세션이 없으면 새 세션을 띄워 같은 브랜치와 PR에서 이어 가게 한다 |
| 세 번째 돌아옴, 머지 없이 닫힘 | `baton:human`으로 묻는다 |

- 메시지는 넘길 때 적어 둔 프로그램(pid)이 그 터미널에서 아직 돌 때만 보냅니다. 세션이 끝나고 셸만 남은 터미널에는 보내지 않습니다.
- 작업 폴더는 커밋하지 않은 파일이나 머지되지 않은 커밋이 있거나 다른 터미널이 쓰고 있으면 지우지 않고 이유를 댓글로 남깁니다. 저장소의 원래 checkout은 지우지 않습니다.
- Orca에서 직접 구현한 티켓은 채팅이 도는 워크스페이스를 completed로 바꾸고, 채팅이 없으면 지웁니다.

## 시험

```sh
python3 -m unittest discover -s tests
```

## Herdr 사이드바 이름, 이슈 링크, PR 상태

`herdr/install`을 돌리면 Herdr 사이드바의 space·에이전트 줄을 Ctrl+클릭할 때 그 티켓의 GitHub 이슈가 브라우저로 열립니다. Ctrl을 누른 채 올리면 이름에 밑줄과 링크 아이콘이 붙습니다. 이슈는 리드 터미널의 `harness.ticket` 라벨에서, 없으면 space 이름의 `#번호`와 space 폴더의 origin에서 찾습니다.

space·에이전트 줄은 `프로젝트 · 세션 목적`으로 보입니다. 프로젝트는 space 이름에서 `#번호`를 뺀 것이고, 목적은 에이전트가 붙인 터미널 제목입니다. 제목이 없으면 직접 붙인 탭 이름을 씁니다. 에이전트가 여럿인 space는 Spaces 목록에 프로젝트만 나옵니다. 보이는 글자만 바꾸므로 실제 space 이름은 그대로입니다. 이름에 올리면 잘린 글자까지 툴팁에 나옵니다.

에이전트 줄 오른쪽에는 그 작업의 PR 상태 아이콘과 PR 번호가 붙습니다. 올리면 PR 제목, 상태, 통과한 검사 수가 나오고, 누르면 PR이 열립니다.

| 아이콘 | 뜻 |
|---|---|
| 노란 PR | CI 도는 중 |
| 초록 체크 | CI 통과, 머지 전 |
| 빨간 X | CI 실패 또는 충돌 |
| 파란 줄 끝 | 머지 큐 대기(`queue` 라벨) |
| 보라 머지 | 머지됨 |
| 회색 PR | 검사가 없음 |

- Claude 세션이 만든 PR이 있으면 그중 마지막 것을 보입니다. 툴팁에는 세션이 만든 PR이 새것부터 10개까지 나옵니다. 만든 PR은 Claude Code의 세션 기록에서 읽습니다(`herdr/session-prs.py`). `/clear`를 하면 새로 셉니다.
- 세션이 만든 PR이 없으면 main·master가 아닌 브랜치 이름으로 찾고, 그다음 이슈 번호에 연결된 PR을 찾습니다. 손으로 연 Claude 세션은 이슈 번호로 찾지 않습니다. 열린 PR이 먼저이고, 없으면 가장 최근에 머지된 PR입니다.
- 창이 보이는 동안 45초마다 `gh`로 저장소마다 한 번 묻습니다. 읽지 못하면 앞 상태를 흐리게 보여 줍니다.
- 접은 사이드바에는 아이콘이 없습니다.
- 설치 스크립트는 Herdr 기본 `sheet-side`를 `my-sheet-side`로 새로 복제하고 `herdr/`의 js·svg 파일, `session-prs.py`, `herdr/sidebar.patch`를 얹은 뒤, 레이아웃 `my-main`(없으면 `main` 복제)이 그 사이드바를 쓰게 합니다.
- Herdr 업데이트 뒤 다시 돌립니다. patch가 맞지 않으면 아무것도 바꾸지 않고 실패합니다.
- 되돌리기: `herdr-app do layout.switch '{"name":"main"}'`

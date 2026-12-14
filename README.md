# baton (v0)

GitHub 이슈 티켓을 접수해 구현·검증·리뷰를 거쳐 "PR 준비됨(`h:ship-wait`)" 상태까지 자동으로 진행하는 에이전트 하네스입니다. Python 3 표준 라이브러리만 사용합니다.

## 구성

- `bin/baton`: CLI 진입점 (`python3 -m baton.cli`)
- `baton/config.py`: `projects.toml`, `models.toml`, 저장소 `baton.toml` 읽기
- `baton/issue.py`: 이슈 형식 검사(`lint`) 및 등록(`create`)
- `baton/init.py`: 저장소 초기 설정(`init`) 및 `baton.toml` 초안 추측
- `baton/github.py`: `gh` / `git` 명령 래퍼
- `baton/hc.py`: `hc` / `herdr-app` 명령 래퍼 및 OSC 7501 상태 보고
- `baton/flow.py`: 다음 행동을 결정하는 순수 상태 기계(`next_action`)
- `baton/statusboard.py`: 이슈 상태판 댓글 생성·갱신
- `baton/lead.py`: 티켓 리드 실행기
- `baton/tick.py`: 감시 틱
- `roles/`: 역할별 지시문 (`implementer.md`, `reviewer.md`)
- `models.toml`: 기본 에이전트·모델 설정
- `issue-template.md`: 이슈 초안 형식

## 명령

```sh
bin/baton init <저장소 경로> [--dry-run] [--pr]
bin/baton issue lint <파일>
bin/baton issue create --repo <경로> --file <파일>
bin/baton labels ensure --repo <경로>
bin/baton tick [--dry-run]
bin/baton lead <owner/name>#<번호>
bin/baton step run <owner/name>#<번호> [--max-minutes N]
bin/baton step decide <owner/name>#<번호> <선택> [--note TEXT | --note-file PATH]
bin/baton step status <owner/name>#<번호>
bin/baton status
bin/baton models [--repo <경로>]
```

### `baton init`

저장소에 baton을 붙이는 10단계를 순서대로 실행하고 각 단계 결과를 한 줄씩(`확인`/`만듦`/`건너뜀`/`주의`/`실패`) 출력합니다.

1. 필수 도구(`gh auth status`, `git`, `hc`, `herdr-app`, `models.toml` 에이전트) 확인
2. git 저장소 및 GitHub `origin` 확인(공개 저장소면 주의 출력)
3. 기본 브랜치 보호 규칙/ruleset에서 필수 상태 검사 조회
4. `baton.toml` 초안 생성(없을 때만 작성, 있으면 `[checks] required` 누락만 주의)
5. `h:` 라벨 생성(`labels ensure`와 동일)
6. `~/.config/baton/projects.toml` 등록
7. `worktrees` 폴더 생성
8. Herdr space 확인 및 생성(`herdr-app do space.new`)
9. `agy` 신뢰 폴더 목록 확인
10. 해당 저장소 대상 `tick --dry-run` 미리보기

- `--dry-run`: 1~3, 9는 그대로 확인하고 4~8은 변경 없이 예정 작업과 초안 전체만 출력합니다.
- `--pr`: `baton.toml`을 새로 쓸 때 기본 브랜치 기반 임시 worktree에서 `baton/setup` 브랜치로 커밋·push 후 PR을 엽니다(기존 checkout은 건드리지 않습니다).

### `baton step`

티켓을 판단 모드로 진행하고 멈춘 지점의 판단을 기록·조회합니다.

- `baton step run <owner/name>#<번호> [--max-minutes N]`: `h:ship-wait`에 들어가거나 판단이 필요할 때까지 진행합니다. 판단이 필요하면 `h:human` 대신 handoff 폴더에 `decision-<n>.json`을 남기고 멈춥니다(종료 코드: `0` ship-wait, `10` 판단 필요, `11` 시간 초과, `2` 오류).
- `baton step decide <owner/name>#<번호> <선택> [--note TEXT | --note-file PATH]`: 열린 판단 요청에 대해 `send-back`, `retry-checks`, `dismiss-review`, `restart-worker`, `ask-human` 중 하나를 실행하고 `decision-<n>.json`과 이력에 기록합니다(티켓당 판단 상한 3회, 초과 시 `h:human` 전환).
- `baton step status <owner/name>#<번호>`: 현재 단계·라벨, PR 번호·HEAD 앞 8자, 최근 이력 2개, 열린 판단 요청, 판단 수/상한을 5줄 이내로 출력합니다.

## `baton.toml` 설정

대상 저장소 루트에 `baton.toml`을 두면 검증, GitHub 필수 검사, worktree, 모델 설정을 지정할 수 있습니다.

```toml
# 항상 실행할 로컬 검증 명령 (기존 방식) 및 로컬 검증 시간 상한(분, 기본 30)
[verify]
local = ["python3 -m unittest"]
timeout_minutes = 30

# 변경 파일 glob(when)에 따라 선택 실행할 검증 단계 (when 생략 시 항상 실행)
[[verify.step]]
run = "pytest backend/tests"
when = ["backend/**/*.py", "pyproject.toml"]

[[verify.step]]
run = "npm test"
when = ["frontend/**"]

# PR에서 기다릴 GitHub Actions 필수 검사 (로컬 검증 시간과 별도로 대기, 기본 30)
[checks]
required = ["ci-ok"]
timeout_minutes = 30

[workspace]
worktrees = "../repo-wt"
herdr_space = "my-space"

[models.implementer]
agent = "agy"
model = "gemini-4-hydrogen-high"

[models.reviewer]
agent = "agy"
model = "gemini-4-neon-high"
```

## 시험

```sh
python3 -m unittest discover -s tests
```

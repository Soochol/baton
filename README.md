# baton (v0)

GitHub 이슈 티켓을 접수해 구현·검증·리뷰를 거쳐 "PR 준비됨(`h:ship-wait`)" 상태까지 자동으로 진행하는 에이전트 하네스입니다. Python 3 표준 라이브러리만 사용합니다.

## 구성

- `bin/baton`: CLI 진입점 (`python3 -m baton.cli`)
- `baton/config.py`: `projects.toml`, `models.toml`, 저장소 `baton.toml` 읽기
- `baton/issue.py`: 이슈 형식 검사(`lint`) 및 등록(`create`)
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
bin/baton issue lint <파일>
bin/baton issue create --repo <경로> --file <파일>
bin/baton labels ensure --repo <경로>
bin/baton tick [--dry-run]
bin/baton lead <owner/name>#<번호>
bin/baton status
bin/baton models [--repo <경로>]
```

## `baton.toml` 설정

대상 저장소 루트에 `baton.toml`을 두면 검증, GitHub 필수 검사, worktree, 모델 설정을 지정할 수 있습니다.

```toml
# 항상 실행할 로컬 검증 명령 (기존 방식)
[verify]
local = ["python3 -m unittest"]

# 변경 파일 glob(when)에 따라 선택 실행할 검증 단계 (when 생략 시 항상 실행)
[[verify.step]]
run = "pytest backend/tests"
when = ["backend/**/*.py", "pyproject.toml"]

[[verify.step]]
run = "npm test"
when = ["frontend/**"]

# PR에서 기다릴 GitHub Actions 필수 검사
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

---
name: setup-baton
description: baton 리드 세션의 기본 에이전트(claude, agy)와 에이전트별 모델을 확인하고 바꾼다. "baton 모델 바꿔", "리드를 agy로", "neon으로 돌려", "baton 리드 설정 보여줘", /setup-baton에 쓴다.
---

# setup-baton

baton CLI는 `/home/dev/code/baton/bin/baton`에 있다. 아래 `baton`은 이 경로를 뜻한다.

baton 리드(poteto·matt·plain 세션)의 에이전트와 모델은 사용자 설정 파일 `~/.config/baton/lead.toml`이 정한다. 우선순위는 이슈 라벨(`lead:claude`, `lead:agy`), 이 파일, 저장소 `baton.toml`의 `[lead]` 순이다. 저장소를 고치거나 PR을 올리지 않고 다음 tick부터 바로 적용된다. 흐름(`[lead] mode`)은 저장소 `baton.toml`에 둔다.

## 순서

1. `baton setup show`로 지금 값과 등록 저장소별 실제 리드를 본다.
2. 사용자가 에이전트와 모델을 정하지 않았으면 묻는다. 자주 쓰는 값은 아래와 같다.

   | 에이전트 | 모델 |
   |---|---|
   | claude | claude-opus-5-5, claude-sonnet-5-5, claude-fable-5-2 |
   | agy | gemini-4-neon-high, gemini-4-hydrogen-high |

3. 바꾼다.
   - 기본 에이전트와 그 모델: `baton setup lead --agent <claude|agy> --model <모델>`
   - 기본 에이전트는 두고 한 에이전트의 모델만: `baton setup model --agent <claude|agy> --model <모델>`. 그 에이전트 라벨이 붙은 이슈에 쓰인다.
   - 저장소 값으로 되돌리기: `baton setup reset`
4. 명령 출력의 저장소별 줄(`흐름 · 에이전트 / 모델`)을 보고한다.

## 알릴 것

- 이미 돌고 있는 리드 세션은 바뀌지 않는다. 다음에 뜨는 리드부터 적용된다.
- 모델 이름은 검사하지 않는다. 처음 쓰는 이름이면 다음 리드가 뜬 뒤 `baton status`로 세션이 살아 있는지 확인한다.

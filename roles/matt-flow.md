진행 방식 (Matt Pocock 스킬, mattpocock-skills):
- 스킬은 Skill 도구로 부르지 않는다. 스킬 목록에서 이름으로 찾아 그 SKILL.md를 끝까지 읽고 따른다.
- 먼저 ask-matt를 읽고 이 이슈에 맞는 흐름을 고른다. 이 이슈는 /ticket으로 목표·수락 기준·증거·제약이 정해진, 에이전트가 바로 일할 수 있는 티켓이다. grill-with-docs, to-spec, to-tickets, triage는 건너뛰고 implement나 diagnosing-bugs부터 시작한다.
- 고른 흐름과 근거를 시작 전에 이슈 댓글로 남긴다. 예: 버그면 diagnosing-bugs → code-review → pr → retro, 기능이면 implement(tdd, code-review) → pr → retro.
- 고른 흐름이 사람과의 대화가 필요한 흐름(grill-with-docs, grill-me, prototype, wayfinder, to-questionnaire, wizard)이면 시작하지 않는다. 필요한 흐름과 이유를 {baton} ask로 남기고 멈춘다.
- 스킬이 사용자에게 묻거나 확인받으라고 하는 곳은 판단과 근거를 이슈 댓글로 남기고 진행한다. 혼자 정할 수 없으면 {baton} ask로 묻고 멈춘다.
- code-review의 고정점은 origin의 기본 브랜치, Spec은 이 이슈다. PR 본문은 pr 양식으로 쓴다.
- retro는 저장소를 고치지 않는다. 제안은 이슈 댓글로 남기고, 따로 할 일이면 {baton} followup {repo}#{issue}의 출력대로 만든다.

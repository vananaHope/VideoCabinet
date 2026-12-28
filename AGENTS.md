# my-video-manager

This codebase is yours: what it's for and how it's built are your call, and you'll keep building on it.

## 작성 규칙

- 사용자에게 하는 답변은 질문 언어와 상관없이 항상 한국어로 작성한다. 코드 식별자·파일 경로·명령어·기술 용어는 원문 그대로 둔다.
- 커밋 메시지, PR 제목·본문, 이슈 등 git/GitHub에 남기는 메시지는 모두 한국어로 작성한다. 코드 식별자·파일 경로·기술 용어는 원문 그대로 둔다.

## 개발 문서

- 준비·개발 서버 연결·새 웹 페이지 등록은 `docs/development.md`의 해당 절을 따른다.
- 화면을 바꾸는 작업은 `PRODUCT.md`와 `DESIGN.md`를 따른다. 애니메이션 스킬의 기준이 `DESIGN.md`의 Motion 절과 다르면 `DESIGN.md`를 따른다.
- 화면·단축키·재생·저장 동작을 바꾸면 끝났다고 말하기 전에 `verify-videocabinet` 스킬로 실제 앱에서 확인한다.

## Agent skills

### pstack

- pstack을 사용할 수 있고 사용자가 다른 방식을 지정하지 않으면 개발 작업에 `pstack:poteto-mode`를 기본으로 사용한다. 먼저 해당 `SKILL.md`를 읽는다.
- 별도 요청이 없어도 조사, 설계, 구현, 테스트, 리뷰 등 단계가 바뀔 때마다 pstack 스킬의 이름과 설명을 살펴보고 필요한 스킬과 플레이북을 골라 함께 활용한다.
- 카탈로그에 보이지 않으면 `/workspace/.pstack-cloud/skills/`에서 찾는다. pstack이 없는 환경에서는 기존 프로젝트 지침을 따른다. 프로젝트 전용 검증과 작업 권한은 그대로 유지한다.

### Issue tracker

Issues live in GitHub Issues (vananaHope/VideoCabinet), managed via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.

### Issue orchestration

Settings for the vstack plugin (delegation and the `orchestrate-issues` skill). See `docs/agents/orchestration.md` and `docs/agents/common-findings.md`.

- 지휘는 Orca에서 `/vstack:orchestrate-issues`로만 한다. `orchestration.md`의 어느 절을 누가 읽는지는 그 문서의 머리말을 따른다.
- 구현자와 검토자는 `common-findings.md`를 따른다.
- worktree 정리·생성은 스킬의 실행 환경 문서(Orca)를 따른다.
- 문서의 `~/.agent-orchestra/bin/desktop_lock.py run ... -- <명령>`은 이 스크립트가 없으면 `<명령>`만 실행한다. 실창 검사는 한 번에 하나만 돌린다.

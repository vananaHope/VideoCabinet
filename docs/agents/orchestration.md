# 프로젝트 설정

vstack 플러그인의 관리자와 맡기기(`v-mode`), 지휘(`orchestrate-issues`)가 읽는 이 프로젝트의 설정이다. 이슈 저장소, 병합, UI 작업, 간단한 구현에서 뺄 영역, 등급별 배치, Codex fast, 명세 점검은 지휘만 읽는다.

## 이슈 저장소

- 종류: GitHub 이슈(vananaHope/VideoCabinet)
- 맡길 이슈: 라벨 `ready-for-agent`
- 선행 관계: GitHub 이슈 의존 관계를 먼저 보고, 없으면 본문의 `## Blocked by` 절
- 완료 기준: 본문의 "Acceptance criteria" 절

## 병합

- 기본 브랜치: main
- 병합 방식: 자동
- 병합 방법: squash
- 병합 위치: 원격
- 기본은 자동 병합이다. 상위 지시서에서 `QA, PR 담당` 봇에게 인계하라고 명시한 경우에만 관리자는 로컬 커밋과 교차 검토까지 마치고, push·PR 생성·저장소 확인·실창 확인·CI 확인·squash 병합을 봇에게 넘긴다.
- 메인 폴더의 main에 바로 커밋하지 않는다. 브랜치에서 PR을 올려 병합한다.

## 작성 규칙

- 메시지 언어: 한국어(명세·커밋·PR·이슈 댓글 모두). 코드 식별자·파일 경로·기술 용어는 원문 그대로
- PR 서명 줄: 뺌

## 스펙과 먼저 읽을 문서

- 맡은 이슈 본문과, 거기 적힌 상위 스펙 이슈(Parent). #1은 2026-10-14에 닫힌 첫 버전 스펙이라 지금 기준으로 쓰지 않는다.
- 늘 읽음: `AGENTS.md`, `GLOSSARY.md`(용어집)
- 해당할 때만: `docs/adr/`(건드리는 영역의 결정), `docs/development.md`(환경 준비·테스트·CI 상세), `docs/release.md`(빌드·Release), `docs/verification.md`(화면 검사), `docs/internals/`(건드리는 영역의 구조·내부 API), `PRODUCT.md`·`DESIGN.md`(화면을 바꾸는 작업)
- 건드리는 영역의 ADR에 "경계"가 있으면 관리자가 그 내용을 구현 명세의 "범위 밖"과 검토 명세에 옮긴다.

## 구현 제약

- 기술 스택은 ADR-0001 그대로(Python + PySide6 + mpv). 화면은 ADR-0004의 단일 웹 셸이다.
- 도메인 규칙은 앱 코어에, 외부 세계(미디어 정보, 받아쓰기, 번역, 시계)는 주입 가능한 어댑터로 둔다.
- 코드의 도메인 이름은 `GLOSSARY.md` 용어의 영어 표기를 쓴다. 용어집에 없는 도메인 개념을 새로 만들어야 하면 완료 보고에 적는다.
- 테스트는 앱 코어의 공개 동작(또는 떼어낸 순수 함수)만 검증한다. 내부 테이블이나 private 함수에 묶지 않는다.

## 환경 준비

`scripts/setup.ps1 -Worktree`(빠른 모드)

## 테스트

- 관련 테스트만 `pytest -n auto`로 돌린다. 예: `pytest -n auto tests/test_<영역>*.py -q`
- 전체 테스트(관리자가 Release 직전 `main`에서 한 번): `pytest -n auto`
- 모든 PR에서 **Windows tests**(`.github/workflows/windows-tests.yml`)가 돌아 집계 체크 `PR checks`(`ci-gate`, GitHub Ruleset `30279501` 필수 체크 등록 대상 — 실제 Ruleset 적용은 병합 후 진행)를 항상 완료한다. 문서만 바뀐 PR은 `changes` 작업이 무거운 검사(`web`, `pytest`, `frontend`)를 건너뛰고 `PR checks`만 완료한다. 코드 변경 시 `web` 작업이 최소 `ruff` 정적 검사(`ruff check`, `scripts/check_ruff_baseline.py`)와 웹·offscreen 테스트를, `pytest` 작업이 Windows 전체 pytest를 돌리고, 프런트·CI 경로 변경 시 `frontend` 작업이 **Frontend checks**(`.github/workflows/frontend.yml`)를 호출한다. 실창 검사와 CUDA는 PR CI에서 확인하지 않으며, 설치된 앱의 실제 창 조작은 매일과 릴리스 때 도는 **Windows app check**가 확인한다.

## UI 작업

화면 배치, `frontend/` 변경, 대화상자, 알림·안내 표기처럼 사용자가 보는 화면을 바꾸는 이슈.

## 간단한 구현에서 뺄 영역

브리지 계약, DB 버전, 재생/Qt 코드.

## 등급별 배치

| 등급 | 구현 목록(앞부터) | 검토 목록(앞부터) |
| --- | --- | --- |
| `light` | codex:gpt-6.3-astra@medium → antigravity:gemini-4-neon-high → claude:opus@medium | claude:opus@medium → antigravity:gemini-4-neon-high → codex:gpt-6.3-astra@medium |
| `standard` | codex:gpt-6.3-astra@high → antigravity:gemini-4-neon-high → claude:opus@high | claude:opus@high → antigravity:gemini-4-neon-high → codex:gpt-6.3-astra@high |
| `hard` | codex:gpt-6.3-astra@high → antigravity:gemini-4-neon-high → claude:opus@high | claude:opus@high → antigravity:gemini-4-neon-high → codex:gpt-6.3-astra@high |
| `UI` | claude:opus@high | codex:gpt-6.3-astra@high → antigravity:gemini-4-neon-high → claude:opus@high |

- 2차 의견: 같은 계열 검토일 때만
- 배치 방식: 여유 균형
- UI 작업은 등급과 상관없이 `UI` 줄을 따른다.
- 동시성·잠금·프로세스 수명을 다루는 일은 작아 보여도 `standard` 이상으로 정한다(#183에서 `light`로 맡긴 잠금 수정이 새 결함 3개를 만듦).

## 작업자 실패 알림

- Codex 로그인 오류로 한도가 `unknown`이면 플러그인 `limits.md`를 따른다.
- 그 밖의 이유로 작업자가 실패해 다음 작업자로 넘겼으면 이슈 결과 보고에 한 줄로 적는다. 예: "Codex 실패(테스트 시간 초과) → Claude".

## Codex fast (선택)

관리자가 Codex 작업자를 띄울 때마다 정한다(플러그인 `codex-fast.md`). 이 계정의 Codex 한도는 주간 창 하나뿐이다. 이 프로젝트의 기준:

- 끔(먼저 봄)
  - 주간 사용률 75% 이상
  - 주간 사용률이 40% 이상이면서 창이 지난 비율(`elapsed_percent`)보다 15%p 넘게 높음. 초기화까지 24시간이 안 남았으면 이 조건은 보지 않는다(남은 양은 초기화 때 사라짐).
  - fast로 떠 있는 Codex 작업자가 이미 3명
- 켬(끔에 안 들 때 하나라도)
  - 검토: 주 검토, 2차 의견, 지적 수정 뒤 재검토
  - 병합 직전: 지적 수정, rebase·충돌 해결
  - 임계 경로: 열린 이슈가 이 이슈를 선행으로 기다리고, 지금 진행하거나 시작할 다른 일이 없음
  - 묶음의 마지막 남은 일
  - 사용자가 기다리거나 급하다고 함. 앱을 못 쓰게 만드는 결함(실행 실패, 재생 불가, 라이브러리 데이터 손실) 수정도 여기에 든다.
- 그 밖(다른 이슈와 나란히 도는 구현 등)은 끔.

## 명세 점검 (선택)

- 점검자(앞부터): claude:opus

## 추가 완료 조건

웹 UI 이슈(ADR-0004):
- 기본 창 1100×720의 웹 화면 스크린샷을 남긴다(`scripts/check_web_*.py --offscreen`).
- 데이터 개수별(0·적음·최대·긴 텍스트) 배치를 확인한다. lint는 배치와 정보 밀도를 막지 못한다(#43에서 확인).

## 실창 검사 (선택)

동시 작업자가 실창을 띄우면 서로 가려 캡처와 포커스 검사가 깨진다(#54·#58에서 확인).
- 스크린샷: 웹 화면은 offscreen에서 위젯 자체를 이미지로 뽑는다(`grab()`).
- 실창이 꼭 필요한 검사: 창 활성화, 실제 키보드 포커스, mpv 재생 왕복, 탭·단축키·대화상자·트레이.

## 맡기기 배치 (선택)

- 구현자: antigravity:gemini-4-neon-high → claude:opus@high → codex:gpt-6.3-astra@high
- 검토자: claude:opus@high → codex:gpt-6.3-astra@high → antigravity:gemini-4-neon-high
- 배치 방식: 여유 균형

## 관리자 (선택)

- 관리자 도구: claude, antigravity
- 관리자 배치: 여유 균형

## 확인 자료 (선택)

메인 저장소의 `.local/테스트 라이브러리/`가 있으면 쓴다(HEVC+AC3, H.264+DTS, VP9+Opus, 복사본, jpg/srt/txt). Git에서 제외된 폴더라 없을 수 있다. 없으면 검사 스크립트가 만드는 합성 영상을 쓰고, 실제 코덱은 확인하지 못했다고 보고에 적는다.

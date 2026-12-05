# 번역은 API 키가 아니라 구독 CLI(codex/claude/antigravity)로 처리한다

번역 자막은 외부 LLM API로 만드는 것이 일반적이지만, 사용자는 이미 ChatGPT·Claude·Google Antigravity 구독을 쓰고 있어 별도 API 비용을 내고 싶어 하지 않는다. 그래서 번역은 `codex exec`, `claude -p`, `agy --input-format stream-json --output-format stream-json`을 백그라운드에서 호출해 처리하고, 기본값은 Codex, 설정에서 Claude 또는 Antigravity로 바꿀 수 있게 한다.

## Antigravity (`agy` CLI) 보강 (2026-12-04)

- 실행 파일은 `agy`이며 기본 모델은 `gemini-4-neon-high`다.
- `agy -p`는 프롬프트를 명령줄 인자로 요구하므로 Windows 명령줄 길이 제한을 피하기 위해 `--input-format stream-json --output-format stream-json`의 `stdin` NDJSON과 `--json-schema` 파일로 호출한다.
- `agy`의 기본 제공 모델 ID(`gemini-4-neon-high` 등)는 추론 강도 접미사를 포함해 다른 `--effort`와 충돌하므로 강도 접미사가 붙은 모델에서는 `--effort`를 생략하고, `기본(CLI 기본값)` 및 접미사 없는 직접 입력 모델에서만 `--effort`를 허용한다.
- `codex`·`claude`는 기존처럼 `OPENAI_API_KEY`·`ANTHROPIC_API_KEY`만 제거하고, `antigravity`는 이에 더해 `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `AGY_ADC_AUTH`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_QUOTA_PROJECT`, `GOOGLE_GEMINI_BASE_URL`, `CLOUD_CODE_URL`, `JETSKI_SERVICE_ENDPOINT_URL`, `JETSKI_OAUTH_TOKEN`, `AGY_LLM_GATEWAY_*` 환경변수를 제거하며 세션 전용 `--settings`에 `"modelProvider": ""`, `"useG1Credits": false`를 지정해 별도 API·ADC·게이트웨이 및 AI 크레딧 경로를 차단한다. 전역 설정의 `"useG1Credits": true`보다 세션 값이 우선함은 `agy 1.5.24`의 `/config` 유효값으로 확인했다(실제 크레딧 차감은 재지 않음). `agy`에 로그인된 계정의 요금제·과금 방식은 사용자가 확인한다.

## Consequences

- 구독 사용량 한도를 코딩 작업과 나눠 쓴다. 한도에 걸리면 번역 대기열은 멈췄다가 나중에 이어서 처리해야 한다.
- 해당 CLI가 설치·로그인되어 있어야 번역이 동작한다. 받아쓰기(원어 자막)는 CLI와 무관하게 로컬 GPU에서 돈다.

[ADR-0005](0005-opencode-go-subscription-translation.md)가 OpenCode Go API 예외로 이 결정을 보완한다.

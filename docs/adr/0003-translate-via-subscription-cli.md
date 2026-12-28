# 번역은 API 키가 아니라 구독 CLI(codex/claude/antigravity)로 처리한다

번역 자막은 외부 LLM API로 만드는 것이 일반적이지만, 사용자는 이미 ChatGPT·Claude·Google Antigravity 구독을 쓰고 있어 별도 API 비용을 내고 싶어 하지 않는다. 그래서 번역은 `codex exec`, `claude -p`, `agy --input-format stream-json --output-format stream-json`을 백그라운드에서 호출해 처리하고, 기본값은 Codex, 설정에서 Claude 또는 Antigravity로 바꿀 수 있게 한다.

## Antigravity (`agy` CLI) 보강 (2026-12-04)

- `agy -p`는 프롬프트를 명령줄 인자로 요구하므로 Windows 명령줄 길이 제한을 피하기 위해 `stdin` NDJSON(`stream-json`)으로 호출한다.
- 별도 API·ADC·게이트웨이 및 AI 크레딧 경로를 막도록 관련 환경변수를 제거하고 세션 전용 `--settings`로 덮는다(목록과 값은 `translation_cli.py`와 `tests/test_translation_cli.py`가 원본). 전역 설정의 `"useG1Credits": true`보다 세션 값이 우선함은 `agy 1.5.24`의 `/config` 유효값으로 확인했다(실제 크레딧 차감은 재지 않음). `agy`에 로그인된 계정의 요금제·과금 방식은 사용자가 확인한다.

## Consequences

- 구독 사용량 한도를 코딩 작업과 나눠 쓴다. 한도에 걸리면 번역 대기열은 멈췄다가 나중에 이어서 처리해야 한다.
- 해당 CLI가 설치·로그인되어 있어야 번역이 동작한다. 받아쓰기(원어 자막)는 CLI와 무관하게 로컬 GPU에서 돈다.

> [ADR-0005](0005-opencode-go-subscription-translation.md)가 두었던 OpenCode Go API 예외는 2026-12-26에 없앴다. 지금은 사용자가 고르면 ADR-0008의 범용 API와 [ADR-0009](0009-local-gemma-via-managed-llama-server.md)의 Gemma 로컬로도 번역한다.

> [ADR-0008](0008-generic-openai-compatible-api-translation.md)이 이 결정을 넓혔다. 구독 CLI가 기본인 것은 그대로이고, 사용자가 고르면 범용 API(OpenAI 호환, 로컬 서버 포함)로도 번역한다.

> [ADR-0010](0010-managed-subscription-cli-install-login-update.md)이 설치와 로그인을 앱 안으로 옮겼다. 사용자가 CLI를 미리 설치하지 않아도 된다.

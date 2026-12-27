# 자막

## 자막 기능 준비

작업자 스레드에서
`AppCore.prepare_subtitle_support(cancellation=Event(), progress=callback)`을 호출하면
CUDA와 Whisper large-v3-turbo를 같은 흐름에서 준비합니다.
독립 어댑터 `SubtitlePreparation(data_directory, adapter=RuntimeDownloadAdapter(), gpu_available=...)`도
사용할 수 있으며 `prepare()`가 CUDA 디렉터리들과 모델 경로를 반환합니다.
콜백은 `PreparationProgress(phase, asset, completed, total)`을 받습니다.
download/verify/extract는 파일별 바이트, reuse/ready는 완료 개수, probe는 GPU 확인입니다.
추가 필드 `file_index`, `file_count`, `overall_completed`, `overall_total`은 전체 파일 순서와
누적 바이트 진행률입니다. `AppCore.subtitle_support_status()`는 이전 결과와 완료 manifest만 읽습니다.
취소 토큰은 청크마다 검사하며 네트워크 무응답 제한 시간은 10초입니다.
**진행률 콜백은 예외를 던지지 않아야 합니다.** 화면 갱신 실패 등 콜백 내부의 오류는 호출자가 처리합니다.

`PreparationError.kind`는 `gpu_unavailable`, `network`, `hash_mismatch`, `disk_full`,
`cancelled`, `invalid_archive`, `storage`, `preparation_required`를 구별하고 한국어 안내와 별도 `detail`을 제공합니다.
NVIDIA 드라이버는 사용자가 설치해야 합니다.
다운로드·해시 검증·추출과 공간 검사는 어댑터에서 주입할 수 있습니다.
GPU 감지는 최대 15초의 별도 Python 자식(`transcription --probe-cuda`)에서 실행하므로 앱 프로세스에
`ctranslate2`를 올리지 않습니다. 설치판은 같은 실행 파일의 `transcription --probe-cuda`를 사용합니다.
frozen 받아쓰기 자식은 `prepared()`로 완료 결과만 읽고, 없으면 `preparation_required`로 바로 실패합니다.
준비 다운로드는 명시적인 `prepare_subtitle_support()` 흐름에서만 실행합니다.

CUDA 버전은 기존 `cuda` extra와 같고 Windows x64 공식 PyPI 휠 URL·SHA-256은
`runtime_assets.py`에 고정했습니다. Whisper 저장소는
`mobiuslabsgmbh/faster-whisper-large-v3-turbo`, revision은
`0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf`이며 같은 파일의 크기와 SHA-256으로 검증합니다.
`config.json`의 `alignment_heads`를 단어 시각에 사용합니다. 소스 실행도 같은 revision을
`download_model(TRANSCRIPTION_MODEL, cache_dir=..., revision=WHISPER_REVISION)`으로 받습니다.
어댑터가 반환하는 모델 이름은 `large-v3-turbo`입니다. 엔진과 CUDA 버전은 바꾸지 않습니다.
CUDA는 `data_directory/runtime/cuda/<wheel-sha256>/`에 DLL만,
모델은 기존 `data_directory/models/` 아래 `large-v3-turbo/<revision>/`에 둡니다.
소스 실행의 `models/models--mobiuslabsgmbh--faster-whisper-large-v3-turbo/snapshots/<revision>/`가 있으면
고정 파일 전체의 크기와 SHA-256을 한 번 확인해 `ready.json`을 만들고 그 경로를 그대로 재사용합니다.
맞지 않는 HF 캐시는 보존하고 앱 전용 폴더에 다시 받습니다.
모델의 완료 기록을 읽을 때는 고정된 전체 파일명·크기와 디스크의 실제 크기를 대조합니다.
Windows에서 `subtitle-preparation.json` 교체가 접근 거부나 공유·잠금 오류로 막히면 이미 쓴 임시 파일로
30ms 간격으로 최대 5번 더 시도합니다. 임시 파일 생성과 쓰기 오류는 바로 알립니다.
반쯤 받은 `.part`와 추출 중 `.partial` 폴더는 다음 시도에서 지웁니다.
HF 캐시를 재사용할 때도 현재 revision의 앱 전용 `.partial`은 먼저 정리합니다.
자막·장면 모델과 CUDA 파일을 받거나 정리하기 전에 데이터 폴더 아래의 관리 경로가 심볼릭 링크나 Windows 정션인지 확인합니다.
연결된 폴더로 쓰거나 그 안을 정리하지 않습니다. HF 캐시의 완료 기록은 같은 폴더에 새 임시 파일로 쓴 뒤 교체합니다.
CUDA 완료본은 그대로 재사용하므로 기존 설치판은 turbo 모델만 내려받습니다.
turbo 그룹의 검증·게시가 성공한 뒤(검증한 HF 캐시에 `ready.json`을 쓴 경우 포함)에만
`SubtitlePreparation.cleanup_previous_models()`가 `models/large-v3/` 전체와
`models/large-v3*.partial`을 정리합니다. turbo 이름의 폴더·단계 폴더는 제외하며,
`models/` 바로 아래의 실제 디렉터리인지 확인하고 정션·심볼릭 링크를 따라가지 않습니다.
`models/` 폴더 자체가 링크면 자동 정리하지 않고 건너뛴 이유를 로그에 남깁니다.
준비가 실패하거나 취소되면 이전 모델은 남습니다. 삭제 실패는 로그에만 남기고 준비는 성공합니다.
다음 준비에서 다시 정리하고, 설치판 앱 시작 시 이미 준비됐다면 `start_cleanup_if_ready()`가
뒤 작업으로 한 번 재시도합니다. `status()`·`prepared()`와 받아쓰기 자식은 삭제하지 않습니다.
정리 뒤 구버전으로 돌아가면 large-v3를 다시 준비해야 합니다. 기존 자막·모델 기록은 그대로 남습니다.
CUDA 런타임과 `models/models--*` 형태의 Hugging Face 캐시 및 다른 모델은 자동 삭제하지 않습니다.
현재 해시·revision과 다운로드 용량(합계 약 2.9 GB)은 `runtime_assets.py`의 자산 목록이 원본입니다.
완료 표시와 파일 크기가 맞으면 다시 받지 않으며, 같은 데이터 폴더의 준비 작업은 프로세스 사이에서도 직렬화합니다.
소스 받아쓰기는 기존 `.venv` CUDA와 Hugging Face 모델 캐시를 계속 사용합니다.

공식 CUDA 휠 실측(2026-10-15): cuBLAS 567,544,208바이트 / DLL 788,719,104바이트,
cuDNN 684,630,375바이트 / DLL 1,007,375,176바이트입니다.
모델 파일과 다운로드·추출 중 임시 공간은 별도로 필요합니다.

준비 배너의 **파일 n/m · 전체 약 X GB**와 전체 진행률은 `runtime_assets.py`의 고정 크기에서 계산합니다.

## 받아쓰기

Windows Job 객체가 받아쓰기 자식·손자 프로세스를 묶으므로 앱 강제 종료 때도 함께 종료됩니다.

원어를 직접 지정하지 않았고 자막 줄이 없거나 감지 확률이 50% 미만이면 원어를 알 수 없음으로 저장합니다.
이때 코어의 `Transcript.spoken_language`는 `None`이고 `translation_eligible`은 `False`이므로
후속 번역 기능에서도 알 수 없는 원어를 번역 대상으로 취급하지 않습니다.

Windows GPU 검증 조합은 **faster-whisper 1.2.1, CTranslate2 4.8.3,
CUDA 12.8 cuBLAS 12.8.4.1, cuDNN 9.8.0.87**입니다.
`setup.ps1`은 NVIDIA 공식 Windows wheel을 **이 저장소의 `.venv`에만** 설치하며,
시스템 CUDA Toolkit이나 PyTorch 설치는 필요하지 않습니다. 앱이 해당 DLL 경로를 프로세스 안에 등록합니다.
RTX 5070(Blackwell)에서 NVIDIA 드라이버 **610.47**, Python **3.10.6**으로
`large-v3` FP16 실제 음성 받아쓰기를 확인했습니다. 드라이버는 스크립트가 변경하지 않습니다.
Blackwell에는 CUDA 12.8 이상이 필요하므로 오래된 cuBLAS/cuDNN을 섞지 마세요.
근거: [faster-whisper GPU 요구사항](https://github.com/SYSTRAN/faster-whisper#gpu),
[CTranslate2 Windows 빌드](https://github.com/OpenNMT/CTranslate2/blob/v4.8.3/python/tools/prepare_build_environment_windows.sh),
[NVIDIA cuDNN 지원표](https://docs.nvidia.com/deeplearning/cudnn/backend/v9.8.0/reference/support-matrix.html).

## 자막 대기열

받아쓰기 진행률은 하위 프로세스가 임시 진행 파일로 보고하는 처리 오디오 시간 / 영상 길이입니다.
보고는 파일을 원자적으로 교체하며, 보고 파일 쓰기·교체 오류는 받아쓰기 결과에 영향을 주지 않습니다.
시작 시 남아 있던 `transcribing`·`reading`·`translating`은 `queued`로 복구합니다.

## 자막 줄 저장

원어 자막은 DB에 시작·끝 시각과 텍스트, 줄별 UUID로 저장합니다.
줄 ID는 다시 읽기·앱 재시작에도 유지되며, 전체 재생성에서는 새 세대와 새 줄 ID로 교체합니다.
향후 번역·검수는 이 ID를 참조할 수 있습니다. mpv 전달용 `.srt` 캐시는 데이터 폴더의
`playback-subtitles/`에만 만들고 영상 옆에는 쓰지 않습니다. 이 캐시는 삭제해도 다시 만들어집니다.

## 번역

모델과 강도는 `translation.model.<방식>`, `translation.effort.<방식>`에 각각 저장합니다.
번역 묶음 기본값은 `translation_models.py`의 방식별 정책에 있으며, 테스트는 `AppCore(translation_batch_size=...)`로 크기를 지정할 수 있습니다.

`AppCore.request_translation(video_id, line_ids=[...])`로 지정한 원어 줄만 다시 번역할 수도 있습니다.

### 묶음 응답 확인과 부분 복구

번역·다듬기·화면 번역은 `translation.py`의 같은 경로로 묶음 응답을 확인합니다.

- 요청한 ID가 한 번만 나오고 비어 있지 않은 줄만 받습니다. 요청하지 않은 ID는 무시합니다. 다듬기의 빈 줄은 원문으로 채웁니다.
- 받은 줄이 하나라도 있으면 빠지거나 겹치거나 빈 줄만 최대 두 번(`LINE_RECOVERY_LIMIT`) 다시 요청합니다. 음성 자막은 문제 줄 앞 10줄 안의 이미 받은 번역도 문맥으로 보내고, 화면 번역의 문맥은 전과 같이 말소리입니다. 복구한 묶음은 성공으로 세므로 묶음 크기를 줄이지 않습니다.
- 첫 응답에 쓸 수 있는 줄이 없거나, 응답을 읽지 못했거나, 두 번 복구해도 줄이 남으면 `format` 오류로 묶음을 줄여 다시 시도합니다. 이때 앞서 받은 줄은 저장하지 않습니다.
- 복구 요청 전에도 취소, 대기열 제거, 원어 교체를 확인해 더 호출하지 않습니다.

용어집에는 묶음의 원문에 `source`가, 번역문에 `target`이 실제로 나온 새 용어만 등록합니다. 첫 응답과 복구 응답의 제안을 모아 완성된 묶음 전체로 확인합니다.
영문·숫자 용어는 다른 단어의 일부이면 나온 것으로 보지 않지만, `NASA에서`처럼 한글·한자·가나와 맞닿은 자리는 단어 경계로 봅니다. 한 자막 줄 안의 줄바꿈은 공백으로 봅니다. 태국어처럼 띄어 쓰지 않는 다른 문자의 용어는 앞뒤에 글자가 붙으면 등록되지 않습니다. 이미 등록한 용어의 표기는 바꾸지 않습니다.

### 번역 CLI 호출

`codex exec`는 비대화식 읽기 전용 sandbox와 승인 금지로 실행합니다. `--ignore-user-config`로
사용자 `config.toml`, `--ignore-rules`로 사용자·프로젝트 실행 규칙을 제외하고, `--disable hooks`로
사용자·프로젝트 훅을 끕니다. `-c project_doc_max_bytes=0`으로 작업 경로의 프로젝트 AGENTS도 제외합니다.
다만 **전역 `$CODEX_HOME/AGENTS.md` 또는 `AGENTS.override.md`가 있으면 그 지시는 번역 호출에도
적용**됩니다(Codex 0.162.1 기준). `hooks.json`의 사용자 정의 세션·도구 훅은 번역 호출에서 비활성화합니다.
인증은 기존 `CODEX_HOME`을 그대로 사용합니다. 빈 임시 홈은 기존 로그인을 읽지 못하며,
인증 파일 복사는 키링 로그인과 호환되지 않고 토큰 갱신 상태도 갈라지므로 사용하지 않습니다.
전역 지시만 별도로 끄면서 인증 저장소를 유지하는 지원 옵션은 확인하지 못했습니다.
따라서 전역 지시가 번역 결과에 영향을 줄 수 있습니다. 읽기 전용 sandbox는 **모델이 실행하는 명령의
파일 쓰기와 네트워크 접근**을 막지만, 파일 읽기는 허용하며 CLI 자체의 인증·모델 통신과 상태 저장까지
막는 완전한 격리는 아닙니다. 참고: [AGENTS 탐색](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
[훅](https://learn.chatgpt.com/docs/hooks), [인증 저장소 구현](https://github.com/openai/codex/blob/rust-v0.162.1/codex-rs/login/src/auth/storage.rs).

`claude -p`는 safe mode에서 모든 도구를 끕니다. 여러 줄인 번역 지시문은 임시 파일을
`--system-prompt-file`로 전달하므로 Windows `.cmd`·`.bat` 런처에서도 잘리지 않습니다.

`antigravity` 방식은 `PATH`의 `agy` 실행 파일을 호출합니다(`agy 1.5.23` 실측 기준).
`agy -p`는 프롬프트를 플래그 인자로 요구하므로, 대용량 묶음에서 Windows 명령줄 길이 제한을 피하기 위해
`--input-format stream-json --output-format stream-json --json-schema <임시 schema.json>`으로 실행하고
`stdin`에 단일 NDJSON 메시지(`{"event": "user", "message": {"content": ...}}`)를 전달합니다.
도구 실행과 외부 접근을 막기 위해 `--sandbox`, `--disable-slash-commands`와 함께 세션 전용 임시
`--settings <settings.json>`을 전달해 `agentMode=""`, `toolPermission="strict"`,
`allowNonWorkspaceAccess=false`, `enableTerminalSandbox=true`, `disableSlashCommands=true`,
`modelProvider=""`, `useG1Credits=false`, `permissions.allow=[]`, `permissions.ask=[]`,
`permissions.deny=["command(*)", "read_file(*)", "write_file(*)", "read_url(*)",
"execute_url(*)", "mcp(*)"]`을 적용합니다.
하위 프로세스 환경변수에서 `codex`·`claude`는 기존처럼 `OPENAI_API_KEY`와 `ANTHROPIC_API_KEY`만 제거해
Vertex AI 등 Google 관련 환경변수를 그대로 유지하며, `antigravity`는 이에 더해 `GEMINI_API_KEY`,
`GOOGLE_API_KEY`, `AGY_ADC_AUTH`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT`,
`GOOGLE_CLOUD_QUOTA_PROJECT`, `GOOGLE_GEMINI_BASE_URL`, `CLOUD_CODE_URL`, `JETSKI_SERVICE_ENDPOINT_URL`,
`JETSKI_OAUTH_TOKEN` 및 `AGY_LLM_GATEWAY_*` 접두어 변수를 대소문자 무관하게 모두 제거합니다.
이 설정은 API 키·ADC·게이트웨이 환경변수와 AI 크레딧 설정(`useG1Credits: false`)을
차단하며, `agy`에 로그인된 계정의 요금제·과금 방식은 사용자가 확인합니다.
전역 `~/.gemini/antigravity-cli/settings.json`에 `"useG1Credits": true`가 있어도 세션 `--settings`의
`false`가 유효값임을 `agy 1.5.24`의 `/config`로 확인했습니다(세션에 키가 없으면 전역 `true`가 보임).
`/config`가 보여 주는 병합 설정의 확인이며, 실제 크레딧 차감 여부를 잰 것은 아닙니다.
응답은 UTF-8 BOM을 벗긴 뒤 LF(`\n`) 기준으로 줄을 나누어 `event == "result"`인 마지막 객체의
`status`/`error`/`structured_output`만 읽습니다. 비정상 종료 진단은 마지막 `result`부터 거슬러 올라가
`error`나 `SUCCESS`가 아닌 `status`가 있는 첫 `result` 하나를 쓰고, `stderr`가 비어 있지 않으면 항상
그 뒤에 덧붙여 함께 분류합니다. 그래서 `stderr`에 다른 종류의 오류 문구(예: 한도)가 있으면 분류에 반영됩니다.
`step_update`의 `text_delta`나 `event`가 없는 줄, 응답 본문은 오류 판정에서 제외합니다.
`antigravity` 전용 오류 분류(`RESOURCE_EXHAUSTED`·AI 크레딧/한도, 503 일시 장애의 `other`
분류, 모델/강도 충돌)는 `cli == "antigravity"`일 때만 적용해 다른 공급자(`codex`·`claude`)
분류 규칙에 영향을 주지 않습니다.
판정용 사본에서는 앱이 `--model`로 넘긴 모델 문자열과 정확히 같은 토큰만 `<model>`로 가립니다(대소문자 무관,
뒤에 붙은 `.`·`:`·`,` 같은 문장부호는 이름에 넣지 않음).
직접 입력한 모델 이름 속 `invalid`·`code:429` 같은 조각을 진단으로 읽지 않기 위해서이며, 사용자에게 보이는 원문과
상태어(`RESOURCE_EXHAUSTED`, `INVALID_ARGUMENT`, `QUOTA_EXCEEDED` 등)는 그대로 둡니다.
거부어는 낱말일 때만 읽으므로, 앱이 모델을 넘기지 않은 기본(CLI 기본값)에서도 하이픈으로 이어진 이름 속 조각
(`unsupported-preview`, `invalid-model`)은 거부어가 아닙니다.
문구 판정은 사람이 읽는 진단에만 합니다. stderr의 `AGY_ERROR: {...}` 줄은 JSON으로 읽어 메시지만 쓰고,
`retryable` 같은 필드는 일시성 근거로 쓰지 않습니다. `do not retry`·`not retryable` 같은 부정형도 일시성이 아닙니다.
상태는 다음 순서로 하나만 뽑습니다. 문장 중간이나 리소스 경로 속 숫자(`models/custom-code:429`)는 상태가 아닙니다.
1. 구조화 필드 `"code": 503`(JSON·Python 사전 표기)
2. 줄 머리 상태 표기: `UNAVAILABLE (code 503):`, `RESOURCE_EXHAUSTED (429):`, `UNAVAILABLE: … (code 503)`,
   `HTTP 503`, `503 Service Unavailable` (앞의 `error:`는 벗김)
3. 구조화 필드 `"status": "UNAVAILABLE"` 또는 줄 머리의 gRPC 이름(`UNAVAILABLE` 503, `RESOURCE_EXHAUSTED`·`QUOTA_EXCEEDED` 429 등)

위에서부터 처음 맞는 줄의 분류를 씁니다.

| 순서 | 조건 | 분류 | 예 |
|---|---|---|---|
| 1 | 무조건부 모델·강도 거부: `not recognized`, `not supported`·`unsupported`, `conflicts with`, `has no "…" effort`, `invalid model`, `not a valid model`, 모델 `not specified`·`specify a valid model`(실행기의 모델 미지정) | `configuration` (상태가 있어도) | `failed to construct executor: plan model not specified; you must specify a valid model` |
| 1 | 모델·강도에 대한 계정·요금제·프로젝트 거부(`model … not available for your account`). 단 일시성(`temporarily`, `try again`, `later`, `retry`)이나 할당량 초기화(`reset`, `quota`, `credits`)가 함께 있으면 적용하지 않음 | `configuration` | `UNAVAILABLE (code 503): model … is not available for your account` |
| 2 | AI 크레딧 잔액 부족(`AI credits balance is too low`, `out of AI credits`) | `usage_limit` (503·403 등 상태가 있어도) | `UNAVAILABLE (code 503): Your AI credits balance is too low to continue.` |
| 3 | 상태 429 | `usage_limit` | `RESOURCE_EXHAUSTED (code 429): AI credits are not available for your account until the quota resets.` |
| 4 | 상태 503 | `other` | `UNAVAILABLE (code 503): The model is temporarily not available for your account. Please try again later.` |
| 5 | 상태가 없을 때 한도 문구: `RESOURCE_EXHAUSTED`, AI 크레딧 잔액 부족, 할당량 소진·도달 | `usage_limit` | `Model: RESOURCE_EXHAUSTED` |
| 6 | 상태가 없을 때 `No capacity available` | `other` | |
| 7 | 그 밖(상태 400·401 등 포함): 공용 규칙(모델 `not available`·`invalid`·`unavailable model` → `configuration`, 인증 등) | 공용 규칙 | `unavailable model code:503` → `configuration` |

크레딧 잔액 부족 밖의 문구보다는 상태가 먼저이므로 `UNAVAILABLE (code 503): quota exceeded, please try again later`는
`other`(CLI 대기 시각 없음)입니다. 입력과 기대 분류는 `tests/antigravity_failure_cases.py`에 모아 둡니다.
`agy`의 대표 모델(`gemini-4-neon-high` 등)은 모델 ID 자체에 강도 접미사가 포함되어 다른 `--effort`와
충돌하므로 강도 접미사가 붙은 모델(대소문자 무관)은 `--effort`를 생략하고, `기본(CLI 기본값)` 또는
접미사 없는 직접 입력 모델에서만 `--effort`를 전달합니다.
다만 `agy 1.5.23`에는 전역 규칙·스킬·플러그인·훅·MCP를 끄거나 대화 저장을 생략하는 전용 플래그
(`--ignore-user-config`, `--no-session-persistence` 등)가 없어 다음 한계가 남습니다:
- 전역 규칙(`~/.gemini/AGENTS.md`, `GEMINI.md`, `~/.gemini/config/`), 전역 스킬(`~/.agents/skills`,
  `~/.gemini/config/skills/`, `~/.gemini/skills/`, `~/.gemini/antigravity-cli/skills/`),
  전역 플러그인(`~/.gemini/config/plugins/`), 전역 MCP 서버 구성이 로드될 수 있습니다.
- 전역 훅(`hooks.json`)이 등록돼 있으면 번역 호출 중에도 훅 명령을 실행할 수 있습니다.
- 작업 폴더는 데이터 폴더 아래 빈 임시 폴더(`translation-temp/antigravity-<uuid>/`)입니다.
  git 저장소 밖이면 작업 폴더만 보지만, 상위 경로가 git 저장소 안이면 저장소 루트까지 거슬러 올라가며
  탐색해 `AGENTS.md`·`GEMINI.md`와 상위 `.agents/`의 규칙·훅·MCP·스킬·플러그인을 함께 읽을 수 있습니다.
- 번역 요청과 자막 원문이 포함된 세션 대화 기록(`conversation_id`)이 사용자 PC의 로컬 대화 저장소
  (`agy conversations list`)에 남을 수 있습니다.
- 인증은 Codex와 마찬가지로 기존 사용자 프로필과 OS 키링을 그대로 사용합니다.

자막 안의 지시 문구는 데이터로 번역합니다. 작업 폴더는 데이터 폴더 아래 `translation-temp/`의
임시 폴더이며 실행 후 정리합니다(강제 종료 때 남은 임시 폴더는 삭제해도 됩니다).
입출력 스레드가 프롬프트 전체를 한 번 전달하고 번역 작업자는 응답을 기다리는 동안 취소와 시간 제한을 확인합니다.
입력이 밀린 중에도 중지할 수 있도록 Windows에서는 Job으로, POSIX에서는 새 프로세스 그룹으로 CLI와 자식 프로세스를 묶습니다.
취소와 시간 초과 시 파이프를 물려받은 프로세스까지 종료한 뒤 남은 출력을 회수합니다.

### 범용 API 번역

`openai_compatible` 방식은 구독 CLI와 같은 대기열·묶음 복구·줄별 방식 기록을 씁니다. `api_translation.py`가 설정·키·어댑터를
묶고, `openai_compatible.py`가 HTTP를, `api_key_store.py`가 키 파일을, `web_dialogs_api.py`가 번역 대화상자의 입력과 연결 확인을
맡습니다. 결정의 근거는 [ADR-0008](../adr/0008-generic-openai-compatible-api-translation.md)에 있습니다.

- 프리셋, Base URL, 모델, 요청 간격, 묶음 크기는 `translation.api` 설정 하나에 JSON으로 저장합니다. 읽을 수 없는 값이면
  설정이 없는 것으로 보고 다른 서버로 대신하지 않습니다.
- API 키는 `<data_dir>/secrets/api-key.dpapi`에 저장한 서버(scheme·host·port)와 함께 암호화합니다. 주소를 다른 서버로
  바꾸면 키가 없는 것으로 읽으므로 이전 키가 새 서버로 가지 않습니다. 원격 주소는 그 서버의 키가 있어야 저장됩니다.
- 구독 CLI는 작업을 시작할 때의 모델을 끝까지 쓰지만, 범용 API는 묶음마다 지금 설정을 읽습니다. 옛 모델 이름이 새 서버에
  없을 수 있기 때문입니다. 요청하거나 재시도를 기다리는 동안 설정이 바뀌면 옛 서버의 실패는 버리고 새 설정으로 다시 합니다.
- 요청 최소 간격은 요청을 시작한 때부터 잽니다. 재시도와 `response_format` 폴백도 요청으로 셉니다. 연결 확인에는 적용하지 않습니다.
- `format` 오류와 함께 `response_timeout`도 묶음을 줄여 다시 시도합니다. 재시도 뒤에도 남은 429는 CLI 한도처럼 보류하고,
  설정을 저장하면 보류 시각과 횟수를 지웁니다.
- 번역 대화상자는 `save_translation_settings(provider, selections, api)`로 방식과 범용 API 설정을 함께 저장합니다. 둘 다 검사한
  뒤에 저장하므로 한쪽 입력이 잘못되면 아무것도 바뀌지 않습니다. 범용 API를 고르지 않고 확인하면 입력하던 API 설정은 버립니다.
- 저장한 키는 가린 값과 서버만 화면으로 갑니다. 새로 입력한 키는 대화상자 모델에 남기지 않고 코어에 바로 넘깁니다.
- 연결 확인은 `check_translation_api`가 모델 목록으로 합니다. 화면은 `TranslationControls.check_api`로 뒤에서 부릅니다. 확인마다
  작업자가 따로 있어, 새로 확인하거나 창을 닫으면 앞의 확인을 취소하고 늦게 온 결과를 버립니다. 화면은 확인한 주소·키와 지금
  입력이 같을 때만 결과를 보입니다.

### Gemma 로컬 번역

앱이 모델과 `llama-server`(llama.cpp)를 데이터 폴더에 받아 이 PC에서 돌립니다. 설치 파일에는 넣지 않으므로 번들 크기와
`runtime-fingerprint.json`은 그대로입니다. 결정과 이유는 [ADR-0009](../adr/0009-local-gemma-via-managed-llama-server.md)에 있습니다.

| 파일 | 맡는 일 |
|---|---|
| `runtime_assets.py` | 런타임 `LLAMA_RUNTIMES`(CUDA·Vulkan·CPU)와 모델 `GEMMA_PRESETS`의 고정 URL·SHA-256·크기 |
| `gemma_assets.py` | `<data_dir>/runtime/llama/<backend>-<sha256>/`, `<data_dir>/models/gemma/<preset>-<revision>/`의 받기·찾기·지우기, 로컬 `.gguf` 확인 |
| `llama_server.py` | 장치 고르기와 `llama-server` 프로세스의 수명 |
| `vulkan_probe.py` | 자식 프로세스에서 Vulkan 1.2 이상 GPU가 있는지 확인(`--probe-vulkan`) |
| `gemma_translation.py` | 코어의 `gemma`. 설정·받은 파일·서버를 묶고 대기열의 묶음을 범용 API 번역기로 서버에 보냄 |
| `gemma_controls.py` | 받기·지우기·장치 확인을 데몬 스레드에서 한 번에 하나씩 돌리고 진행률(0.1초 간격)과 결과를 화면에 알림 |
| `web_translation_gemma.py`, `GemmaTranslationForm.tsx` | 번역 대화상자의 Gemma 로컬과 설정 카드의 요약. 문구는 Python이 정함 |
| `translation_options.py`의 `GemmaSettings` | 저장 값 `translation.gemma`의 검사와 읽기. 읽을 수 없으면 기본값 |

| 받는 파일 | 크기 | 라이선스 |
|---|---|---|
| `llama-server` CUDA 12.4 (CUDA 라이브러리 포함) | 784 MB | MIT, NVIDIA CUDA EULA |
| `llama-server` Vulkan / CPU | 31 MB / 28 MB | MIT |
| 경량 Gemma 4 E4B QAT Q4_0 | 5.2 GB | Apache-2.0 |
| 균형 Gemma 4 12B QAT Q4_0 | 7.0 GB | Apache-2.0 |
| 고품질 Gemma 4 26B A4B QAT Q4_0 | 14.4 GB | Apache-2.0 |

고정값은 2026-12-26에 llama.cpp의 GitHub 릴리스 `b13718`과 Hugging Face `google/` 저장소의 파일 정보에서 옮겼습니다. 실제
`llama-server`와 모델은 아직 돌려 보지 않았습니다. 권장 메모리(`vram_gb`·`ram_gb`)는 파일 크기에서 어림한 값입니다. 고정값을 올릴 때는
`server_command`의 옵션이 그 빌드에도 있는지 확인합니다.

**받기** 자막 기능 준비와 같은 `cuda_runtime.prepare_group`을 씁니다. `.partial` 폴더에 받아 SHA-256을 확인한 뒤 `ready.json`과
함께 폴더째 바꿉니다. 실패하거나 취소하면 `.partial`을 지우고, 이어받지 않고 처음부터 다시 받습니다. 고정값을 바꾼 앱은 새 폴더에
받은 뒤에 옛 폴더를 지웁니다. 실행 파일 묶음은 `llama-server.exe`가 들어 있는지 확인한 다음에만 게시합니다.
모델이나 실행 파일을 설치·삭제할 때 데이터 폴더 아래 관리 경로가 정션이나 심볼릭 링크면 작업을 중단합니다.
지울 때는 `ready.json`부터 지워, 쓰는 중인 파일 때문에 다 지우지 못해도 준비된 것으로 읽지 않습니다.
Windows에서 설치 상태를 읽는 도중 삭제가 막히면 같은 폴더 잠금 안에서 30ms 간격으로 최대 5회 더 시도합니다.
계속 잠긴 경우 저장소 오류를 알립니다.

**서버** `LlamaServer.using(설정, 취소)` 블록 안에서만 씁니다. 설정(실행 파일·모델·장치·문맥 크기)이 같으면 켜 둔 서버를 다시
쓰고, 다르면 끄고 새로 켭니다. 블록을 나간 뒤 3분 동안 다시 쓰지 않으면 끕니다. `stop()`은 어느 스레드에서 불러도 쓰던 요청까지
끊고 프로세스가 끝난 뒤 돌아옵니다. 앱을 끝낼 때는 취소 이벤트를 먼저 켜고 `stop()`을 부릅니다. 순서를 바꾸면 번역 스레드가
그사이 서버를 다시 켤 수 있습니다. 실행 파일이나 모델을 지울 때는 `closed()` 안에서 지워, 지우는 동안 서버가 켜지지 않게 합니다. Windows에서는 `WindowsJob`에 묶어 앱이 강제 종료돼도 서버가 남지 않습니다.

**장치** `auto`는 CUDA, Vulkan, CPU 순서로 쓸 수 있는 첫 장치를 고르고, 그 장치의 실행 파일을 받지 않았으면 받아 둔 다음 장치를
씁니다. 직접 고른 장치는 바꾸지 않습니다. 탐지는 드라이버 오류가 앱을 끝내지 않도록 자식 프로세스에서 하고, 앱을 켠 동안 한 번만
합니다.

**받아쓰기와 GPU 나눠 쓰기** 받아쓰기는 모델을 돌리는 동안만 `gpu_reserved()`를 잡습니다. 이때 CUDA·Vulkan 서버는 요청 중이어도
끄고, 새로 켜는 것은 받아쓰기가 끝날 때까지 기다립니다. 받아쓰기가 이어질 때 서버를 껐다 켜기를 되풀이하지 않도록 끝난 뒤 2초를
더 기다립니다. CPU 서버는 끄지도 기다리지도 않습니다. 이렇게 끊긴 묶음은 실패가 아니라 `TranslationCancelled`로 대기열에 돌아가
저절로 다시 합니다. 모델·장치·문맥 크기를 바꿔 저장해도 같습니다. 묶음 크기와 Temperature만 바꾸면 서버를 그대로 씁니다.

**오류** 모델이나 실행 파일이 없으면 `gemma_model_missing`·`gemma_runtime_missing`, 서버가 켜지지 않거나 도중에 꺼지면 마지막
출력과 함께 `gemma_server`, 답이 30분 안에 오지 않으면 `gemma_timeout`으로 실패합니다. 문맥 크기를 넘은 묶음은 형식 오류처럼 줄여서 다시 하고, 최소 묶음도 넘으면
`gemma_context`로 실패합니다.

### CLI 찾기와 관리형 설치

저장한 출처가 없으면 `auto`라 `PATH`의 CLI를 먼저 씁니다. 결정은 [ADR-0010](../adr/0010-managed-subscription-cli-install-login-update.md)에 있습니다.
코어의 `subscription_clis`(`cli_manager.py`)가 아래 모듈을 묶고, 창의 `clis`(`cli_controls.py`)가 뒤에서 돌립니다.

| 모듈 | 맡는 것 |
|---|---|
| `subscription_cli.py` | CLI별 고정 정보, 찾기, 버전·로그인 상태 조회 |
| `cli_releases.py` | 공식 채널의 형식 |
| `cli_install.py` | `<data_dir>/runtime/cli/` |
| `cli_update_check.py` | 최신 버전 기록 `translation.cli_update.<id>` |
| `cli_login.py` | 브라우저 로그인 실행 |
| `cli_manager.py` | 출처 모드 `translation.cli_source.<id>`, 자동 업데이트 `translation.cli_auto_update.<id>`(기본 꺼짐), 교체 시점 |

번역기는 묶음마다 `resolve`로 실행 파일을 정합니다.

| 모드 | 찾는 순서 |
|---|---|
| `auto` | 시스템 `PATH` → 앱 관리형 |
| `managed` | 앱 관리형 → 시스템 `PATH` |
| `system` | 시스템 `PATH`만 |

최소 버전은 번역기가 넘기는 플래그를 모두 받는 첫 버전입니다. `codex` 0.129.0(0.128.0은 `--disable hooks`에
`Unknown feature flag: hooks`), `claude` 2.1.259(2.1.258은 `unknown option '--permission-prompts'`),
`agy` 1.5.23(실측한 가장 이른 버전, 1.2.1에는 `--settings`가 없음). 로그인은 `codex login status`,
`claude auth status`(JSON `loggedIn`), `agy login --status`로 읽고, `agy` 1.5.28 미만처럼 하위 명령이 없으면 알 수 없음입니다.

| CLI | 채널 | 공개 해시 |
|---|---|---|
| `codex` | GitHub `openai/codex` 최신 릴리스의 `codex-x86_64-pc-windows-msvc.exe` 자산 | 자산 `digest`의 SHA-256 |
| `claude` | `downloads.claude.ai/claude-code-releases/latest` → `<version>/manifest.json`의 `win32-x64` | SHA-256 |
| `agy` | 자동 갱신기 매니페스트 `manifests/windows_amd64.json` (크기는 HEAD의 Content-Length) | SHA-512 |

`antigravity.google/api/releases.json`은 실제 배포보다 늦어(그 파일의 최신은 1.5.30, 배포 채널은 1.6.4) 쓰지 않습니다.
버전 확인과 설치가 같은 매니페스트를 읽습니다. 공개 해시로 무결성을 확인하고, 폴더 이름과 기록에 쓰는
SHA-256은 받으면서 함께 계산합니다.

폴더는 `<cli>/<version>-<sha256[:12]>/{<실행 파일>.exe, ready.json}`이고 `<cli>/active.json`이
`active`와 `previous` 폴더를 가리킵니다. 받는 중인 파일은 `<version>.partial/`에 두고, 해시가 맞을 때만
이름을 바꾼 뒤 `active.json`을 임시 파일·fsync·교체로 바꿉니다. 실패·취소하면 `.partial`만 지웁니다.
업데이트하면 직전 버전 하나를 `previous`로 남기고 더 오래된 폴더를 지웁니다(지우지 못해도 다음 설치에서 다시 지움).
되돌리기는 네트워크 없이 두 포인터를 맞바꿉니다. 관리형 사본은 `DISABLE_AUTOUPDATER=1`,
`AGY_CLI_DISABLE_AUTO_UPDATE=true`로 스스로 갱신하지 않게 실행합니다. 시스템 설치본은 바꾸지 않고
`codex update` 같은 직접 업데이트 명령과 설치 안내만 돌려줍니다.
최신 버전 확인은 정상·영구 실패 24시간, 일시 실패(network·timeout·5xx) 3시간 동안 다시 하지 않습니다.
실제 채널과 로그인 시작·취소는 Windows에서 `scripts/check_cli_channels.py`로 확인합니다(약 1.1 GB를 임시 폴더에 받음).

**화면** 번역 대화상자와 설정의 번역 카드는 `web_translation_cli.py`의 `cli_data` 하나를 씁니다. 문구와 누를 수 있는 단추(`actions`)는
Python이 `CliStatus`·`CliTask`·`CliOutcome`에서 정하고 웹은 그대로 그립니다. 출처 모드는 따로 보내지 않고 전환 단추로 드러납니다.
`setup`은 설치가 끝나면 이어서 `login`을 시작합니다. `managed`는 사본이 없으면 먼저 받고, 성공해야 출처를 바꿉니다. `system`은 `auto`로 되돌립니다.
대화상자를 열면 세 CLI의 상태를, 설정을 열면 고른 CLI의 상태를 다시 조회합니다. 작업은 창이 닫혀도 이어지고, 닫힌 뒤 나온 결과는 다음에 열 때 보입니다.

**번역 중 교체** 업데이트·되돌리기·제거는 쓰던 사본을 바꾸는 순간에만 `Translations.idle`을 거칩니다. 처리 중이거나 지금
처리할 작업이 남아 있으면 기다리고, 바꾸는 동안에는 새 묶음을 시작하지 않습니다. 다운로드는 번역과 함께 진행되고, 바꿀 사본이
없는 첫 설치는 기다리지 않습니다. 기다리다 취소하면 받은 파일은 다음 설치에서 다시 씁니다.

**자동 업데이트** 창은 시작 5초 뒤부터 1분마다 할 일을 살핍니다. 설정의 새 버전 자동 확인이 켜져 있으면 설치된 CLI의 최신 버전을
확인하고, 꺼져 있으면 자동 업데이트를 켠 관리형 사본만 확인합니다. 지금 쓰는 출처가 관리형이고 대기열이 쉬고 있을 때만 받습니다.
활성과 직전 버전보다 모두 새로운 버전만 받으므로, 되돌린 버전은 다시 깔지 않고 그다음 버전부터 받습니다.
실패하면 3시간 동안 자동으로 다시 받지 않습니다.

**로그인** 세 CLI 모두 창 없이 파이프로 실행해도 스스로 기본 브라우저를 엽니다(2026-12-26 Windows Server 러너에서
`codex` 0.180.0, `claude` 2.1.358, `agy` 1.6.4로 확인). 그래서 앱은 브라우저를 따로 열지 않고, CLI가 출력한 주소만 화면에 쓸
수 있게 넘깁니다. 실측한 동작 때문에 지키는 것:

- `codex`는 브라우저를 자식 프로세스로 띄웁니다. `WindowsJob`에 넣으면 로그인을 끝낼 때 사용자의 브라우저도 닫히므로 넣지 않습니다.
- npm으로 설치한 CLI는 `cmd.exe` → `node.exe` → `codex.exe`로 돕니다. 첫 프로세스만 끝내면 로그인 서버(1455 포트)가 남습니다.
  취소할 때는 자손 가운데 이름을 아는 런처와 CLI만 끝냅니다(`windows_process_tree.py`).
- 브라우저가 출력 파이프를 물려받아 CLI가 끝나도 EOF가 오지 않습니다. 끝난 것은 프로세스로 판단합니다.
- `codex login`은 시작하자마자 저장된 로그인을 지웁니다. 그래서 로그아웃 상태가 확인될 때만 로그인을 시작합니다. 상태 조회가
  두 번 모두 실패하면 시작하지 않고 `unverified`를 돌려줍니다.
- `claude`가 출력하는 주소는 브라우저가 연 주소와 달리 코드를 붙여 넣는 방식입니다. 코드 입력은 지원하지 않습니다.

로그인은 10분이 지나면 끝내고, 어떻게 끝나든 상태를 다시 조회합니다. 앱이 강제 종료되면 로그인 CLI는 스스로 끝날 때까지 남습니다.
`agy`는 로그인이 없으면 번역 호출이 오류 없이 기다리므로, 첫 호출과 실패한 다음 호출 전에 로그인 상태를 먼저 확인합니다.

### 구독 CLI 실패 표본 수집

1. PowerShell에서 실패 시각(분 단위)과 공급자를 지정해 마지막 표본 하나를 읽습니다. `--data-dir`을 바꿨다면 그 폴더의 `logs/app.log`를 사용합니다. 로그가 교체됐으면 `app.log.1`, `app.log.2`도 확인합니다.

   ```powershell
   $minute = '2026-12-09 15:04'
   $cli = 'antigravity'
   $marker = 'subscription_cli_failure '
   $provider = 'subscription_cli_failure \{\s*"cli"\s*:\s*"' + [regex]::Escape($cli) + '"'
   $sample = Select-String -LiteralPath "$HOME/.my-video-manager/logs/app.log" -Encoding UTF8 -SimpleMatch $marker |
       Where-Object { $_.Line.StartsWith($minute) -and $_.Line -match $provider } |
       ForEach-Object { try { ($_.Line -split $marker, 2)[1] | ConvertFrom-Json -ErrorAction Stop } catch {} } |
       Select-Object -Last 1
   $sample | ConvertTo-Json -Depth 3
   ```

2. 모델·오류·stderr 전체·분류 입력을 읽고 자막·프롬프트·번역문, 환경 값, 인증 정보, 개인 경로를 확인합니다. `($sample | ConvertTo-Json -Depth 3) -split '\n' | Select-String 'key|token|authorization|password|cookie|secret|sk-|/(?:home|Users)/|\\\\Users\\\\|\\\\\\\\'`로 의심 줄을 찾습니다. 남은 비밀은 펼친 필드에서 가립니다(예: `$sample.stderr[4] = '[가림]'`). 같은 값이 있는 다른 필드도 고친 뒤, 기본 인코딩이 cp949인 파이프에서도 읽을 수 있도록 아래 한 줄만 보관합니다.

   ```powershell
   $json = $sample | ConvertTo-Json -Compress -Depth 3
   $marker + [regex]::Replace($json, '[^\u0000-\u007F]', { param($m) '\u{0:x4}' -f [int][char]$m.Value })
   ```
3. [VideoCabinet 이슈](https://github.com/vananaHope/VideoCabinet/issues)에 확인한 한 줄을 코드 블록으로 붙이고 작업 결과를 적습니다. 저장소 루트에서 `.venv/Scripts/python tests/antigravity_failure_cases.py`에 그 줄을 입력하고 출력된 튜플을 [분류 입력표](../../tests/antigravity_failure_cases.py)의 `CASES`에 추가합니다. 도우미는 두 열을 가림 전의 `input_classifications`와 대조합니다. 이 필드가 없는 이전 기록, 판정이 달라진 기록, 분류 입력이 빈 기록은 행으로 옮길 수 없습니다. 시간 초과는 종료 코드·실패 종류와 남은 stderr로 대기열에서 재생합니다.

## 한국어 다듬기

DB v4의 기존 번역 자막 자리에 `ko` 영상에서는 **다듬은 자막**을 저장합니다.
원어 줄 ID와 시각을 유지하고 원어는 덮어쓰지 않습니다. 작업 종류는 원어 세대의 언어로
결정하며, 방식·모델·추론 강도·맥락·용어집·묶음·보류·진행 저장을 번역과 공유합니다.
원어 언어 변경·전체 재생성은 이전 결과와 검수를 함께 교체하고, 구간 재생성은 교체한 줄만 처리합니다.

## 자막 검수와 구간 다시 생성

검수 로직은 `review.py`, 웹 화면은 `frontend/src/dialogs/DialogsLayer.tsx`에 있습니다. 화면은 웹 브리지를 통해 `AppCore` 공개 메서드를
호출합니다. 검색 색인은 이 기능이 별도로 갱신하지 않으며, 검색 모듈의 DB 트리거를 따릅니다.
`tests/test_review.py`는 줄 ID 유지·선택 재번역·검수 보호·동시 응답·구간 경계와 줄 수 변화·
실패와 취소·전체 교체·부분 SRT와 명시적 저장을 공개 코어 API로 검증합니다.

구간 다시 생성은 받아쓰기 어댑터에 `start`와 `duration`을 넘기며 FFmpeg가 해당 구간만 디코드합니다.
반환 시각은 구간 상대값이고 확장 범위로 자른 뒤 저장 때 시작 시각을 더합니다. 새 줄은 새 UUID를 받고
이전 줄의 번역·검수 기록은 CASCADE로 지웁니다. 새 줄만 추가 번역 대상으로 넣습니다.

`UNIQUE(transcript_id, ordinal)`을 유지하기 위해 기존 ordinal을 먼저 임시 음수로 옮긴 뒤
최종 순서로 돌립니다. 삭제·삽입·순서 변경·번역 요청은 한 트랜잭션입니다.

SRT는 기존 `transcript_srt`로 1부터 연속 번호와 `HH:MM:SS,mmm` 시각을 생성합니다.

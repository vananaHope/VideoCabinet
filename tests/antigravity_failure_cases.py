"""antigravity 실패 분류 입력표. 위원회 council.md M-1·3.7과 교차 검토 두 회(ffccc75, ce35766)의 입력을 모은다.

각 행: (진단 원문, 앱이 넘긴 모델 문자열, antigravity 기대 분류, 공용 규칙(base `72b3b2b`) 분류)
공용 열은 codex·claude·opencode_go가 같은 입력을 base와 똑같이 분류하는지 확인한다.
"""

# agy 1.5.24 실측(모델 없이 실행기를 만들 때).
EXECUTOR_MODEL_ERROR = "failed to construct executor: plan model not specified; you must specify a valid model"
CREDITS_EXHAUSTED = "RESOURCE_EXHAUSTED (code 429): Model is not available because your AI credits balance is too low"
ACCOUNT_TEMPORARY = ("UNAVAILABLE (code 503): The model is temporarily not available for your account. "
                     "Please try again later.")
ACCOUNT_CREDITS = "RESOURCE_EXHAUSTED (code 429): AI credits are not available for your account until the quota resets."
MODEL_UNSUPPORTED = "Model unsupported: select a different model."
MODEL_RESOURCE_EXHAUSTED = "Model: RESOURCE_EXHAUSTED"
CAPACITY_503 = "UNAVAILABLE (code 503): No capacity available for model gemini-4-neon-high"

ACCOUNT_REJECTION = "UNAVAILABLE (code 503): model gemini-4-neon-high is not available for your account"
# agy 1.5.24 실측 stderr 형태(error: 줄과 AGY_ERROR JSON 줄)에 계정 거부를 넣은 것.
ACCOUNT_REJECTION_STDERR = (f"error: {ACCOUNT_REJECTION}\nAGY_ERROR: {{\"short_error\":\"{ACCOUNT_REJECTION}\","
                            '"status":"UNAVAILABLE","error_code":14,"code_kind":"grpc","retryable":false}')
CREDITS_503 = "UNAVAILABLE (code 503): Your AI credits balance is too low to continue."
CREDITS_403 = "PERMISSION_DENIED: Your AI credits balance is too low to continue. (code 403)"
INVALID_MODEL_PERIOD = "UNAVAILABLE (code 503): No capacity available for model invalid-model. Please try again later."
INVALID_MODEL_COLON = "UNAVAILABLE (code 503): model invalid-model: temporarily overloaded."
UNSUPPORTED_PREVIEW_DEFAULT = "UNAVAILABLE: No capacity available for model unsupported-preview (code 503)"

NEON = "gemini-4-neon-high"

CASES = (
    # 기존 antigravity 한도·인증·구성
    ("RESOURCE_EXHAUSTED: Quota exceeded for quota metric", NEON, "usage_limit", "usage_limit"),
    ("Your AI credits balance is too low to continue.", NEON, "usage_limit", "other"),
    ("You have exhausted your quota on this model.", NEON, "usage_limit", "other"),
    ("Individual quota reached", NEON, "usage_limit", "other"),
    ("You are out of AI credits", NEON, "usage_limit", "other"),
    ("Model quota exhausted for gemini-4-neon-high", NEON, "usage_limit", "usage_limit"),
    ("authentication required", NEON, "authentication", "authentication"),
    ("UNAUTHENTICATED: please sign in", NEON, "authentication", "other"),
    ('invalid model selection (--model "gemini-4-neon-high" --effort "low"): --model gemini-4-neon-high conflicts with --effort=low', NEON, "configuration", "configuration"),
    ("--model gemini-4-neon-high conflicts with --effort=max", NEON, "configuration", "other"),
    ("model nonexistent-model-xyz is not recognized as a known model or custom model in settings", "nonexistent-model-xyz", "configuration", "other"),
    ("model unavailable-503 is not recognized as a known model or custom model in settings", "unavailable-503", "configuration", "configuration"),
    ("UNAVAILABLE: model foo-503 is not supported", "foo-503", "configuration", "configuration"),
    ("unavailable model unavailable-503", "unavailable-503", "configuration", "configuration"),
    ('Gemini 4 Neon has no "max" effort (available: low, medium, high, xhigh)', NEON, "configuration", "other"),
    ('--effort is not supported for model "gemini-pro-orchestrator-neon"', "gemini-pro-orchestrator-neon", "configuration", "configuration"),
    ("Executable agy.exe not found", NEON, "other", "other"),
    # 위원회 M-1 표와 3.7, JSON 키 순서
    (CAPACITY_503, NEON, "other", "configuration"),
    ("HTTP 503 Service Unavailable: model gemini-4-neon-high overloaded", NEON, "other", "configuration"),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is temporarily not available", NEON, "other", "configuration"),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is not available right now, try again", NEON, "other", "configuration"),
    ('{"error": {"code": 503, "status": "UNAVAILABLE", "message": "The model is overloaded."}}', NEON, "other", "configuration"),
    ('{"error": {"status": "UNAVAILABLE", "message": "The model is overloaded.", "code": 503}}', NEON, "other", "configuration"),
    ('{"error": {"message": "The model is overloaded.", "code": 503, "status": "UNAVAILABLE"}}', NEON, "other", "other"),
    ("{'code': 503, 'status': 'UNAVAILABLE', 'message': 'The model is overloaded.'}", NEON, "other", "configuration"),
    ("UNAVAILABLE (503): model gemini-4-neon-high overloaded", NEON, "other", "configuration"),
    ("503 Service Unavailable: model overloaded", NEON, "other", "configuration"),
    ("HTTP 503 Service Unavailable: no capacity available for model unknown-model", "unknown-model", "other", "configuration"),
    ("UNAVAILABLE: The model is overloaded. Please try again later. (code 503)", NEON, "other", "configuration"),
    # 503과 명시적 거부가 겹치면 거부. 숫자 앞 구분자가 없는 이름은 상태가 아니다.
    ("UNAVAILABLE (code 503): model foo is not supported", "foo", "configuration", "configuration"),
    ("UNAVAILABLE (code 503): invalid model selection: model foo is not recognized as a known model", "foo", "configuration", "configuration"),
    ("unavailable model http503", "http503", "configuration", "configuration"),
    ("unavailable model status503", "status503", "configuration", "configuration"),
    ("model http503 is not available", "http503", "configuration", "configuration"),
    # 교차 검토 ffccc75
    (EXECUTOR_MODEL_ERROR, "", "configuration", "other"),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is not available for your account", NEON, "configuration", "configuration"),
    ("UNAVAILABLE (code 503): gemini-4-neon-high is not a valid model", NEON, "configuration", "other"),
    (CREDITS_EXHAUSTED, NEON, "usage_limit", "configuration"),
    ("Model is not available because your AI credits balance is too low (code 429)", NEON, "usage_limit", "configuration"),
    ("HTTP 429: model gemini-4-neon-high is not available right now", NEON, "usage_limit", "configuration"),
    ("unavailable model code:503", "code:503", "configuration", "configuration"),
    ("unavailable model gemini-status:503", "gemini-status:503", "configuration", "configuration"),
    ("UNAVAILABLE (code 503): No capacity available for model invalid-model", "invalid-model", "other", "configuration"),
    ("HTTP 429: model gemini-4-neon-high is not available for your account", NEON, "configuration", "configuration"),
    # 교차 검토 ce35766
    (ACCOUNT_TEMPORARY, NEON, "other", "configuration"),
    ("UNAVAILABLE (code 503): Service is temporarily not available in this project. Please try again later.", NEON, "other", "other"),
    (ACCOUNT_CREDITS, NEON, "usage_limit", "other"),
    (MODEL_UNSUPPORTED, NEON, "configuration", "configuration"),
    (MODEL_RESOURCE_EXHAUSTED, NEON, "usage_limit", "other"),
    ("Model: INVALID_ARGUMENT", NEON, "configuration", "configuration"),
    ("Model: QUOTA_EXCEEDED", NEON, "usage_limit", "usage_limit"),
    # 가리지 않아도(다른 모델 설정) 경로 속 숫자보다 줄 머리 상태가 먼저다.
    ("UNAVAILABLE (code 503): No capacity available for models/custom-code:429", NEON, "other", "configuration"),
    ("UNAVAILABLE (code 503): No capacity available for models/custom-code:429", "custom-code:429", "other","configuration"),
    # 기존 한계로 남겨 둔 두 경우: 영문 단어 모델 이름과, 503 상태가 이기는 할당량 문구
    ("UNAVAILABLE (code 503): No capacity available for model invalid", "invalid", "other", "configuration"),
    ("UNAVAILABLE (code 503): quota exceeded, please try again later", NEON, "other", "usage_limit"),
    # 이전에 상태 우선으로 other였으나, 크레딧 잔액 부족은 상태보다 먼저 한도다(교차 검토 3b36b5a Major 2).
    ("UNAVAILABLE (code 503): your AI credits balance is too low, try again later", NEON, "usage_limit", "other"),
    # 교차 검토 3b36b5a
    # Major 1: 계정 거부에 붙은 구조화 stderr의 retryable:false나 'Do not retry.'는 일시성이 아니다.
    (ACCOUNT_REJECTION, NEON, "configuration", "configuration"),
    (ACCOUNT_REJECTION + "\n" + ACCOUNT_REJECTION_STDERR, NEON, "configuration", "configuration"),
    (ACCOUNT_REJECTION + " Do not retry.", NEON, "configuration", "configuration"),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is not available for your account. Not retryable.", NEON, "configuration", "configuration"),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is not available for your account (retryable=false)", NEON, "configuration", "configuration"),
    # Major 2: 크레딧 잔액 부족은 503·403 상태보다 먼저 한도다. 용량 부족·과부하 503은 그대로 other.
    # 모델·강도 거부가 함께 있으면 거부가 먼저다.
    ("UNAVAILABLE (code 503): model foo is not supported. Your AI credits balance is too low.", "foo", "configuration", "configuration"),
    (CREDITS_503, NEON, "usage_limit", "other"),
    (CREDITS_403, NEON, "usage_limit", "other"),
    # Major 3: 이름 뒤 문장부호와 기본(CLI 기본값) 모델의 이름 속 조각. 같은 이름의 명시적 거부와 짝짓는다.
    (INVALID_MODEL_PERIOD, "invalid-model", "other", "configuration"),
    (INVALID_MODEL_COLON, "invalid-model", "other", "configuration"),
    (UNSUPPORTED_PREVIEW_DEFAULT, "", "other", "configuration"),
    ("model invalid-model is not supported.", "invalid-model", "configuration", "configuration"),
    ("UNAVAILABLE (code 503): model invalid-model: not recognized as a known model.", "invalid-model", "configuration", "configuration"),
    ("model unsupported-preview is not recognized as a known model or custom model in settings", "", "configuration", "configuration"),
    ("UNAVAILABLE: unsupported model unsupported-preview (code 503)", "", "configuration", "configuration"),
)

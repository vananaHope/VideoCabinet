"""antigravity 실패 분류 입력표. 위원회 council.md M-1·3.7과 교차 검토 두 회(ffccc75, ce35766)의 입력을 모은다.

각 행: (진단 원문, 앱이 넘긴 모델 문자열, antigravity 기대 분류, 공용 규칙(base `72b3b2b`) 분류, 표본 출처)
공용 열은 codex·claude·opencode_go가 같은 입력을 base와 똑같이 분류하는지 확인한다.
표본 출처는 OBSERVED("observed", 실측) 또는 SYNTHETIC("synthetic", 합성)만 허용한다.
"""

import json
import re

from my_video_manager.translation_cli import classify_cli_failure


OBSERVED = "observed"
SYNTHETIC = "synthetic"
SAMPLE_ORIGINS = frozenset({OBSERVED, SYNTHETIC})


def parse_failure_log(line: str) -> dict:
    """앱 파일 로그 또는 머리말부터 복사한 실패 한 줄을 읽는다."""
    line = line.lstrip(" \t\ufeff").removesuffix("\n").removesuffix("\r")
    match = re.fullmatch(
        r"(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:[,.]\d+)? (?:(?!subscription_cli_failure )[\w.-]+ )?INFO (?:(?!subscription_cli_failure )[\w.-]+ )?)?"
        r"subscription_cli_failure ([^\r\n]+)", line)
    if not match:
        raise ValueError("subscription_cli_failure 머리말이 있는 앱 로그 한 줄이 필요합니다.")
    record = json.loads(match[1])
    if not isinstance(record, dict):
        raise ValueError("실패 기록 본문은 JSON 객체여야 합니다.")
    field_types = dict(cli=str, model=str, status=str, error=str, stderr=list, classification_input=str,
                       classification=str, fallback=bool, exit_code=(int, type(None)))
    for field, types in field_types.items():
        if field not in record:
            raise ValueError(f"실패 기록에 {field} 필드가 없습니다.")
        if not isinstance(record[field], types) or (field == "exit_code" and isinstance(record[field], bool)):
            raise ValueError(f"실패 기록의 {field} 값 형식이 올바르지 않습니다.")
    if not all(isinstance(item, str) for item in record["stderr"]):
        raise ValueError("stderr에는 문자열만 담을 수 있습니다.")
    if record["cli"] not in ("antigravity", "codex", "claude"):
        raise ValueError("cli는 구독 CLI 공급자여야 합니다.")
    if record["classification"] not in {
        "configuration", "usage_limit", "authentication", "other", "format", "missing_cli", "timeout",
    }:
        raise ValueError("classification에 알 수 없는 CLI 실패 분류가 있습니다.")
    return record


def observed_case_from_log(line: str) -> tuple[str, str, str, str, str]:
    """기록한 공급자의 판정은 관측값, 나머지 열은 같은 입력에 해당 규칙을 적용한 값이다."""
    record = parse_failure_log(line)
    detail = record["classification_input"]
    model = "" if record["model"] == "[가림]" else record["model"]
    if not detail.strip():
        raise ValueError("classification_input이 비어 있어 문구 분류 행을 만들 수 없습니다.")
    antigravity = classify_cli_failure(detail, cli="antigravity", model=model)
    shared = classify_cli_failure(detail)
    replay = antigravity if record["cli"] == "antigravity" else shared
    if replay != record["classification"]:
        raise ValueError(f"가림·절단 후 재생 분류({replay})와 로그의 관측 분류({record['classification']})가 다릅니다.")
    if record.get("input_classifications") != {"antigravity": antigravity, "shared": shared}:
        raise ValueError("input_classifications의 원문 판정과 재생한 두 공급자 열이 일치해야 합니다.")
    return detail, model, antigravity, shared, OBSERVED


def validate_case_origins(cases):
    """입력표의 모든 행이 5열이며 표본 출처가 observed/synthetic인지 검사한다."""
    if not cases:
        raise ValueError("입력표가 비어 있습니다.")
    errors = []
    for index, row in enumerate(cases):
        if not isinstance(row, tuple) or len(row) != 5:
            detail = f"길이 {len(row)}" if isinstance(row, tuple) else type(row).__name__
            errors.append(f"행 {index:02d}: 5열 튜플이 아님({detail})")
            continue
        origin = row[4]
        if not isinstance(origin, str) or origin not in SAMPLE_ORIGINS:
            errors.append(f"행 {index:02d}: 표본 출처 누락 또는 허용되지 않은 값({origin!r})")
    if errors:
        raise ValueError("; ".join(errors))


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
    ("RESOURCE_EXHAUSTED: Quota exceeded for quota metric", NEON, "usage_limit", "usage_limit", SYNTHETIC),
    ("Your AI credits balance is too low to continue.", NEON, "usage_limit", "other", SYNTHETIC),
    ("You have exhausted your quota on this model.", NEON, "usage_limit", "other", SYNTHETIC),
    ("Individual quota reached", NEON, "usage_limit", "other", SYNTHETIC),
    ("You are out of AI credits", NEON, "usage_limit", "other", SYNTHETIC),
    ("Model quota exhausted for gemini-4-neon-high", NEON, "usage_limit", "usage_limit", SYNTHETIC),
    ("authentication required", NEON, "authentication", "authentication", SYNTHETIC),
    ("UNAUTHENTICATED: please sign in", NEON, "authentication", "other", SYNTHETIC),
    ('invalid model selection (--model "gemini-4-neon-high" --effort "low"): --model gemini-4-neon-high conflicts with --effort=low', NEON, "configuration", "configuration", SYNTHETIC),
    ("--model gemini-4-neon-high conflicts with --effort=max", NEON, "configuration", "other", SYNTHETIC),
    ("model nonexistent-model-xyz is not recognized as a known model or custom model in settings", "nonexistent-model-xyz", "configuration", "other", SYNTHETIC),
    ("model unavailable-503 is not recognized as a known model or custom model in settings", "unavailable-503", "configuration", "configuration", SYNTHETIC),
    ("UNAVAILABLE: model foo-503 is not supported", "foo-503", "configuration", "configuration", SYNTHETIC),
    ("unavailable model unavailable-503", "unavailable-503", "configuration", "configuration", SYNTHETIC),
    ('Gemini 4 Neon has no "max" effort (available: low, medium, high, xhigh)', NEON, "configuration", "other", SYNTHETIC),
    ('--effort is not supported for model "gemini-pro-orchestrator-neon"', "gemini-pro-orchestrator-neon", "configuration", "configuration", SYNTHETIC),
    ("Executable agy.exe not found", NEON, "other", "other", SYNTHETIC),
    # 위원회 M-1 표와 3.7, JSON 키 순서
    (CAPACITY_503, NEON, "other", "configuration", SYNTHETIC),
    ("HTTP 503 Service Unavailable: model gemini-4-neon-high overloaded", NEON, "other", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is temporarily not available", NEON, "other", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is not available right now, try again", NEON, "other", "configuration", SYNTHETIC),
    ('{"error": {"code": 503, "status": "UNAVAILABLE", "message": "The model is overloaded."}}', NEON, "other", "configuration", SYNTHETIC),
    ('{"error": {"status": "UNAVAILABLE", "message": "The model is overloaded.", "code": 503}}', NEON, "other", "configuration", SYNTHETIC),
    ('{"error": {"message": "The model is overloaded.", "code": 503, "status": "UNAVAILABLE"}}', NEON, "other", "other", SYNTHETIC),
    ("{'code': 503, 'status': 'UNAVAILABLE', 'message': 'The model is overloaded.'}", NEON, "other", "configuration", SYNTHETIC),
    ("UNAVAILABLE (503): model gemini-4-neon-high overloaded", NEON, "other", "configuration", SYNTHETIC),
    ("503 Service Unavailable: model overloaded", NEON, "other", "configuration", SYNTHETIC),
    ("HTTP 503 Service Unavailable: no capacity available for model unknown-model", "unknown-model", "other", "configuration", SYNTHETIC),
    ("UNAVAILABLE: The model is overloaded. Please try again later. (code 503)", NEON, "other", "configuration", SYNTHETIC),
    # 503과 명시적 거부가 겹치면 거부. 숫자 앞 구분자가 없는 이름은 상태가 아니다.
    ("UNAVAILABLE (code 503): model foo is not supported", "foo", "configuration", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): invalid model selection: model foo is not recognized as a known model", "foo", "configuration", "configuration", SYNTHETIC),
    ("unavailable model http503", "http503", "configuration", "configuration", SYNTHETIC),
    ("unavailable model status503", "status503", "configuration", "configuration", SYNTHETIC),
    ("model http503 is not available", "http503", "configuration", "configuration", SYNTHETIC),
    # 교차 검토 ffccc75
    (EXECUTOR_MODEL_ERROR, "", "configuration", "other", OBSERVED),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is not available for your account", NEON, "configuration", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): gemini-4-neon-high is not a valid model", NEON, "configuration", "other", SYNTHETIC),
    (CREDITS_EXHAUSTED, NEON, "usage_limit", "configuration", SYNTHETIC),
    ("Model is not available because your AI credits balance is too low (code 429)", NEON, "usage_limit", "configuration", SYNTHETIC),
    ("HTTP 429: model gemini-4-neon-high is not available right now", NEON, "usage_limit", "configuration", SYNTHETIC),
    ("unavailable model code:503", "code:503", "configuration", "configuration", SYNTHETIC),
    ("unavailable model gemini-status:503", "gemini-status:503", "configuration", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): No capacity available for model invalid-model", "invalid-model", "other", "configuration", SYNTHETIC),
    ("HTTP 429: model gemini-4-neon-high is not available for your account", NEON, "configuration", "configuration", SYNTHETIC),
    # 교차 검토 ce35766
    (ACCOUNT_TEMPORARY, NEON, "other", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): Service is temporarily not available in this project. Please try again later.", NEON, "other", "other", SYNTHETIC),
    (ACCOUNT_CREDITS, NEON, "usage_limit", "other", SYNTHETIC),
    (MODEL_UNSUPPORTED, NEON, "configuration", "configuration", SYNTHETIC),
    (MODEL_RESOURCE_EXHAUSTED, NEON, "usage_limit", "other", SYNTHETIC),
    ("Model: INVALID_ARGUMENT", NEON, "configuration", "configuration", SYNTHETIC),
    ("Model: QUOTA_EXCEEDED", NEON, "usage_limit", "usage_limit", SYNTHETIC),
    # 가리지 않아도(다른 모델 설정) 경로 속 숫자보다 줄 머리 상태가 먼저다.
    ("UNAVAILABLE (code 503): No capacity available for models/custom-code:429", NEON, "other", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): No capacity available for models/custom-code:429", "custom-code:429", "other","configuration", SYNTHETIC),
    # 기존 한계로 남겨 둔 두 경우: 영문 단어 모델 이름과, 503 상태가 이기는 할당량 문구
    ("UNAVAILABLE (code 503): No capacity available for model invalid", "invalid", "other", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): quota exceeded, please try again later", NEON, "other", "usage_limit", SYNTHETIC),
    # 이전에 상태 우선으로 other였으나, 크레딧 잔액 부족은 상태보다 먼저 한도다(교차 검토 3b36b5a Major 2).
    ("UNAVAILABLE (code 503): your AI credits balance is too low, try again later", NEON, "usage_limit", "other", SYNTHETIC),
    # 교차 검토 3b36b5a
    # Major 1: 계정 거부에 붙은 구조화 stderr의 retryable:false나 'Do not retry.'는 일시성이 아니다.
    (ACCOUNT_REJECTION, NEON, "configuration", "configuration", SYNTHETIC),
    (ACCOUNT_REJECTION + "\n" + ACCOUNT_REJECTION_STDERR, NEON, "configuration", "configuration", SYNTHETIC),
    (ACCOUNT_REJECTION + " Do not retry.", NEON, "configuration", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is not available for your account. Not retryable.", NEON, "configuration", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): model gemini-4-neon-high is not available for your account (retryable=false)", NEON, "configuration", "configuration", SYNTHETIC),
    # Major 2: 크레딧 잔액 부족은 503·403 상태보다 먼저 한도다. 용량 부족·과부하 503은 그대로 other.
    # 모델·강도 거부가 함께 있으면 거부가 먼저다.
    ("UNAVAILABLE (code 503): model foo is not supported. Your AI credits balance is too low.", "foo", "configuration", "configuration", SYNTHETIC),
    (CREDITS_503, NEON, "usage_limit", "other", SYNTHETIC),
    (CREDITS_403, NEON, "usage_limit", "other", SYNTHETIC),
    # Major 3: 이름 뒤 문장부호와 기본(CLI 기본값) 모델의 이름 속 조각. 같은 이름의 명시적 거부와 짝짓는다.
    (INVALID_MODEL_PERIOD, "invalid-model", "other", "configuration", SYNTHETIC),
    (INVALID_MODEL_COLON, "invalid-model", "other", "configuration", SYNTHETIC),
    (UNSUPPORTED_PREVIEW_DEFAULT, "", "other", "configuration", SYNTHETIC),
    ("model invalid-model is not supported.", "invalid-model", "configuration", "configuration", SYNTHETIC),
    ("UNAVAILABLE (code 503): model invalid-model: not recognized as a known model.", "invalid-model", "configuration", "configuration", SYNTHETIC),
    ("model unsupported-preview is not recognized as a known model or custom model in settings", "", "configuration", "configuration", SYNTHETIC),
    ("UNAVAILABLE: unsupported model unsupported-preview (code 503)", "", "configuration", "configuration", SYNTHETIC),
)


if __name__ == "__main__":
    print(ascii(observed_case_from_log(input())) + ",")

"""구독 CLI 실패 문구의 공급자별 판정."""
import json
import re


SUBSCRIPTION_LIMIT = r"(?:usage|session|weekly|daily|monthly(?: spend)?|\d+[ -]hour|opus|sonnet|workspace credit)"
# 판정 규칙과 공유 로그가 함께 읽는 고정 어휘. 임의 본문을 잡는 와일드카드는 판정 쪽에만 둔다.
MODEL_REJECTIONS = (r"not found|not supported|unsupported|invalid|does not exist|not have access|not recognized|"
                    r"conflicts? with|not specified")
ACCOUNT_AVAILABILITY = r"not available (?:for|to|on|in) (?:your|this) (?:account|plan|tier|subscription|project|organization)"
LIMIT_NAMES = r"usage[_ -]limit|rate[_ -]limit|quota[_ -](?:exceeded|exhausted)"
LIMIT_MESSAGES = (rf"(?:hit|reached|exceeded) (?:your |the )?{SUBSCRIPTION_LIMIT} limit\b|"
                  rf"\b{SUBSCRIPTION_LIMIT} limit (?:reached|exceeded)\b")
SIGNED_OUT = r"not (?:logged|signed) in"


# agy 진단의 gRPC 상태 이름. 대문자 그대로일 때만 상태로 읽는다.
_ANTIGRAVITY_STATUS_NAMES = {
    "UNAVAILABLE": 503, "RESOURCE_EXHAUSTED": 429, "QUOTA_EXCEEDED": 429, "INVALID_ARGUMENT": 400,
    "NOT_FOUND": 404, "PERMISSION_DENIED": 403, "UNAUTHENTICATED": 401,
}
_ANTIGRAVITY_STATUS_LINE = (
    # UNAVAILABLE (code 503): … / RESOURCE_EXHAUSTED (429): …
    re.compile(r"[A-Z][A-Z_]{2,}\s*\(\s*(?:code\s*)?(\d{3})\s*\)"),
    # UNAVAILABLE: … (code 503) — agy의 둘째 오류 형식
    re.compile(r"[A-Z][A-Z_]{2,}:.*\(\s*code\s*(\d{3})\s*\)\W*$"),
    # HTTP 503 … / HTTP/1.1 429: …
    re.compile(r"(?i:http)(?:/\d(?:\.\d)?)?[\s:=]+(\d{3})\b"),
    # 503 Service Unavailable …
    re.compile(r"(\d{3}) [A-Z][a-z]"),
)
# 거부어는 낱말일 때만 읽는다. 하이픈으로 이어진 모델 이름 속 조각(invalid-model, unsupported-preview)은 거부어가 아니다.
_ANTIGRAVITY_REJECTION = re.compile(
    r"(?:model|reasoning.effort|effort).{0,100}(?<![\w-])(?:" + MODEL_REJECTIONS + r")(?![\w-])|"
    r"(?<![\w-])(?:unknown|invalid|unsupported)[ _](?:model|effort)\b|\bnot a valid model\b|\bspecify a valid model\b|"
    r"has no [\"']?[a-z0-9_-]+[\"']? effort|model_not_found")
_ANTIGRAVITY_ACCOUNT_REJECTION = re.compile(
    r"(?:model|effort).{0,100}\b" + ACCOUNT_AVAILABILITY + r"\b")
_ANTIGRAVITY_NOT_TEMPORARY = re.compile(r"\b(?:do not|don't|never) retry\b|\bnot retryable\b|\bno retry\b")
_ANTIGRAVITY_TEMPORARY = re.compile(r"temporar|try again|\blater\b|\bretry\b|\breset|\bquota|\bcredits?\b")
# 계정의 AI 크레딧 잔액 부족을 명시하는 문구는 상태 코드(503·403 등)보다 먼저 한도다.
_ANTIGRAVITY_CREDITS = re.compile(r"\bai credits? balance is too low\b|\bout of ai credits\b")
_ANTIGRAVITY_USAGE = re.compile(
    r"resource[_ -]exhausted|your ai credits balance is too low|"
    r"exhausted (?:your |the )?quota\b|\bindividual quota reached\b|"
    r"\bout of (?:ai )?(?:quota|credits)\b|\bmodel quota\b.{0,20}\b(?:exceeded|exhausted)\b")


def _mask_model(output: str, model: str) -> str:
    """앱이 넘긴 모델 문자열과 정확히 같은 토큰만 판정용 사본에서 가린다(원문·상태어는 그대로)."""
    if not isinstance(model, str) or not model.strip():
        return output
    # 뒤에 붙은 문장부호(. : , 등)는 이름의 일부가 아니다. 문장부호 뒤에 글자가 이어질 때만 같은 토큰으로 본다.
    return re.sub(rf"(?<![\w.:-]){re.escape(model)}(?![\w-]|[.:/][\w-])", "<model>", output, flags=re.IGNORECASE)


def _antigravity_diagnosis(text: str) -> str:
    """사람이 읽는 진단만 남긴다. stderr의 `AGY_ERROR: {...}` 줄은 JSON으로 읽어 메시지만 쓰고,
    `retryable` 같은 필드 이름·값은 일시성 근거로 쓰지 않는다(상태는 `_antigravity_status`가 따로 읽는다)."""
    lines = []
    for line in text.split("\n"):
        match = re.match(r"\s*agy_error:\s*(\{.*\})\s*$", line, flags=re.IGNORECASE)
        if not match:
            lines.append(line)
            continue
        try:
            payload = json.loads(match[1])
        except ValueError:
            continue
        if isinstance(payload, dict):
            lines.append(str(payload.get("short_error") or payload.get("message") or ""))
    return "\n".join(lines)


def _antigravity_status(text: str) -> int | None:
    """구조화 필드 → 줄 머리 상태 표기 → 상태 필드·줄 머리의 gRPC 이름 순으로 HTTP 상태를 찾는다.
    문장 중간이나 리소스 경로 속 숫자(models/custom-code:429)는 상태로 읽지 않는다."""
    if match := re.search(r"[\"']code[\"']\s*:\s*(\d{3})\b", text):
        return int(match[1])
    lines = [re.sub(r"^(?:error|agy_error):\s*", "", line.strip(), flags=re.IGNORECASE) for line in text.split("\n")]
    for line in lines:
        for pattern in _ANTIGRAVITY_STATUS_LINE:
            if match := pattern.match(line):
                return int(match[1])
    if (match := re.search(r"[\"']status[\"']\s*:\s*[\"']([A-Z_]+)[\"']", text)) and match[1] in _ANTIGRAVITY_STATUS_NAMES:
        return _ANTIGRAVITY_STATUS_NAMES[match[1]]
    for line in lines:
        if (match := re.match(r"([A-Z][A-Z_]{2,})\b", line)) and match[1] in _ANTIGRAVITY_STATUS_NAMES:
            return _ANTIGRAVITY_STATUS_NAMES[match[1]]
    return None


def _antigravity_failure(text: str) -> str | None:
    """판정 순서: 무조건부 모델·강도 거부 → AI 크레딧 잔액 부족 → 상태 429·503
    → (상태가 없을 때) 한도·용량 문구. 나머지는 공용 규칙."""
    lowered = _antigravity_diagnosis(text).lower()
    temporary = _ANTIGRAVITY_TEMPORARY.search(_ANTIGRAVITY_NOT_TEMPORARY.sub(" ", lowered))
    if _ANTIGRAVITY_REJECTION.search(lowered) or (_ANTIGRAVITY_ACCOUNT_REJECTION.search(lowered) and not temporary):
        return "configuration"
    if _ANTIGRAVITY_CREDITS.search(lowered):
        return "usage_limit"
    status = _antigravity_status(text)
    if status == 429:
        return "usage_limit"
    if status == 503:
        return "other"
    if status is None and _ANTIGRAVITY_USAGE.search(lowered):
        return "usage_limit"
    if status is None and re.search(r"\bno capacity available\b", lowered):
        return "other"
    return None


def classify_cli_failure(output: str, *, cli: str | None = None, model: str = "") -> str:
    """실패 진단만 전달한다. 성공한 번역 텍스트는 한도 판정에 넣지 않는다.
    `model`은 antigravity에서만 판정용 사본의 모델 이름을 가리는 데 쓴다."""
    lowered = output.lower()
    if cli == "antigravity":
        masked = _mask_model(output, model)
        if kind := _antigravity_failure(masked):
            return kind
        lowered = masked.lower()
    if re.search(r"(?:model|reasoning.effort|effort).{0,100}(?:not found|not available|not supported|unsupported|invalid|does not exist|not have access)|"
                 r"(?:unknown|invalid|unsupported|unavailable).{0,40}(?:model|effort)|model_not_found", lowered):
        return "configuration"
    if re.search(rf"{LIMIT_NAMES}|{LIMIT_MESSAGES}|"
                 # Claude의 알려진 짧은 계정 안내만 유지하고 일반적인 'the limit'는 받지 않는다.
                 r"\byou've hit your limit(?:[.!·\r\n]|$)|"
                 r"\bout of (?:extra )?usage\b|exceeded (?:your |the )?(?:current )?quota\b|"
                 r"\byour workspace is out of credits\b|too many requests|"
                 r"\b(?:http(?:/\d(?:\.\d)?)?|status(?: code)?|error(?: code)?)[\s:\"'=]*429\b|"
                 r"사용량.{0,12}한도|구독.{0,12}한도", lowered):
        return "usage_limit"
    if cli == "antigravity" and re.search(r"\bunauthenticated\b", lowered):
        return "authentication"
    if re.search(SIGNED_OUT + r"|(?:login|log in|sign in|authenticate).{0,20}(?:required|first)|"
                 r"authentication|unauthorized|invalid.{0,10}(?:api.?key|token)|\b401\b|로그인", lowered):
        return "authentication"
    return "other"

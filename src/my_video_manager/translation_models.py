"""번역 방식에 독립적인 모델 선택 값 객체."""

from dataclasses import dataclass


@dataclass(frozen=True)
class TranslationModelChoice:
    provider: str
    model_id: str
    label: str
    is_default: bool = False
    # None: 미확인, (): 미지원, 나머지: 선택 가능한 명시적 강도 목록.
    # UI의 '기본'은 목록 값이 아니라 실행 시 추론 강도 인자를 생략하는 선택이다.
    reasoning_efforts: tuple[str, ...] | None = None

    @property
    def reasoning_supported(self) -> bool | None:
        return None if self.reasoning_efforts is None else bool(self.reasoning_efforts)

    @property
    def id(self):
        return self.model_id


@dataclass(frozen=True)
class TranslationProvider:
    id: str
    label: str
    models: tuple[TranslationModelChoice, ...]
    external_notice: str
    batch_size: int

    @property
    def default_model(self):
        return next((m.model_id for m in self.models if m.is_default), "")


@dataclass(frozen=True)
class ApiPreset:
    """범용 API 주소를 채워 주는 프리셋. 고른 뒤 주소는 자유롭게 바꿀 수 있다."""

    id: str
    label: str
    base_url: str
    requires_key: bool | None  # 화면 안내용. None은 입력한 주소가 정한다.


EXPENSIVE_EFFORTS = ("xhigh", "max")
CLI_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# agy models 실측(1.5.23) 기준 대표 모델. 강도 접미사가 모델 ID에 포함되므로 --effort와 중복 지정하지 않는다.
ANTIGRAVITY_DEFAULT_MODEL = "gemini-4-neon-high"
ANTIGRAVITY_MODELS = tuple(
    TranslationModelChoice(
        "antigravity",
        model_id,
        label,
        is_default=model_id == ANTIGRAVITY_DEFAULT_MODEL,
        reasoning_efforts=(),
    )
    for model_id, label in (
        ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
        ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
        ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
        ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
        ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
        ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
        ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
        ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
        ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
        ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
        ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
        ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
        ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
        ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
        ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
        ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
        ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    )
)
API_PROVIDER = "openai_compatible"
GEMMA_PROVIDER = "gemma_local"
# 로컬 서버는 localhost가 ::1부터 시도되어 늦어지지 않게 127.0.0.1로 적는다.
API_PRESETS = (
    ApiPreset("openai", "OpenAI", "https://api.openai.com/v1", True),
    ApiPreset("gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", True),
    ApiPreset("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", True),
    ApiPreset("ollama", "Ollama", "http://127.0.0.1:11434/v1", False),
    ApiPreset("lmstudio", "LM Studio", "http://127.0.0.1:1234/v1", False),
    ApiPreset("custom", "직접 입력", "", None),
)
PROVIDERS = (
    TranslationProvider("codex", "Codex (CLI)", (
        TranslationModelChoice("codex", "gpt-5.6-terra", "GPT-5.6 Terra", True, reasoning_efforts=CLI_EFFORTS),
    ), "Codex를 고르면 자막 텍스트가 OpenAI 서버로 전송됩니다. CLI 설치와 구독 로그인이 필요합니다.", 120),
    TranslationProvider("claude", "Claude (CLI)", (
        TranslationModelChoice("claude", "claude-sonnet-5-5", "Claude Sonnet 5.5", True, reasoning_efforts=CLI_EFFORTS),
    ), "Claude를 고르면 자막 텍스트가 Anthropic 서버로 전송됩니다. CLI 설치와 구독 로그인이 필요합니다.", 120),
    TranslationProvider("antigravity", "Antigravity (CLI)", ANTIGRAVITY_MODELS,
        "Antigravity를 고르면 자막 텍스트가 Google Antigravity 서버로 전송됩니다. agy CLI 설치와 로그인이 필요하며 계정 요금제·과금 방식은 사용자가 확인합니다.", 120),
    TranslationProvider(API_PROVIDER, "범용 API (OpenAI 호환)", (),
        "범용 API를 고르면 자막 텍스트가 설정한 Base URL의 서버로 전송됩니다. 요금은 그 서버의 정책을 따릅니다.", 80),
    TranslationProvider(GEMMA_PROVIDER, "Gemma 로컬", (),
        "Gemma 로컬을 고르면 이 PC에서 번역하며 자막 텍스트를 밖으로 보내지 않습니다. 받아쓰기가 그래픽카드를 쓰는 동안에는 번역이 잠시 멈췄다가 이어집니다.", 24),
)
CLI_PROVIDERS = tuple(p.id for p in PROVIDERS if p.id not in (API_PROVIDER, GEMMA_PROVIDER))
DEFAULT_PROVIDER = PROVIDERS[0].id
TRANSLATION_CHOICES = tuple((p.id, p.label) for p in PROVIDERS)


def provider(identifier):
    for item in PROVIDERS:
        if item.id == identifier:
            return item
    raise ValueError("지원하지 않는 번역 방식입니다.")


def stored_provider(identifier):
    """DB에 저장된 번역 방식. 지금 등록되지 않은 값이면 기본 방식으로 읽는다."""
    return identifier if any(item.id == identifier for item in PROVIDERS) else DEFAULT_PROVIDER


def has_effort_suffix(model) -> bool:
    if not isinstance(model, str) or not model:
        return False
    lowered = model.lower()
    return any(lowered.endswith(f"-{effort}") for effort in CLI_EFFORTS)


def model_choice(identifier, model):
    selected = provider(identifier)
    if identifier not in CLI_PROVIDERS or identifier == "antigravity" and has_effort_suffix(model):
        efforts = ()
    else:
        efforts = CLI_EFFORTS
    return next((m for m in selected.models if m.model_id == model), TranslationModelChoice(
        identifier, model, model if isinstance(model, str) and model else "기본(CLI 기본값)",
        reasoning_efforts=efforts))

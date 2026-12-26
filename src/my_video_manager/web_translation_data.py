"""번역 선택의 공개 표시 계약."""
from typing import TypedDict


class TranslationSelectionData(TypedDict):
    provider: str
    model: str
    effort: str


class TranslationModelData(TypedDict):
    id: str
    label: str
    efforts: list[str]


class TranslationProviderData(TypedDict):
    id: str
    label: str
    default_model: str
    notice: str
    models: list[TranslationModelData]
    custom_efforts: list[str]
    effort_suffixes: list[str]
    unknown_model: TranslationModelData
    expensive_efforts: list[str]
    effort_notice: str


class TranslationSettingsData(TypedDict):
    provider: str
    # 구독 CLI마다 하나. 범용 API의 모델은 TranslationApiSettingsData에 있다.
    selections: list[TranslationSelectionData]
    providers: list[TranslationProviderData]


class TranslationApiPresetData(TypedDict):
    id: str
    label: str
    base_url: str
    requires_key: bool | None


class TranslationApiKeyData(TypedDict):
    """저장한 API 키의 표시 값. server(scheme·host·port)가 같은 주소에만 쓴다."""
    server: str
    masked: str


class TranslationApiSettingsData(TypedDict):
    """저장한 범용 API 설정. saved가 거짓이면 처음 고를 프리셋의 기본값이다."""
    preset: str
    base_url: str
    model: str
    request_interval: float
    batch_size: int
    saved: bool
    local: bool
    server: str
    key: TranslationApiKeyData | None
    key_error: str
    presets: list[TranslationApiPresetData]


class TranslationApiDraftData(TypedDict):
    """번역 대화상자의 범용 API 입력. 숫자는 입력한 글자 그대로다. api_key는 새로 넣은 키만 담고, 비우면 저장한 키를 쓴다."""
    preset: str
    base_url: str
    model: str
    request_interval: str
    batch_size: str
    api_key: str


class TranslationApiCheckData(TypedDict):
    """마지막 연결 확인. pending이면 tone·message·models는 비어 있다. tone은 success, warning, error다."""
    pending: bool
    tone: str
    message: str
    models: list[str]

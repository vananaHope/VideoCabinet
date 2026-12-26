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


class TranslationCliActionData(TypedDict):
    """지금 누를 수 있는 구독 CLI 단추. id를 cli 동작의 command로 돌려보낸다."""
    id: str
    label: str
    destructive: bool


class TranslationCliTaskData(TypedDict):
    """진행 중인 구독 CLI 작업. percent는 내려받는 동안만 있다. locked면 짧은 조회라 취소할 수 없고, 아니면 actions가 이 작업의 단추다."""
    label: str
    percent: int | None
    locked: bool


class TranslationCliNoticeData(TypedDict):
    """끝난 작업의 결과. tone은 success, info, warning, error다."""
    tone: str
    message: str


class TranslationCliData(TypedDict):
    """구독 CLI 하나의 설치·로그인·업데이트 상태. 처음 조회하기 전에는 source와 login이 빈 문자열이다."""
    id: str
    # system(PATH), managed(앱 관리형), missing
    source: str
    source_label: str
    version: str
    # supported, outdated_unsupported, unknown
    support: str
    # logged_in, logged_out, unknown
    login: str
    login_label: str
    # 새 버전이 있을 때만 그 버전.
    new_version: str
    auto_update: bool
    hint: str
    warning: str
    task: TranslationCliTaskData | None
    notice: TranslationCliNoticeData | None
    actions: list[TranslationCliActionData]


class TranslationGemmaDraftData(TypedDict):
    """번역 대화상자의 Gemma 로컬 입력. 숫자는 입력한 글자 그대로다. model이 file이면 path의 .gguf를 쓴다."""
    model: str
    path: str
    device: str
    batch_size: str
    context_size: str
    temperature: str


class TranslationGemmaFileData(TypedDict):
    """고를 수 있는 모델이나 장치 하나. size는 받을 파일의 바이트 수이고, 받을 것이 없으면 0이다."""
    id: str
    label: str
    detail: str
    size: int
    installed: bool


class TranslationGemmaTaskData(TypedDict):
    """진행 중인 받기·지우기. percent는 내려받는 동안만 있다."""
    label: str
    percent: int | None
    cancellable: bool


class TranslationGemmaNoticeData(TypedDict):
    """끝난 작업의 결과. tone은 success, info, error다."""
    tone: str
    message: str


class TranslationGemmaData(TypedDict):
    """Gemma 로컬의 모델·장치 목록과 받기 상태. 자동 장치의 size와 installed는 확인한 장치의 것이다."""
    models: list[TranslationGemmaFileData]
    devices: list[TranslationGemmaFileData]
    context_sizes: list[str]
    defaults: TranslationGemmaDraftData
    # 파일 고르기 창에서 고른 .gguf 경로. 고르기 전에는 빈 문자열이다.
    picked: str
    task: TranslationGemmaTaskData | None
    notice: TranslationGemmaNoticeData | None


class TranslationGemmaSummaryData(TypedDict):
    """설정 화면의 요약. ready가 거짓이면 번역하기 전에 받을 것이 있다."""
    model: str
    device: str
    state: str
    ready: bool

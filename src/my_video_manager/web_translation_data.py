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
    policy: str
    valid_until: str | None
    policy_warning: str
    warning: bool
    training_warning: bool
    expired_warning: bool


class TranslationProviderData(TypedDict):
    id: str
    label: str
    default_model: str
    notice: str
    models: list[TranslationModelData]
    custom_efforts: list[str]
    effort_suffixes: list[str]
    cli_default: bool
    unknown_model: TranslationModelData
    expensive_efforts: list[str]
    effort_notice: str


class TranslationSettingsData(TypedDict):
    provider: str
    selections: list[TranslationSelectionData]
    providers: list[TranslationProviderData]
    key_masked: str
    key_error: str
    fallback: bool
    fallback_notice: str


def translation_settings_data(core) -> TranslationSettingsData:
    """코어의 번역 설정에, 화면이 아직 읽는 OpenCode Go 전용 필드(#552에서 없앤다)를 빈 값으로 채운다."""
    def model(data):
        return dict(data, policy='', valid_until=None, policy_warning='', warning=False, training_warning=False,
                    expired_warning=False)

    settings = core.translation_settings()
    providers = [dict(item, models=[model(m) for m in item['models']], unknown_model=model(item['unknown_model']),
                      cli_default=True) for item in settings['providers']]
    return dict(settings, providers=providers, key_masked='', key_error='', fallback=False, fallback_notice='')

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
    selections: list[TranslationSelectionData]
    providers: list[TranslationProviderData]

"""웹 설정의 표시 데이터. 저장 형식은 기존 키 배치·설정 API가 소유한다."""
from typing import TypedDict

from .web_contract_types import GenerationData
from .web_translation_data import (TranslationApiSettingsData, TranslationCliData, TranslationGemmaSummaryData,
                                   TranslationSettingsData)
from .web_update_data import UpdateStatusData


class SettingKeyData(TypedDict):
    id: str
    label: str
    keys: list[str]
    defaults: list[str]
    display: str
    defaultDisplay: str
    note: str


class RecommendationPeriodData(TypedDict):
    criterion: str
    label: str
    description: str
    days: float | None
    error: str
    defaultDays: float
    minimumDays: float
    maximumDays: float


class SettingsData(GenerationData):
    version: str
    releasesUrl: str
    bindings: list[SettingKeyData]
    minimum: float
    scanning: bool
    automaticDetection: bool
    recommendationPeriods: list[RecommendationPeriodData]
    sceneIndexAcceleration: str
    translationCli: str
    translation: TranslationSettingsData
    # 범용 API를 고른 동안만 있다.
    translationApi: TranslationApiSettingsData | None
    # 구독 CLI를 고른 동안만 있다.
    translationCliStatus: TranslationCliData | None
    # Gemma 로컬을 고른 동안만 있다.
    translationGemma: TranslationGemmaSummaryData | None
    heldTranslations: int
    failedTranslations: int
    update: UpdateStatusData


class CapturedKeyData(TypedDict):
    command: str
    key: str
    display: str
    cancelled: bool
    error: str
    continuing: bool

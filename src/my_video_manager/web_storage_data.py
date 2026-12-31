"""설정 저장 공간 구역의 생성 계약과 직렬화."""
import json
from typing import TypedDict

from .storage_cleanup import (
    STORAGE_CLEANUP_CATEGORIES,
    StorageCategorySummary,
    StorageCleanupCategory,
    StorageCleanupResult,
    StorageCleanupSummary,
    StorageKindResult,
    StorageKindSummary,
    parse_categories,
)
from .web_contract_types import GenerationData


_CATEGORY_META: dict[StorageCleanupCategory, tuple[str, str, str, bool]] = {
    StorageCleanupCategory.EXCLUDED: (
        '제외 영상',
        '라이브러리에서 제외한 영상의 캐시와 장면 색인입니다(유사 중복 정리로 제외한 영상 포함).',
        '',
        True,
    ),
    StorageCleanupCategory.ORPHAN: (
        'DB에 연결되지 않은 고아 캐시',
        '라이브러리 영상과 연결되지 않은 장면 색인·썸네일·미리보기 장면입니다. 진행 중 임시 파일과 사용자 파일은 건드리지 않습니다.',
        '',
        True,
    ),
    StorageCleanupCategory.MISSING: (
        '파일 없음 영상',
        '제외하지 않았지만 현재 파일 위치가 없는 영상입니다. 외장 드라이브를 잠시 분리한 상태라면 정리하지 않는 편이 안전합니다.',
        '썸네일을 지우면 라이브러리 카드가 빈 썸네일로 바뀝니다.',
        False,
    ),
}


class StorageKindSummaryData(TypedDict):
    count: int
    bytes: int


class StorageCategorySummaryData(TypedDict):
    category: str
    label: str
    description: str
    warning: str
    defaultSelected: bool
    targetCount: int
    totalCount: int
    totalBytes: int
    sceneIndex: StorageKindSummaryData
    thumbnails: StorageKindSummaryData
    previews: StorageKindSummaryData


class StorageKindResultData(TypedDict):
    cleaned: int
    skipped: int
    failed: int
    reclaimedBytes: int


class StorageCleanupResultData(TypedDict):
    categories: list[str]
    reclaimedBytes: int
    sceneIndex: StorageKindResultData
    thumbnails: StorageKindResultData
    previews: StorageKindResultData
    compactionWarning: str


class StorageData(GenerationData):
    loaded: bool
    busy: bool
    operation: str
    lockReason: str
    totalBytes: int
    categories: list[StorageCategorySummaryData]
    lastResult: StorageCleanupResultData | None
    warning: str
    error: str


def _kind_summary_data(kind: StorageKindSummary) -> StorageKindSummaryData:
    return StorageKindSummaryData(count=kind.count, bytes=kind.bytes)


def _category_summary_data(item: StorageCategorySummary) -> StorageCategorySummaryData:
    label, description, warning, default_selected = _CATEGORY_META[item.category]
    return StorageCategorySummaryData(
        category=item.category.value,
        label=label,
        description=description,
        warning=warning,
        defaultSelected=default_selected,
        targetCount=item.target_count,
        totalCount=item.total_count,
        totalBytes=item.total_bytes,
        sceneIndex=_kind_summary_data(item.scene_index),
        thumbnails=_kind_summary_data(item.thumbnails),
        previews=_kind_summary_data(item.previews),
    )


def _kind_result_data(kind: StorageKindResult) -> StorageKindResultData:
    return StorageKindResultData(
        cleaned=kind.cleaned,
        skipped=kind.skipped,
        failed=kind.failed,
        reclaimedBytes=kind.reclaimed_bytes,
    )


def empty_categories_data() -> list[StorageCategorySummaryData]:
    return [
        _category_summary_data(
            StorageCategorySummary(
                category=cat,
                target_count=0,
                scene_index=StorageKindSummary(),
                thumbnails=StorageKindSummary(),
                previews=StorageKindSummary(),
            )
        )
        for cat in STORAGE_CLEANUP_CATEGORIES
    ]


def storage_summary_categories_data(summary: StorageCleanupSummary) -> list[StorageCategorySummaryData]:
    return [_category_summary_data(item) for item in summary.categories]


def storage_result_data(result: StorageCleanupResult) -> StorageCleanupResultData:
    ordered = [cat.value for cat in STORAGE_CLEANUP_CATEGORIES if cat in result.categories]
    return StorageCleanupResultData(
        categories=ordered,
        reclaimedBytes=result.reclaimed_bytes,
        sceneIndex=_kind_result_data(result.scene_index),
        thumbnails=_kind_result_data(result.thumbnails),
        previews=_kind_result_data(result.previews),
        compactionWarning=result.compaction_warning,
    )


def parse_storage_categories_json(raw: str) -> frozenset[StorageCleanupCategory]:
    try:
        items = json.loads(raw)
    except ValueError as error:
        raise ValueError('정리 분류 요청을 읽을 수 없습니다.') from error
    if not isinstance(items, list):
        raise ValueError('정리 분류 요청 형식이 올바르지 않습니다.')
    return parse_categories(items)

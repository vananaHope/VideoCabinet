import json
from typing import TypedDict

from .near_duplicate_cleanup import NearCleanupChoice, NearCleanupPreview, NearCleanupRequest
from .near_duplicates import DismissalRequest
from .translation_source import ONSCREEN, TRANSCRIPT
from .web_contract_types import GenerationData
from .web_duplicates_data import ComparedVideoData, FileLocationData, compared_data
from .web_folders_data import RestorableVideoData


_SUBTITLE_KINDS = {TRANSCRIPT: '원어 자막', ONSCREEN: '화면 자막'}


class NearDuplicateVideoData(ComparedVideoData):
    size: int | None
    locations: list[FileLocationData]


class NearDuplicateGroupData(TypedDict):
    videos: list[NearDuplicateVideoData]
    suggested: int


class DismissalData(TypedDict):
    dismissedAt: str
    videos: list[RestorableVideoData]


class NearDuplicatesData(TypedDict):
    groups: list[NearDuplicateGroupData]
    compared: int
    unindexed: int
    dismissals: list[DismissalData]


class NearDuplicateSearchData(GenerationData):
    found: NearDuplicatesData | None
    error: str


class NearDuplicateDismissalRequest(TypedDict):
    videoIds: list[int]
    apart: int | None


class NearCleanupChoiceData(TypedDict):
    videoIds: list[int]
    keep: int


class NearCleanupRequestData(NearCleanupChoiceData):
    token: str


class MergedSubtitlesData(TypedDict):
    kind: str
    lines: int
    translated: int


class MergedSeriesData(TypedDict):
    name: str
    episode: int


class NearCleanupPreviewData(TypedDict):
    files: list[FileLocationData]
    tags: int
    newHighlights: int
    enrichedHighlights: int
    viewings: int
    subtitles: list[MergedSubtitlesData]
    series: MergedSeriesData | None
    disconnects: list[str]
    lengthsDiffer: bool
    token: str


class NearCleanupAnswerData(NearCleanupChoiceData):
    preview: NearCleanupPreviewData | None
    error: str


def near_duplicates_data(found) -> NearDuplicatesData:
    return NearDuplicatesData(
        groups=[NearDuplicateGroupData(suggested=group.suggested, videos=[NearDuplicateVideoData(
            **compared_data(video), size=video.size,
            locations=[FileLocationData(path=str(location.path), size=location.size) for location in video.locations])
            for video in group.videos]) for group in found.groups],
        compared=found.compared, unindexed=found.unindexed,
        dismissals=[DismissalData(dismissedAt=dismissal.dismissed_at, videos=[RestorableVideoData(
            id=video.id, title=video.title, missing=video.missing, excluded=video.excluded)
            for video in dismissal.videos]) for dismissal in found.dismissals])


def video_ids(text) -> tuple[int, ...]:
    return _ids(_parsed(text))


def dismissal_request(text) -> DismissalRequest:
    data = _parsed(text)
    if not isinstance(data, dict) or not {'videoIds', 'apart'} <= data.keys():
        raise ValueError('요청을 읽을 수 없습니다.')
    apart = data['apart']
    return DismissalRequest(_ids(data['videoIds']), None if apart is None else _ids([apart])[0])


def cleanup_preview_data(preview: NearCleanupPreview) -> NearCleanupPreviewData:
    records = preview.records
    return NearCleanupPreviewData(
        files=[FileLocationData(path=str(location.path), size=location.size) for location in preview.files],
        tags=len(records.tag_ids), newHighlights=len(records.new_highlights),
        enrichedHighlights=len(records.enriched_highlights), viewings=len(records.viewings),
        subtitles=[MergedSubtitlesData(kind=_SUBTITLE_KINDS[copied.source], lines=copied.lines, translated=copied.translated)
                   for copied in records.subtitles],
        series=MergedSeriesData(name=records.series.name, episode=records.series.episode) if records.series else None,
        disconnects=[str(path) for path in preview.disconnects], lengthsDiffer=preview.lengths_differ, token=preview.token)


def cleanup_choice(text) -> NearCleanupChoice:
    return _cleanup_choice(_parsed(text))


def near_cleanup_request(text) -> NearCleanupRequest:
    data = _parsed(text)
    choice = _cleanup_choice(data)
    if not isinstance(data.get('token'), str):
        raise ValueError('요청을 읽을 수 없습니다.')
    return NearCleanupRequest(choice, data['token'])


def _cleanup_choice(data) -> NearCleanupChoice:
    if not isinstance(data, dict) or not {'videoIds', 'keep'} <= data.keys():
        raise ValueError('요청을 읽을 수 없습니다.')
    return NearCleanupChoice(_ids(data['videoIds']), _ids([data['keep']])[0])


def _parsed(text):
    try:
        return json.loads(text)
    except ValueError as error:
        raise ValueError('요청을 읽을 수 없습니다.') from error


def _ids(value) -> tuple[int, ...]:
    if not isinstance(value, list) or not all(type(video_id) is int for video_id in value):
        raise ValueError('요청을 읽을 수 없습니다.')
    return tuple(value)

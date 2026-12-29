import json
from typing import TypedDict

from .near_duplicates import DismissalRequest
from .web_contract_types import GenerationData
from .web_duplicates_data import ComparedVideoData, FileLocationData, compared_data
from .web_folders_data import RestorableVideoData


class NearDuplicateVideoData(ComparedVideoData):
    size: int | None
    locations: list[FileLocationData]


class NearDuplicateGroupData(TypedDict):
    videos: list[NearDuplicateVideoData]
    suggested: int


class DismissalData(TypedDict):
    dismissedAt: str
    videos: list[RestorableVideoData]


class NearDuplicatesData(GenerationData):
    """error가 있으면 찾지 못한 까닭이고 나머지는 비어 있다."""
    groups: list[NearDuplicateGroupData]
    compared: int
    unindexed: int
    dismissals: list[DismissalData]
    error: str


class NearDuplicateDismissalRequest(TypedDict):
    videoIds: list[int]
    apart: int | None


def near_duplicates_data(found) -> dict:
    return dict(
        groups=[NearDuplicateGroupData(suggested=group.suggested, videos=[NearDuplicateVideoData(
            **compared_data(video), size=video.size,
            locations=[FileLocationData(path=str(location.path), size=location.size) for location in video.locations])
            for video in group.videos]) for group in found.groups],
        compared=found.compared, unindexed=found.unindexed,
        dismissals=[DismissalData(dismissedAt=dismissal.dismissed_at, videos=[RestorableVideoData(
            id=video.id, title=video.title, missing=video.missing, excluded=video.excluded)
            for video in dismissal.videos]) for dismissal in found.dismissals], error='')


def failure_data(message) -> dict:
    return dict(groups=[], compared=0, unindexed=0, dismissals=[], error=message)


def video_ids(text) -> tuple[int, ...]:
    return _ids(_parsed(text))


def dismissal_request(text) -> DismissalRequest:
    data = _parsed(text)
    if not isinstance(data, dict) or not {'videoIds', 'apart'} <= data.keys():
        raise ValueError('요청을 읽을 수 없습니다.')
    apart = data['apart']
    return DismissalRequest(_ids(data['videoIds']), None if apart is None else _ids([apart])[0])


def _parsed(text):
    try:
        return json.loads(text)
    except ValueError as error:
        raise ValueError('요청을 읽을 수 없습니다.') from error


def _ids(value) -> tuple[int, ...]:
    if not isinstance(value, list) or not all(type(video_id) is int for video_id in value):
        raise ValueError('요청을 읽을 수 없습니다.')
    return tuple(value)

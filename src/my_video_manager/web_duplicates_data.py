"""중복 정리 구역의 공개 JSON 데이터."""
import json
from pathlib import Path
from typing import TypedDict

from .duplicates import CleanupRequest
from .statistics import format_label
from .web_contract_types import GenerationData
from .web_library_data import thumbnail_url

_CODEC_NAMES = {'h264': 'H.264', 'hevc': 'HEVC', 'mpeg4': 'MPEG-4', 'mpeg2video': 'MPEG-2', 'vp8': 'VP8', 'vp9': 'VP9',
                'av1': 'AV1', 'wmv3': 'WMV9', 'eac3': 'E-AC3', 'opus': 'Opus', 'vorbis': 'Vorbis', 'truehd': 'TrueHD'}


class DuplicateLocationData(TypedDict):
    """복사본 하나. size가 없으면 용량을 모른다. subtitles는 이 위치만 남아도 연결되는 외부 자막 파일의 경로다."""
    path: str
    size: int | None
    subtitles: list[str]


class DuplicateGroupData(TypedDict):
    """복사본이 있는 영상 하나. keep은 처음에 남길 것으로 고른 위치다."""
    videoId: int
    title: str
    thumbnail: str | None
    duration: float
    format: str
    width: int | None
    height: int | None
    bitrate: float | None
    locations: list[DuplicateLocationData]
    keep: str
    tagCount: int
    highlightCount: int
    hasSubtitles: bool
    hasTranslation: bool
    finished: bool
    abandoned: bool


class DuplicatesData(GenerationData):
    groups: list[DuplicateGroupData]


class DuplicateCodecData(TypedDict):
    """펼친 그룹의 파일 하나에서 읽은 코덱. 오지 않은 위치는 아직 읽는 중이다.

    state는 read(읽음)·failed(읽지 못함, message가 까닭)·missing(파일 없음)이다.
    """
    videoId: int
    path: str
    state: str
    video: str
    audio: str
    message: str


class DuplicateCleanupRequest(TypedDict):
    """cleanDuplicate에 넘기는 요청. keep과 discard를 합치면 화면에서 본 그룹의 위치 전부다."""
    videoId: int
    keep: list[str]
    discard: list[str]


def group_data(group) -> DuplicateGroupData:
    return DuplicateGroupData(
        videoId=group.video_id, title=group.title, thumbnail=thumbnail_url(group.video_id, group.thumbnail),
        duration=group.duration, format=format_label(group.format), width=group.width, height=group.height,
        bitrate=group.bitrate, keep=str(group.keep), tagCount=group.tag_count, highlightCount=group.highlight_count,
        locations=[DuplicateLocationData(path=str(location.path), size=location.size,
                                         subtitles=[str(path) for path in location.subtitles])
                   for location in group.locations],
        hasSubtitles=group.has_subtitles, hasTranslation=group.has_translation,
        finished=group.status.finished, abandoned=group.status.abandoned)


def codec_data(video_id, reading) -> DuplicateCodecData:
    def label(name):
        return _CODEC_NAMES.get(name, name.upper())
    codecs = reading.codecs
    return DuplicateCodecData(videoId=video_id, path=str(reading.path), state=reading.state.value,
                              video=label(codecs.video) if codecs else '',
                              audio=', '.join(map(label, codecs.audio)) if codecs else '', message=reading.message)


def cleanup_request(text) -> CleanupRequest:
    """화면이 보낸 요청을 읽는다. 모양이 다르면 ValueError이고, 경로가 지금 그룹의 것인지는 코어가 확인한다."""
    try:
        data = json.loads(text)
        video_id, keep, discard = data['videoId'], data['keep'], data['discard']
    except (ValueError, TypeError, KeyError) as error:
        raise ValueError('정리 요청을 읽을 수 없습니다.') from error
    if type(video_id) is not int or not all(
            isinstance(paths, list) and all(isinstance(path, str) for path in paths) for paths in (keep, discard)):
        raise ValueError('정리 요청을 읽을 수 없습니다.')
    return CleanupRequest(video_id, tuple(map(Path, keep)), tuple(map(Path, discard)))

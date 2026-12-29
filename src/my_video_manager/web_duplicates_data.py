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
    path: str
    size: int | None
    subtitlesIfKept: list[str]


class DuplicateGroupData(TypedDict):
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
    videoId: int
    path: str
    state: str
    video: str
    audio: str
    message: str


class DuplicateCleanupRequest(TypedDict):
    videoId: int
    keep: list[str]
    discard: list[str]
    disconnects: list[str]


def group_data(group) -> DuplicateGroupData:
    return DuplicateGroupData(
        videoId=group.video_id, title=group.title, thumbnail=thumbnail_url(group.video_id, group.thumbnail),
        duration=group.duration, format=format_label(group.format), width=group.width, height=group.height,
        bitrate=group.bitrate, keep=str(group.keep), tagCount=group.tag_count, highlightCount=group.highlight_count,
        locations=[DuplicateLocationData(path=str(location.path), size=location.size,
                                         subtitlesIfKept=[str(path) for path in location.subtitles_if_kept])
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
    try:
        data = json.loads(text)
        video_id = data['videoId']
        places = [data[name] for name in ('keep', 'discard', 'disconnects')]
    except (ValueError, TypeError, KeyError) as error:
        raise ValueError('정리 요청을 읽을 수 없습니다.') from error
    if type(video_id) is not int or not all(
            isinstance(paths, list) and all(isinstance(path, str) for path in paths) for paths in places):
        raise ValueError('정리 요청을 읽을 수 없습니다.')
    return CleanupRequest(video_id, *(tuple(map(Path, paths)) for paths in places))

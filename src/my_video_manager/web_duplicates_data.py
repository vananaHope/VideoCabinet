import json
from pathlib import Path
from typing import TypedDict

from .duplicates import CleanupRequest
from .statistics import format_label
from .web_contract_types import GenerationData
from .web_library_data import thumbnail_url

_CODEC_NAMES = {'h264': 'H.264', 'hevc': 'HEVC', 'mpeg4': 'MPEG-4', 'mpeg2video': 'MPEG-2', 'vp8': 'VP8', 'vp9': 'VP9',
                'av1': 'AV1', 'wmv3': 'WMV9', 'eac3': 'E-AC3', 'opus': 'Opus', 'vorbis': 'Vorbis', 'truehd': 'TrueHD'}


class FileLocationData(TypedDict):
    path: str
    size: int | None


class DuplicateLocationData(FileLocationData):
    subtitlesIfKept: list[str]


class ComparedVideoData(TypedDict):
    videoId: int
    title: str
    thumbnail: str | None
    duration: float
    format: str
    width: int | None
    height: int | None
    bitrate: float | None
    tagCount: int
    highlightCount: int
    hasSubtitles: bool
    hasTranslation: bool
    finished: bool
    abandoned: bool


class DuplicateGroupData(ComparedVideoData):
    locations: list[DuplicateLocationData]
    keep: str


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


def compared_data(video) -> ComparedVideoData:
    return ComparedVideoData(
        videoId=video.video_id, title=video.title, thumbnail=thumbnail_url(video.video_id, video.thumbnail),
        duration=video.duration, format=format_label(video.format), width=video.width, height=video.height,
        bitrate=video.bitrate, tagCount=video.tag_count, highlightCount=video.highlight_count,
        hasSubtitles=video.has_subtitles, hasTranslation=video.has_translation,
        finished=video.status.finished, abandoned=video.status.abandoned)


def group_data(group) -> DuplicateGroupData:
    return DuplicateGroupData(
        **compared_data(group), keep=str(group.keep),
        locations=[DuplicateLocationData(path=str(location.path), size=location.size,
                                         subtitlesIfKept=[str(path) for path in location.subtitles_if_kept])
                   for location in group.locations])


def codec_data(reading) -> DuplicateCodecData:
    def label(name):
        return _CODEC_NAMES.get(name, name.upper())
    codecs = reading.codecs
    return DuplicateCodecData(videoId=reading.video_id, path=str(reading.path), state=reading.state.value,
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

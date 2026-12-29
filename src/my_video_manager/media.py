"""고정 ffprobe 출력으로 검증할 수 있는 순수 미디어 판정."""

from dataclasses import dataclass
import json
import math

from .core import MediaInfo


VIDEO_SUFFIXES = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".wmv", ".ts", ".m2ts"}


@dataclass(frozen=True)
class MediaCodecs:
    """ffprobe의 코덱 이름. 오디오는 트랙 순서대로 같은 코덱을 한 번만 담고, 소리가 없으면 비어 있다."""
    video: str
    audio: tuple[str, ...] = ()


def _display_dimensions(stream):
    try:
        width, height = int(stream.get('width')), int(stream.get('height'))
    except (TypeError, ValueError, OverflowError):
        return None, None
    if width <= 0 or height <= 0:
        return None, None
    # ffprobe가 display matrix에서 해석한 rotation을 구형 rotate 태그보다 우선한다.
    rotations = [item.get('rotation') for item in stream.get('side_data_list', [])
                 if item.get('side_data_type') == 'Display Matrix']
    rotations.append(stream.get('tags', {}).get('rotate'))
    for value in rotations:
        try:
            rotation = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(rotation):
            continue
        if math.isclose(rotation % 180, 90, abs_tol=0.01):
            width, height = height, width
        break
    return width, height


def parse_ffprobe_result(output: str, *, suffix: str, returncode: int = 0, error: str = "") -> MediaInfo | None:
    """GIF·정지 이미지·음성·문서는 건너뛰고, 손상된 영상은 오류로 알린다."""
    if returncode:
        if suffix.lower() in VIDEO_SUFFIXES:
            raise RuntimeError(error.strip() or "영상 정보를 읽을 수 없습니다.")
        return None
    try:
        data = json.loads(output)
    except json.JSONDecodeError as exception:
        raise ValueError("ffprobe JSON을 읽을 수 없습니다.") from exception
    media_format = data.get("format", {})
    format_name = media_format.get("format_name", "")
    formats = format_name.split(",")
    if any(name in {"gif", "image2", "image2pipe"} or name.endswith("_pipe") for name in formats):
        return None
    streams = _video_streams(data)
    if not streams:
        return None
    for value in [media_format.get("duration"), *(stream.get("duration") for stream in streams)]:
        try:
            duration = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(duration) and duration > 0:
            return MediaInfo(duration, format_name, *_display_dimensions(streams[0]),
                             chapters=_chapters(data["chapters"]) if "chapters" in data else None)
    return None


def parse_codecs(output: str, *, returncode: int = 0, error: str = "") -> MediaCodecs:
    if returncode:
        raise RuntimeError(error.strip() or "영상 정보를 읽을 수 없습니다.")
    try:
        data = json.loads(output)
    except json.JSONDecodeError as exception:
        raise RuntimeError("ffprobe JSON을 읽을 수 없습니다.") from exception
    streams = _video_streams(data)
    if not streams:
        raise RuntimeError("영상 정보를 읽을 수 없습니다.")
    audio = dict.fromkeys(stream.get("codec_name") or "unknown" for stream in data["streams"]
                          if stream.get("codec_type") == "audio")
    return MediaCodecs(streams[0].get("codec_name") or "unknown", tuple(audio))


def _video_streams(data) -> list[dict]:
    """표지 그림과 정지 이미지를 뺀 비디오 스트림."""
    return [stream for stream in data.get("streams", [])
            if stream.get("codec_type") == "video"
            and not stream.get("disposition", {}).get("attached_pic")
            and not stream.get("disposition", {}).get("still_image")
            and str(stream.get("nb_frames")) != "1"]


def _chapters(items) -> tuple[tuple[str, float, float], ...]:
    """ffprobe -show_chapters의 장을 (제목, 시작, 끝) 초로. 시각을 읽을 수 없거나 끝이 시작보다 앞선 장은 뺀다."""
    chapters = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        try:
            start, end = float(item.get("start_time")), float(item.get("end_time"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(start) and math.isfinite(end) and 0 <= start < end:
            title = (item.get("tags") or {}).get("title", "")
            chapters.append((str(title), start, end))
    return tuple(chapters)

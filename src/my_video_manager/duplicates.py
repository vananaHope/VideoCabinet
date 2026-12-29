from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
import sqlite3
from threading import Lock
from typing import TYPE_CHECKING, Protocol

from .external_subtitles import connects
from .library import _fingerprint, _identity
from .viewing import ViewingStatus

if TYPE_CHECKING:
    from .media import MediaCodecs


class Trash(Protocol):
    def move(self, path: Path) -> None:
        """복구할 수 있는 휴지통으로 옮긴다. 옮기지 못하면 파일을 그대로 두고 까닭을 담은 OSError를 낸다."""


@dataclass(frozen=True)
class DuplicateLocation:
    path: Path
    size: int | None
    subtitles: tuple[Path, ...] = ()


@dataclass(frozen=True)
class DuplicateGroup:
    video_id: int
    title: str
    duration: float
    format: str
    thumbnail: Path
    width: int | None
    height: int | None
    locations: tuple[DuplicateLocation, ...]
    keep: Path
    tag_count: int
    highlight_count: int
    has_subtitles: bool
    has_translation: bool
    status: ViewingStatus

    @property
    def bitrate(self) -> float | None:
        size = max((location.size for location in self.locations if location.size is not None), default=None)
        return size * 8 / self.duration if size is not None and self.duration > 0 else None


class CodecState(Enum):
    READ = "read"
    FAILED = "failed"
    MISSING = "missing"


@dataclass(frozen=True)
class CodecReading:
    path: Path
    state: CodecState
    codecs: "MediaCodecs | None" = None
    message: str = ""


@dataclass(frozen=True)
class CleanupRequest:
    """사용자가 확인한 정리. 남길 위치와 옮길 위치를 합치면 화면에서 본 그룹의 위치 전부다."""
    video_id: int
    keep: tuple[Path, ...]
    discard: tuple[Path, ...]

    def __post_init__(self):
        if not self.keep:
            raise ValueError("남길 위치를 하나 이상 고르세요.")
        if not self.discard:
            raise ValueError("휴지통으로 옮길 복사본을 하나 이상 고르세요.")
        chosen = [str(path) for path in (*self.keep, *self.discard)]
        if len(set(chosen)) != len(chosen):
            raise ValueError("같은 위치를 두 번 골랐습니다.")


@dataclass(frozen=True)
class CleanupFailure:
    path: Path
    reason: str


@dataclass(frozen=True)
class CleanupResult:
    video_id: int
    moved: tuple[Path, ...]
    failures: tuple[CleanupFailure, ...]
    unrecorded: tuple[CleanupFailure, ...]
    moved_bytes: int


def suggested_keep(locations) -> Path:
    return min(locations, key=lambda location: (-len(location.subtitles), len(str(location.path)),
                                                str(location.path))).path


_DUPLICATED = """SELECT l.video_id FROM locations l JOIN videos v ON v.id = l.video_id
    WHERE v.excluded = 0 GROUP BY l.video_id HAVING COUNT(*) > 1"""


class Duplicates:
    def __init__(self, connect, thumbnails: Path, media, trash: Trash | None, is_playing: Callable[[int], bool]):
        self._connect, self._thumbnails, self._media = connect, thumbnails, media
        self._codecs: dict[Path, tuple[tuple, CodecReading]] = {}
        # ffprobe가 열고 있는 파일은 휴지통으로 옮길 수 없다. 코덱 읽기와 옮기기를 파일 하나씩 번갈아 한다.
        self._file_use = Lock()
        self._trash, self._is_playing = trash, is_playing

    def count(self) -> int:
        with self._connect() as db:
            return db.execute(f"SELECT COUNT(*) FROM ({_DUPLICATED})").fetchone()[0]

    def groups(self, statuses, translated_video_ids) -> tuple[DuplicateGroup, ...]:
        with self._connect() as db:
            db.execute("BEGIN")
            ids = json.dumps([row[0] for row in db.execute(_DUPLICATED)])
            chosen = "IN (SELECT value FROM json_each(?))"
            videos = db.execute(f"""SELECT id, title, duration, format, thumbnail, width, height
                FROM videos WHERE id {chosen}""", (ids,)).fetchall()
            locations = _by_video(db.execute(
                f"SELECT video_id, path, size FROM locations WHERE video_id {chosen} ORDER BY path", (ids,)))
            subtitles = _by_video(db.execute(
                f"SELECT video_id, path FROM external_subtitle_files WHERE video_id {chosen} ORDER BY path", (ids,)))
            tags, highlights, transcripts = (dict(db.execute(
                f"SELECT video_id, COUNT(*) FROM {table} WHERE video_id {chosen} GROUP BY video_id", (ids,)))
                for table in ("video_tags", "highlights", "transcripts"))
            translated = translated_video_ids(transcripts, connection=db)
        groups = []
        for row in videos:
            video_id = row["id"]
            sidecars = [Path(path) for path, in subtitles.get(video_id, ())]
            copies = tuple(DuplicateLocation(path, size, tuple(file for file in sidecars if connects(path, file)))
                           for path, size in ((Path(path), size) for path, size in locations[video_id]))
            groups.append(DuplicateGroup(
                video_id, row["title"], row["duration"], row["format"], self._thumbnails / Path(row["thumbnail"]).name,
                row["width"], row["height"], copies, suggested_keep(copies), tags.get(video_id, 0),
                highlights.get(video_id, 0), video_id in transcripts, video_id in translated,
                statuses.get(video_id, ViewingStatus())))
        return tuple(sorted(groups, key=lambda group: (-_reclaimable(group), group.title, group.video_id)))

    def read_codecs(self, video_id: int, cancellation) -> Iterator[CodecReading]:
        with self._connect() as db:
            paths = [Path(row[0]) for row in db.execute(
                f"SELECT path FROM locations WHERE video_id=? AND video_id IN ({_DUPLICATED}) ORDER BY path", (video_id,))]
        if not paths:
            raise ValueError("복사본이 있는 영상이 아닙니다.")
        return self._read_codecs(paths, cancellation)

    def _read_codecs(self, paths, cancellation) -> Iterator[CodecReading]:
        for path in paths:
            if cancellation.is_set():
                return
            try:
                identity = _identity(path)
            except FileNotFoundError:
                yield CodecReading(path, CodecState.MISSING)
                continue
            except OSError as error:
                yield CodecReading(path, CodecState.FAILED, message=str(error))
                continue
            known = self._codecs.get(path)
            if known is None or known[0] != identity:
                try:
                    with self._file_use:
                        codecs = self._media.read_codecs(path, cancellation=cancellation)
                    if codecs is None:
                        return
                    known = identity, CodecReading(path, CodecState.READ, codecs)
                except RuntimeError as error:
                    known = identity, CodecReading(path, CodecState.FAILED, message=str(error))
                except OSError as error:
                    yield CodecReading(path, CodecState.FAILED, message=str(error))
                    continue
                self._codecs[path] = known
            yield known[1]

    def clean(self, request: CleanupRequest) -> CleanupResult:
        if self._trash is None:
            raise ValueError("휴지통을 쓸 수 없어 복사본을 정리하지 않았습니다.")
        fingerprint = self._fingerprint_of(request)
        if self._is_playing(request.video_id):
            raise ValueError("재생 중인 영상입니다. 재생을 끝낸 뒤 정리하세요.")
        moved, failures, unrecorded, moved_bytes = [], [], [], 0
        for path in request.discard:
            try:
                size = self._check_movable(path, request, fingerprint)
                with self._file_use:
                    self._trash.move(path)
            except (_Refused, OSError) as error:
                failures.append(CleanupFailure(path, str(error)))
                continue
            moved.append(path)
            moved_bytes += size
            try:
                with self._connect() as db:
                    db.execute("DELETE FROM locations WHERE path=?", (str(path),))
                    db.execute("DELETE FROM library_file_checks WHERE path=?", (str(path),))
            except sqlite3.Error as error:
                unrecorded.append(CleanupFailure(path, "휴지통으로 옮겼지만 라이브러리에 기록하지 못했습니다. "
                                                       f"다시 검사하면 맞춰집니다. ({error})"))
        return CleanupResult(request.video_id, tuple(moved), tuple(failures), tuple(unrecorded), moved_bytes)

    def _fingerprint_of(self, request: CleanupRequest) -> str:
        with self._connect() as db:
            db.execute("BEGIN")
            video = db.execute("SELECT fingerprint, excluded FROM videos WHERE id=?", (request.video_id,)).fetchone()
            current = {row[0] for row in db.execute("SELECT path FROM locations WHERE video_id=?", (request.video_id,))}
        if (video is None or video["excluded"]
                or current != {str(path) for path in (*request.keep, *request.discard)}):
            raise ValueError("복사본 목록이 바뀌었습니다. 새로 고친 목록에서 다시 확인한 뒤 정리하세요.")
        return video["fingerprint"]

    def _check_movable(self, path: Path, request: CleanupRequest, fingerprint: str) -> int:
        if self._is_playing(request.video_id):
            raise _Refused("재생을 시작한 영상이라 옮기지 않았습니다. 재생을 끝낸 뒤 다시 정리하세요.")
        identity = _same_content(path, fingerprint)
        if identity[2:] in {_file_id(keep) for keep in request.keep}:
            raise _Refused("남길 위치와 같은 실제 파일이라 옮기지 않았습니다(하드 링크이거나 표기만 다른 같은 경로).")
        for keep in request.keep:
            try:
                _same_content(keep, fingerprint)
                return identity[0]
            except (_Refused, OSError):
                continue
        raise _Refused("남길 위치에 같은 내용의 파일이 없어 옮기지 않았습니다. 다시 검사한 뒤 정리하세요.")


class _Refused(Exception):
    pass


def _same_content(path: Path, fingerprint: str) -> tuple[int, int, int, int]:
    try:
        identity = _identity(path)
        same = _fingerprint(path) == fingerprint and _identity(path) == identity
    except FileNotFoundError as error:
        raise _Refused("파일을 찾을 수 없습니다. 드라이브가 연결됐는지 확인하거나 다시 검사하세요.") from error
    if not same:
        raise _Refused("파일 내용이 바뀌어 옮기지 않았습니다. 다시 검사하세요.")
    return identity


def _file_id(path: Path) -> tuple[int, int] | None:
    try:
        return _identity(path)[2:]
    except OSError:
        return None


def _by_video(rows) -> dict[int, list[tuple]]:
    result = {}
    for video_id, *values in rows:
        result.setdefault(video_id, []).append(tuple(values))
    return result


def _reclaimable(group: DuplicateGroup) -> int:
    return sum(location.size or 0 for location in group.locations if location.path != group.keep)

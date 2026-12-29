"""복사본 찾기와 중복 정리. 같은 영상(내용 지문)의 위치가 둘 이상인 복사본만 다룬다."""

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
    """복사본 하나. subtitles는 이 위치만 남아도 영상에 연결되는 외부 자막 파일이다."""
    path: Path
    size: int | None  # 검사 때 기록한 파일 용량. 기록이 없으면 None이다.
    subtitles: tuple[Path, ...] = ()


@dataclass(frozen=True)
class DuplicateGroup:
    """복사본이 있는 영상 하나와 그 위치 전부(경로순). keep은 처음에 남길 것으로 고른 위치다."""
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
        """평균 비트레이트(bit/s). 용량을 아는 위치가 없거나 길이가 0이면 None이다."""
        size = max((location.size for location in self.locations if location.size is not None), default=None)
        return size * 8 / self.duration if size is not None and self.duration > 0 else None


class CodecState(Enum):
    READ = "read"
    FAILED = "failed"
    MISSING = "missing"


@dataclass(frozen=True)
class CodecReading:
    """복사본 하나의 코덱을 지금 파일에서 읽은 결과. codecs는 읽었을 때만, message는 읽지 못했을 때만 있다."""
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
    """옮긴 위치는 라이브러리에서 뺐고, 실패한 위치는 파일과 라이브러리 모두 그대로다."""
    video_id: int
    moved: tuple[Path, ...]
    failures: tuple[CleanupFailure, ...]
    moved_bytes: int


def suggested_keep(locations) -> Path:
    """처음에 남길 위치: 연결된 외부 자막이 많은 곳, 경로가 짧은 곳, 경로 사전순."""
    return min(locations, key=lambda location: (-len(location.subtitles), len(str(location.path)),
                                                str(location.path))).path


# 제외하지 않은 영상 가운데 위치가 둘 이상인 것. 통계의 복사본 수(LibraryInventory)도 같은 기준이다.
_DUPLICATED = """SELECT l.video_id FROM locations l JOIN videos v ON v.id = l.video_id
    WHERE v.excluded = 0 GROUP BY l.video_id HAVING COUNT(*) > 1"""


class Duplicates:
    def __init__(self, connect, thumbnails: Path, media, trash: Trash | None, is_playing: Callable[[int], bool]):
        self._connect, self._thumbnails, self._media = connect, thumbnails, media
        # 경로 → (파일 크기·수정 시각·식별자, 읽은 결과). 바뀌지 않은 파일을 다시 읽지 않는다.
        self._codecs: dict[Path, tuple[tuple, CodecReading]] = {}
        # ffprobe가 열고 있는 파일은 휴지통으로 옮길 수 없다. 코덱 읽기와 옮기기를 파일 하나씩 번갈아 한다.
        self._file_use = Lock()
        self._trash, self._is_playing = trash, is_playing

    def count(self) -> int:
        with self._connect() as db:
            return db.execute(f"SELECT COUNT(*) FROM ({_DUPLICATED})").fetchone()[0]

    def groups(self, statuses, translated_video_ids) -> tuple[DuplicateGroup, ...]:
        """확보할 수 있는 용량이 큰 그룹부터. DB만 읽고 파일은 건드리지 않는다."""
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
        """그룹의 파일을 경로순으로 하나씩 읽는다. DB는 부를 때 바로 읽고, 파일은 돌려준 반복자를 돌 때 읽는다."""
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
                    # 시간 초과처럼 파일의 성질이 아닌 실패는 기억하지 않아 다음에 다시 읽는다.
                    yield CodecReading(path, CodecState.FAILED, message=str(error))
                    continue
                self._codecs[path] = known
            yield known[1]

    def clean(self, request: CleanupRequest) -> CleanupResult:
        """고른 복사본을 하나씩 휴지통으로 옮기고, 옮긴 위치를 그때마다 라이브러리에서 뺀다.

        검사가 위치를 함께 바꾸지 못하게 부르는 쪽이 라이브러리 잠금을 쥔다. 요청 전체를 받을 수 없으면 아무것도 옮기지 않고
        ValueError를 낸다. 화면이 보낸 것을 믿지 않고 파일마다 옮기기 직전에 다시 확인한다.
        """
        if self._trash is None:
            raise ValueError("휴지통을 쓸 수 없어 복사본을 정리하지 않았습니다.")
        fingerprint = self._fingerprint_of(request)
        if self._is_playing(request.video_id):
            raise ValueError("재생 중인 영상입니다. 재생을 끝낸 뒤 정리하세요.")
        moved, failures, moved_bytes = [], [], 0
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
                failures.append(CleanupFailure(path, "휴지통으로 옮겼지만 라이브러리에 기록하지 못했습니다. "
                                                     f"다시 검사하면 맞춰집니다. ({error})"))
        return CleanupResult(request.video_id, tuple(moved), tuple(failures), moved_bytes)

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
        """옮겨도 되는 복사본인지 지금 파일로 확인하고 용량을 돌려준다. 아니면 까닭을 담은 예외를 낸다."""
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
    """이 복사본을 옮기지 않는 까닭."""


def _same_content(path: Path, fingerprint: str) -> tuple[int, int, int, int]:
    """지금 파일의 내용이 이 지문과 같으면 (크기, 수정 시각, 장치, 파일 번호)를 돌려준다."""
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

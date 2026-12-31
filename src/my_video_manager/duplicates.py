from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
import json
import os
from pathlib import Path
import sqlite3
from threading import Lock
from typing import TYPE_CHECKING, Protocol

from .external_subtitles import longest_video_key, matching_key
from .library import _fingerprint, _identity, thumbnail_path
from .viewing import ViewingStatus

if TYPE_CHECKING:
    from .media import MediaCodecs


class Trash(Protocol):
    def prepare(self, path: Path) -> Callable[[], object]:
        """복구할 수 있는 휴지통으로 옮길 수 있는지 확인하고, 바로 옮기는 함수를 돌려준다.

        옮길 수 없으면 확인할 때든 옮길 때든 파일을 그대로 두고 까닭을 담은 OSError를 낸다."""


@dataclass(frozen=True)
class FileLocation:
    path: Path
    size: int | None


@dataclass(frozen=True)
class DuplicateLocation(FileLocation):
    subtitles_if_kept: tuple[Path, ...] = ()


@dataclass(frozen=True)
class ComparedVideo:
    video_id: int
    title: str
    duration: float
    format: str
    thumbnail: Path | None
    width: int | None
    height: int | None
    locations: tuple[FileLocation, ...]
    tag_count: int
    highlight_count: int
    has_subtitles: bool
    has_translation: bool
    status: ViewingStatus

    @property
    def size(self) -> int | None:
        return max((location.size for location in self.locations if location.size is not None), default=None)

    @property
    def bitrate(self) -> float | None:
        return self.size * 8 / self.duration if self.size is not None and self.duration > 0 else None


@dataclass(frozen=True)
class DuplicateGroup(ComparedVideo):
    locations: tuple[DuplicateLocation, ...]
    keep: Path


class CodecState(Enum):
    READ = "read"
    FAILED = "failed"
    MISSING = "missing"


@dataclass(frozen=True)
class CodecReading:
    video_id: int
    path: Path
    state: CodecState
    codecs: "MediaCodecs | None" = None
    message: str = ""


@dataclass(frozen=True)
class CleanupRequest:
    """사용자가 확인한 정리. 남길 위치와 옮길 위치를 합치면 화면에서 본 그룹의 위치 전부다.

    disconnects는 확인 창이 끊긴다고 알린 외부 자막이다."""
    video_id: int
    keep: tuple[Path, ...]
    discard: tuple[Path, ...]
    disconnects: tuple[Path, ...] = ()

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
    return min(locations, key=lambda location: (-len(location.subtitles_if_kept), len(str(location.path)),
                                                str(location.path))).path


_DUPLICATED = """SELECT l.video_id FROM locations l JOIN videos v ON v.id = l.video_id
    WHERE v.excluded = 0 GROUP BY l.video_id HAVING COUNT(*) > 1"""


@dataclass(frozen=True)
class KeptVideo:
    video_id: int
    paths: tuple[Path, ...]
    fingerprint: str


UncheckedFolders = dict[Path, str]
_CHANGED = "파일 내용이 바뀌어 옮기지 않았습니다. 다시 검사하세요."
_NOT_KEPT = "남길 위치에 같은 내용의 파일이 없어 옮기지 않았습니다. 다시 검사한 뒤 정리하세요."


class Duplicates:
    def __init__(self, connect, thumbnails: Path, media, trash: Trash | None, is_playing: Callable[[int], bool],
                 refresh_subtitles: Callable):
        self._connect, self._thumbnails, self._media = connect, thumbnails, media
        self._codecs: dict[Path, tuple[tuple, CodecReading]] = {}
        # ffprobe가 열고 있는 파일은 휴지통으로 옮길 수 없다.
        self._file_use = Lock()
        self._trash, self._is_playing, self._refresh_subtitles = trash, is_playing, refresh_subtitles

    def count(self) -> int:
        with self._connect() as db:
            return db.execute(f"SELECT COUNT(*) FROM ({_DUPLICATED})").fetchone()[0]

    def groups(self, statuses, translated_video_ids) -> tuple[DuplicateGroup, ...]:
        with self._connect() as db:
            db.execute("BEGIN")
            video_ids = [row[0] for row in db.execute(_DUPLICATED)]
            videos = read_compared_fields(db, video_ids, self._thumbnails, statuses, translated_video_ids)
            locations = _locations(db, json.dumps(video_ids))
        groups = []
        for video in videos:
            copies = locations[video["video_id"]]
            groups.append(DuplicateGroup(**video, locations=copies, keep=suggested_keep(copies)))
        return tuple(sorted(groups, key=lambda group: (-_reclaimable(group), group.title, group.video_id)))

    def read_codecs(self, video_ids: tuple[int, ...], cancellation) -> Iterator[CodecReading]:
        with self._connect() as db:
            files = [(row[0], Path(row[1])) for row in db.execute(
                """SELECT l.video_id, l.path FROM locations l JOIN videos v ON v.id = l.video_id
                    WHERE v.excluded = 0 AND v.id IN (SELECT value FROM json_each(?)) ORDER BY l.video_id, l.path""",
                (json.dumps(video_ids),))]
        if len(files) < 2:
            raise ValueError("비교할 복사본이나 유사 중복이 없는 영상입니다.")
        return self._read_codecs(files, cancellation)

    def _read_codecs(self, files, cancellation) -> Iterator[CodecReading]:
        for video_id, path in files:
            if cancellation.is_set():
                return
            try:
                identity = _identity(path)
            except FileNotFoundError:
                yield CodecReading(video_id, path, CodecState.MISSING)
                continue
            except OSError as error:
                yield CodecReading(video_id, path, CodecState.FAILED, message=str(error))
                continue
            known = self._codecs.get(path)
            if known is None or known[0] != identity:
                try:
                    with self._file_use:
                        codecs = self._media.read_codecs(path, cancellation=cancellation)
                    if codecs is None:
                        return
                    known = identity, CodecReading(video_id, path, CodecState.READ, codecs)
                except RuntimeError as error:
                    known = identity, CodecReading(video_id, path, CodecState.FAILED, message=str(error))
                except OSError as error:
                    yield CodecReading(video_id, path, CodecState.FAILED, message=str(error))
                    continue
                self._codecs[path] = known
            yield known[1]

    @property
    def file_use(self) -> Lock:
        return self._file_use

    def refuse_without_trash(self) -> None:
        if self._trash is None:
            raise ValueError("휴지통을 쓸 수 없어 복사본을 정리하지 않았습니다.")

    def any_playing(self, video_ids: Iterable[int]) -> bool:
        return any(map(self._is_playing, video_ids))

    def refuse_playing(self, video_ids: Iterable[int]) -> None:
        if self.any_playing(video_ids):
            raise ValueError("재생 중인 영상입니다. 재생을 끝낸 뒤 정리하세요.")

    def clean(self, request: CleanupRequest) -> CleanupResult:
        self.refuse_without_trash()
        self._current_group(request)
        self.refuse_playing((request.video_id,))
        with self._file_use:
            unchecked = self.refresh_subtitles(request.video_id)
            fingerprint, locations = self._current_group(request)
            if _disconnected_subtitles(locations, request.keep) != set(request.disconnects):
                raise ValueError("끊길 자막이 확인한 것과 달라 옮기지 않았습니다. 새로 고친 목록에서 다시 확인한 뒤 정리하세요.")
            return self.move_all(request.video_id, request.discard, fingerprint,
                                 KeptVideo(request.video_id, request.keep, fingerprint), unchecked, (request.video_id,))

    def refresh_subtitles(self, video_id: int) -> UncheckedFolders:
        with self._connect() as db:
            paths = db.execute("""SELECT path FROM locations WHERE video_id=:id
                UNION SELECT path FROM external_subtitle_files WHERE video_id=:id""", {"id": video_id}).fetchall()
        folders = {Path(path).parent for path, in paths}
        unchecked = {folder: reason for folder in folders if (reason := _folder_problem(folder))}
        warnings = self._refresh_subtitles({video_id}, preserved_folders=tuple(unchecked))
        return unchecked | {path: message for path, message in warnings if path in folders}

    def kept_problem(self, kept: KeptVideo) -> str | None:
        if self._is_playing(kept.video_id):
            return "남길 영상이 재생 중이라 옮기지 않았습니다. 재생을 끝낸 뒤 다시 정리하세요."
        try:
            _present_identities(kept.paths)
            with _open_same_content(kept.paths, kept.fingerprint):
                return None
        except _Refused as error:
            return str(error)

    def move_all(self, video_id: int, paths: tuple[Path, ...], fingerprint: str, kept: KeptVideo,
                 unchecked: UncheckedFolders, not_playing: tuple[int, ...],
                 before_first_move: Callable[[], None] = lambda: None) -> CleanupResult:
        moved, failures, unrecorded, moved_bytes = [], [], [], 0
        for path in paths:
            try:
                for folder, reason in unchecked.items():
                    if path.is_relative_to(folder):
                        raise _Refused(f"외부 자막을 확인하지 못해 옮기지 않았습니다({folder}). {reason}")
                size = self._move(path, fingerprint, kept, not_playing, (lambda: None) if moved else before_first_move)
            except FileNotFoundError:
                failures.append(CleanupFailure(path, "파일을 찾을 수 없습니다. 드라이브가 연결됐는지 확인하거나 다시 검사하세요."))
                continue
            except (_Refused, OSError) as error:
                failures.append(CleanupFailure(path, str(error)))
                continue
            moved.append(path)
            moved_bytes += size
            try:
                with self._connect() as db:
                    forget_locations(db, (path,))
            except sqlite3.Error as error:
                unrecorded.append(CleanupFailure(path, "휴지통으로 옮겼지만 라이브러리에 기록하지 못했습니다. "
                                                       f"다시 검사하면 맞춰집니다. ({error})"))
        return CleanupResult(video_id, tuple(moved), tuple(failures), tuple(unrecorded), moved_bytes)

    def _current_group(self, request: CleanupRequest) -> tuple[str, tuple[DuplicateLocation, ...]]:
        with self._connect() as db:
            db.execute("BEGIN")
            video = db.execute("SELECT fingerprint, excluded FROM videos WHERE id=?", (request.video_id,)).fetchone()
            current = _locations(db, json.dumps([request.video_id])).get(request.video_id, ())
        if (video is None or video["excluded"]
                or {str(location.path) for location in current} != {str(path) for path in (*request.keep, *request.discard)}):
            raise ValueError("복사본 목록이 바뀌었습니다. 새로 고친 목록에서 다시 확인한 뒤 정리하세요.")
        return video["fingerprint"], current

    def _move(self, path: Path, fingerprint: str, kept: KeptVideo, not_playing: tuple[int, ...],
              before_move: Callable[[], None]) -> int:
        copy = _identity_in_place(path)
        if _fingerprint(path) != fingerprint:
            raise _Refused(_CHANGED)
        with _open_same_content(kept.paths, kept.fingerprint) as (keep, identity):
            move = self._trash.prepare(path)
            present = _present_identities(kept.paths)
            if _present_identities((keep,)).get(keep) != identity:
                raise _Refused(_NOT_KEPT)
            if _identity_in_place(path) != copy:
                raise _Refused(_CHANGED)
            if copy[2:] in {other[2:] for other in present.values()}:
                raise _Refused("남길 위치와 같은 실제 파일이라 옮기지 않았습니다(하드 링크이거나 표기만 다른 같은 경로).")
            before_move()
            if self.any_playing(not_playing):
                raise _Refused("재생을 시작한 영상이라 옮기지 않았습니다. 재생을 끝낸 뒤 다시 정리하세요.")
            move()
        return copy[0]


class _Refused(Exception):
    pass


class _Relinked(_Refused):
    pass


def forget_locations(db, paths: Iterable[Path]) -> None:
    for path in paths:
        db.execute("DELETE FROM locations WHERE path=?", (str(path),))
        db.execute("DELETE FROM library_file_checks WHERE path=?", (str(path),))


def _present_identities(keep: tuple[Path, ...]) -> dict[Path, tuple[int, int, int, int]]:
    present = {}
    for path in keep:
        try:
            present[path] = _identity_in_place(path)
        except FileNotFoundError:
            continue
        except (_Relinked, OSError) as error:
            raise _Refused(f"남길 위치를 쓸 수 없습니다({path}). {error}") from error
    return present


@contextmanager
def _open_same_content(paths: Iterable[Path], fingerprint: str) -> Iterator[tuple[Path, tuple[int, int, int, int]]]:
    """Windows는 열린 파일과 그 상위 폴더를 지우거나 옮기지 못한다."""
    for path in paths:
        identity = _present_identities((path,)).get(path)
        if identity is None:
            continue
        try:
            file = path.open("rb")
        except OSError:
            continue
        with file:
            try:
                same = _fingerprint(path) == fingerprint
            except OSError:
                continue
            if same:
                yield path, identity
                return
    raise _Refused(_NOT_KEPT)


def _identity_in_place(path: Path) -> tuple[int, int, int, int]:
    _check_in_place(path)
    return _identity(path)


def _folder_problem(folder: Path) -> str | None:
    try:
        _check_in_place(folder)
        if folder.is_dir():
            return None
    except FileNotFoundError:
        pass
    except (_Relinked, OSError) as error:
        return str(error)
    return "폴더를 찾을 수 없습니다. 드라이브가 연결됐는지 확인하거나 다시 검사하세요."


def _check_in_place(path: Path) -> None:
    missing = None
    try:
        real = os.path.realpath(path, strict=True)
    except FileNotFoundError as error:
        missing, real = error, os.path.realpath(path)
    except OSError as error:
        raise _Relinked(f"실제 위치를 확인하지 못해 옮기지 않았습니다. ({error})") from error
    if os.path.normcase(real) != os.path.normcase(path):
        raise _Relinked("폴더나 파일이 다른 곳으로 연결돼(정션·심볼릭 링크) 옮기지 않았습니다. 연결을 확인한 뒤 다시 정리하세요.")
    if missing is not None:
        raise missing


def _disconnected_subtitles(locations: tuple[DuplicateLocation, ...], keep: tuple[Path, ...]) -> set[Path]:
    connected = {file for location in locations for file in location.subtitles_if_kept}
    return connected - {file for location in locations if location.path in keep for file in location.subtitles_if_kept}


def read_compared_fields(db, video_ids: Collection[int], thumbnails: Path, statuses, translated_video_ids) -> list[dict]:
    ids = json.dumps(video_ids)
    chosen = "IN (SELECT value FROM json_each(?))"
    videos = db.execute(f"""SELECT id, title, duration, format, thumbnail, width, height
        FROM videos WHERE id {chosen}""", (ids,)).fetchall()
    tags, highlights, transcripts = (dict(db.execute(
        f"SELECT video_id, COUNT(*) FROM {table} WHERE video_id {chosen} GROUP BY video_id", (ids,)))
        for table in ("video_tags", "highlights", "transcripts"))
    translated = translated_video_ids(transcripts, connection=db)
    return [dict(video_id=row["id"], title=row["title"], duration=row["duration"], format=row["format"],
                 thumbnail=thumbnail_path(thumbnails, row["thumbnail"]), width=row["width"], height=row["height"],
                 tag_count=tags.get(row["id"], 0), highlight_count=highlights.get(row["id"], 0),
                 has_subtitles=row["id"] in transcripts, has_translation=row["id"] in translated,
                 status=statuses.get(row["id"], ViewingStatus())) for row in videos]


def _locations(db, ids: str) -> dict[int, tuple[DuplicateLocation, ...]]:
    chosen = "IN (SELECT value FROM json_each(?))"
    locations = _by_video(db.execute(
        f"SELECT video_id, path, size FROM locations WHERE video_id {chosen} ORDER BY path", (ids,)))
    subtitles = _by_video(db.execute(
        f"SELECT video_id, path FROM external_subtitle_files WHERE video_id {chosen} ORDER BY path", (ids,)))
    files = {video_id: [(file.parent, matching_key(file), file) for file in (Path(path) for path, in rows)]
             for video_id, rows in subtitles.items()}
    video_keys = _video_keys(db, {folder for group in files.values() for folder, _, _ in group})

    def subtitles_if_only_kept(video_id, path):
        own, videos = matching_key(path), video_keys.get(path.parent, {})

        def would_remain(key):
            return key == own or not videos.get(key, set()) <= {video_id}
        return tuple(file for folder, key, file in files.get(video_id, ())
                     if folder == path.parent and longest_video_key(key, would_remain) == own)

    return {video_id: tuple(DuplicateLocation(path, size, subtitles_if_only_kept(video_id, path))
                            for path, size in ((Path(path), size) for path, size in rows))
            for video_id, rows in locations.items()}


def subtitles_left_without(db, kept: int, discarded: Collection[int]) -> tuple[Path, ...]:
    files = [Path(path) for path, in db.execute("""SELECT DISTINCT path FROM external_subtitle_files
        WHERE video_id IN (SELECT value FROM json_each(?)) ORDER BY path""", (json.dumps(list(discarded)),))]
    video_keys = _video_keys(db, {file.parent for file in files})
    gone = set(discarded)

    def taken_over(file):
        videos = video_keys[file.parent]
        key = longest_video_key(matching_key(file), lambda key: not videos.get(key, set()) <= gone)
        return key is not None and kept in videos[key]
    return tuple(file for file in files if not taken_over(file))


def _video_keys(db, folders: set[Path]) -> dict[Path, dict[str, set[int]]]:
    keys = {folder: defaultdict(set) for folder in folders}
    known = {}
    for video_id, path in db.execute("SELECT video_id, path FROM locations") if folders else ():
        folder, name = os.path.split(path)
        if folder not in known:
            known[folder] = keys.get(Path(folder))
        if known[folder] is not None:
            known[folder][matching_key(Path(name))].add(video_id)
    return keys


def _by_video(rows) -> dict[int, list[tuple]]:
    result = {}
    for video_id, *values in rows:
        result.setdefault(video_id, []).append(tuple(values))
    return result


def _reclaimable(group: DuplicateGroup) -> int:
    return sum(location.size or 0 for location in group.locations if location.path != group.keep)

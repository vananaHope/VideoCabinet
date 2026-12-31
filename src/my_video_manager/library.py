"""내용 지문으로 영상을 식별하고 위치와 제외 상태를 보존한다."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import logging
import math
import os
from pathlib import Path
import stat
from threading import Lock, RLock
from typing import Protocol

from .external_subtitles import ExternalSubtitles


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    format: str
    width: int | None = None
    height: int | None = None
    # 파일의 장(챕터): (제목, 시작, 끝) 초. None이면 장을 읽지 않은 정보다(해상도만 읽기 등). 영상 정보의 같음 비교에는
    # 넣지 않는다(장은 구간 알아보기에만 쓴다).
    chapters: tuple[tuple[str, float, float], ...] | None = field(default=(), compare=False)


class MediaReader(Protocol):
    def read(self, path: Path) -> MediaInfo | None: ...
    def capture(self, path: Path, destination: Path, seconds: float) -> None: ...


@dataclass(frozen=True)
class Location:
    path: Path
    # 수정 시각은 위치의 정체성이 아니라 계산에 쓰는 곁정보이므로 비교에서 뺀다.
    mtime_ns: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class WatchedFolder:
    path: Path


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# 파일 수정 시각을 로컬 날짜로 바꿀 수 있는 범위. Windows의 로컬 시각 변환은
# 1970년 이전과 3000년 이후에서 OSError를 내고, NTFS는 1601년부터의 시각을
# 허용하므로 실제로 범위 밖 값이 생길 수 있다. 그 밖의 값은 수정 시각을
# 모르는 것으로 본다(mtime을 기록하지 않은 위치 행과 같다). 아래쪽은 서쪽
# 시간대에서도 1970년으로 남도록 하루를 둔다.
_MODIFIED_MIN_NS = 86_400 * 1_000_000_000
_MODIFIED_MAX_NS = int((datetime(3000, 1, 1, tzinfo=timezone.utc) - _EPOCH).total_seconds()) * 1_000_000_000


@dataclass(frozen=True)
class Video:
    id: int
    title: str
    fingerprint: str
    duration: float
    format: str
    thumbnail: Path | None
    registered_at: datetime
    locations: tuple[Location, ...]
    excluded: bool = False
    width: int | None = None
    height: int | None = None

    @property
    def missing(self) -> bool:
        return not self.locations

    @property
    def modified_at(self) -> datetime | None:
        """위치들의 파일 수정 시각 가운데 가장 이른 값. 파일 없음이거나 수정 시각을 모르면 없다.

        로컬 날짜로 바꿀 수 없는 범위의 값은 기록되지 않은 값(NULL)처럼 계산에서 뺀다.
        """
        known = [location.mtime_ns for location in self.locations
                 if location.mtime_ns is not None and _MODIFIED_MIN_NS <= location.mtime_ns <= _MODIFIED_MAX_NS]
        if not known:
            return None
        seconds, nanoseconds = divmod(min(known), 1_000_000_000)
        return _EPOCH + timedelta(seconds=seconds, microseconds=nanoseconds // 1000)


class ScanIssueKind(Enum):
    """검사 안내의 종류. 안내 위계로는 실패가 오류, 외부 자막이 경고, 알림이 정보다."""
    FAILURE = 'failure'  # 영상 검사 실패(폴더·파일 접근 오류 등)
    SUBTITLE = 'subtitle'  # 외부 자막 읽기 경고. 영상 등록에는 영향이 없다.
    NOTE = 'note'  # 건너뜀·다시 찾음처럼 확인만 하면 되는 알림


@dataclass(frozen=True)
class ScanIssue:
    path: Path
    message: str
    # 실패한 경로는 다음 검사에서 다시 읽는다. 외부 자막 경고도 그 판단에 쓰므로 종류와 따로 둔다.
    failed: bool = True
    subtitle: bool = False

    @property
    def kind(self) -> ScanIssueKind:
        if self.subtitle:
            return ScanIssueKind.SUBTITLE
        return ScanIssueKind.FAILURE if self.failed else ScanIssueKind.NOTE


@dataclass(frozen=True)
class ScanResult:
    added: int
    issues: tuple[ScanIssue, ...]
    reconnected: bool = False


def thumbnail_path(directory: Path, stored: str) -> Path | None:
    name = Path(stored).name if stored else ""
    return directory / name if name else None


def _fingerprint(path: Path) -> str:
    # ADR-0002: 크기 + 앞/중앙/뒤 최대 64 KiB씩. 기존 v1 지문과 호환한다.
    sample_size = 64 * 1024
    with path.open("rb") as source:
        size = path.stat().st_size
        digest = hashlib.sha256(str(size).encode("ascii"))
        for offset in (0, max(0, (size - sample_size) // 2), max(0, size - sample_size)):
            source.seek(offset)
            digest.update(source.read(sample_size))
    return f"v1:{size}:{digest.hexdigest()}"


def _read_media(media, path: Path) -> tuple[MediaInfo | None, str | None]:
    """영상 정보와 지문을 읽는다. GIF는 영상이 아니므로 지문도 계산하지 않는다."""
    info = media.read(path)
    if info is not None and "gif" in info.format.lower().split(","):
        info = None
    return info, (_fingerprint(path) if info is not None else None)


def _disconnected(directory: Path, watched_roots) -> bool:
    """directory를 담는 감시 폴더가 모두 없으면 끊긴 것으로 본다. 남은 감시 폴더가 있으면 삭제다."""
    roots = [root for root in watched_roots if directory.is_relative_to(root)]
    return bool(roots) and not any(root.is_dir() for root in roots)


def _signature(path: Path) -> tuple[int, int]:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError(f"파일이 아닙니다: {path}")
    return info.st_size, info.st_mtime_ns


def _identity(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError(f"파일이 아닙니다: {path}")
    return info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino


LIBRARY_DB_VERSION = 21


def migrate_library(db, *, before_upgrade=None) -> None:
    """기존 기록을 보존하며 라이브러리를 현재 버전으로 이전한다."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > LIBRARY_DB_VERSION:
        raise ValueError("더 최신 버전에서 만든 라이브러리입니다. 프로그램을 업데이트하세요.")
    if version == LIBRARY_DB_VERSION:
        return
    if version < LIBRARY_DB_VERSION:
        from .backup import backup_before_migration
        (before_upgrade or backup_before_migration)(db, LIBRARY_DB_VERSION)
    # 부모 대기열을 재구성할 때 검수 구간의 ON DELETE CASCADE가 실행되지 않게 한다.
    # PRAGMA는 트랜잭션 밖에서만 바뀌므로 이 함수가 이전 전체의 commit/rollback을 맡는다.
    foreign_keys = db.execute("PRAGMA foreign_keys").fetchone()[0]
    db.execute("PRAGMA foreign_keys = OFF")
    try:
        db.execute("BEGIN IMMEDIATE")
        if version == 0:
            db.execute("CREATE TABLE IF NOT EXISTS watched_folders (path TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL, duration REAL NOT NULL, format TEXT NOT NULL,
                thumbnail TEXT NOT NULL, registered_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS locations (
                path TEXT PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES videos(id))""")
        if version < 2:
            db.execute("ALTER TABLE videos ADD COLUMN excluded INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE locations ADD COLUMN size INTEGER")
            db.execute("ALTER TABLE locations ADD COLUMN mtime_ns INTEGER")
            db.execute("""CREATE TABLE library_file_checks (
                path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                duration REAL, fingerprint TEXT)""")
            db.execute("UPDATE videos SET excluded=1 WHERE ',' || lower(format) || ',' LIKE '%,gif,%'")
            db.execute("PRAGMA user_version = 2")
        if version < 3:
            db.execute("ALTER TABLE videos ADD COLUMN width INTEGER")
            db.execute("ALTER TABLE videos ADD COLUMN height INTEGER")
            # 0=미처리, 1=확인, 2=파일 없음/실패(명시적 검사 때 재시도).
            db.execute("ALTER TABLE videos ADD COLUMN resolution_checked INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE INDEX videos_resolution_pending ON videos(id) WHERE resolution_checked=0")
            db.execute("PRAGMA user_version = 3")
        if version < 4:
            db.execute("""CREATE TABLE translation_glossary (
                queue_id TEXT NOT NULL REFERENCES translation_queue(id) ON DELETE CASCADE,
                source TEXT NOT NULL, target TEXT NOT NULL, ordinal INTEGER NOT NULL,
                PRIMARY KEY(queue_id, source))""")
            db.execute("PRAGMA user_version = 4")
        if version < 5:
            # 자막 모듈을 아직 시작하지 않은 라이브러리에는 이 테이블이 없다.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transcripts'").fetchone():
                # 이전 릴리스의 모델은 역사적 사실이므로 현재 어댑터 상수를 쓰지 않는다.
                # 기본값은 기존 행을 채우기 위한 것이며, 새 저장은 항상 모델을 명시한다.
                db.execute("ALTER TABLE transcripts ADD COLUMN model TEXT NOT NULL DEFAULT 'large-v3'")
            db.execute("PRAGMA user_version = 5")
        if version < 6:
            # id를 보존해야 검수 구간 요청의 FK와 재시도 대상이 그대로 이어진다.
            tables = (
                ("subtitle_queue", """id INTEGER PRIMARY KEY AUTOINCREMENT,
                    video_id INTEGER NOT NULL REFERENCES videos(id),
                    spoken_language TEXT, requested_at TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', error TEXT,
                    kind TEXT NOT NULL DEFAULT 'transcription', UNIQUE(video_id, kind)""",
                 "id, video_id, spoken_language, requested_at, state, error"),
                ("subtitle_queue_order", """sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                    automatic INTEGER NOT NULL, promoted INTEGER NOT NULL DEFAULT 0,
                    kind TEXT NOT NULL DEFAULT 'transcription', UNIQUE(video_id, kind)""",
                 "sequence, video_id, automatic, promoted"),
                ("subtitle_queue_hidden", """video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL DEFAULT 'transcription', PRIMARY KEY(video_id, kind)""", "video_id"),
            )
            for table, schema, columns in tables:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    continue  # 모듈이 시작할 때 최신 구조로 만든다.
                sequence = (db.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
                            if table != "subtitle_queue_hidden" else None)
                db.execute(f"CREATE TABLE {table}_v6 ({schema})")
                db.execute(f"INSERT INTO {table}_v6 ({columns}) SELECT {columns} FROM {table}")
                db.execute(f"DROP TABLE {table}")
                db.execute(f"ALTER TABLE {table}_v6 RENAME TO {table}")
                if sequence:
                    # 지워진 요청의 id도 재사용하지 않는다(늦게 끝난 작업의 결과 보호).
                    db.execute("UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name=?", (sequence[0], table))
            db.execute("PRAGMA user_version = 6")
        if version < 7:
            from .translation_schema import migrate_translation_sources
            migrate_translation_sources(db)
            db.execute("PRAGMA user_version = 7")
        if version < 8:
            # 화면 자막 영역·세대·줄. 이 버전부터 자막 대기열에 화면 자막 작업(읽는 중 상태)이 들어오므로
            # 이를 모르는 이전 버전이 이 라이브러리를 열지 않게 버전을 올린다.
            from .onscreen_subtitles import create_onscreen_tables
            create_onscreen_tables(db)
            db.execute("PRAGMA user_version = 8")
        if version < 9:
            from .translation_schema import migrate_onscreen_translation
            migrate_onscreen_translation(db)
            db.execute("PRAGMA user_version = 9")
        if version < 10:
            from .onscreen_subtitles import migrate_onscreen_review
            migrate_onscreen_review(db)
            db.execute("PRAGMA user_version = 10")
        if version < 11:
            # 시리즈 영역과 화면 자막 영역의 출처. 기존 영역은 모두 직접 정함이다.
            from .onscreen_series import migrate_onscreen_series
            migrate_onscreen_series(db)
            db.execute("PRAGMA user_version = 11")
        if version < 12:
            # 검수 전 원어 자막 원문(분석용). 기존 라이브러리에는 기록이 없다.
            from .transcript_originals import migrate_transcript_originals
            migrate_transcript_originals(db)
            db.execute("PRAGMA user_version = 12")
        if version < 13:
            # 화면 자막 영역 다시 읽기 요청. 기존 구간 요청은 모두 구간 다시 생성이다.
            from .onscreen_subtitles import migrate_onscreen_reread
            migrate_onscreen_reread(db)
            db.execute("PRAGMA user_version = 13")
        if version < 14:
            # 화별 오프닝·엔딩 구간. 기존 영상에는 구간이 없다.
            from .segments import migrate_segments
            migrate_segments(db)
            db.execute("PRAGMA user_version = 14")
        if version < 15:
            # 시리즈 구간과 화의 "이 화에는 없음". 기존 화의 구간은 모두 직접 정함이다.
            from .segments import migrate_series_segments
            migrate_series_segments(db)
            db.execute("PRAGMA user_version = 15")
        if version < 16:
            # 시청의 건너뛴 구간(오프닝·엔딩 건너뛰기). 기존 시청은 건너뛴 구간이 없다. 시청 표는 ViewingStore가
            # 이전 단계 밖에서 만들므로(처음 만들 때 이 열을 넣는다) 이미 있는 표에만 열을 더한다.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='viewings'").fetchone():
                db.execute("ALTER TABLE viewings ADD COLUMN skipped TEXT NOT NULL DEFAULT '[]'")
            db.execute("PRAGMA user_version = 16")
        if version < 17:
            # 오프닝·엔딩 자동 건너뛰기 설정(시리즈마다, 시리즈 밖 영상은 영상마다). 기존 라이브러리는 모두 꺼짐이다.
            from .segments import migrate_segment_auto_skip
            migrate_segment_auto_skip(db)
            db.execute("PRAGMA user_version = 17")
        if version < 18:
            # 파일 장(챕터)에서 알아본 오프닝·엔딩. 기존 영상은 읽지 않은 상태라 다음 검사 때 읽는다.
            from .segments import migrate_chapter_segments
            migrate_chapter_segments(db)
            db.execute("PRAGMA user_version = 18")
        if version < 19:
            # 화면 자막 읽기의 체크포인트. 기존 라이브러리에는 없어 대기 중이던 읽기는 처음부터 읽는다.
            from .onscreen_checkpoint import migrate_onscreen_checkpoints
            migrate_onscreen_checkpoints(db)
            db.execute("PRAGMA user_version = 19")
        if version < 20:
            # OpenCode Go 번역 방식과 번역 이어받기를 없앴다. 줄별 번역 방식의 과거 기록은 남긴다.
            from .translation_schema import remove_opencode_go
            remove_opencode_go(db)
            db.execute("PRAGMA user_version = 20")
        if version < 21:
            from .near_duplicates import migrate_dismissed_pairs
            migrate_dismissed_pairs(db)
            db.execute("PRAGMA user_version = 21")
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.execute(f"PRAGMA foreign_keys = {foreign_keys}")



class _BuiltVideos:
    """목록 조회가 만든 Video를 다시 쓴다(#496).

    조회마다 영상과 위치 행은 다시 읽는다. 그래서 다른 연결이나 다른 프로세스가 바꾼 것도 다음 조회에 보인다.
    읽은 값이 지난번과 같은 영상은 이미 만든 Video를 그대로 돌려주고, 달라진 영상만 새로 만든다.
    경로 문자열을 pathlib로 푸는 비용이 목록 갱신의 대부분이었으므로 위치도 같은 방식으로 다시 쓴다.
    """
    COLUMNS = "id, title, fingerprint, duration, format, thumbnail, registered_at, excluded, width, height"

    def __init__(self, thumbnails: Path):
        self._thumbnails = thumbnails
        self._lock = Lock()
        # 영상 ID → (영상 행, 위치 행들, Video). 조회에 나오지 않은 영상은 다음 조회에서 빠진다.
        self._videos: dict[int, tuple[tuple, tuple, Video]] = {}
        self._locations: dict[tuple, Location] = {}

    def build(self, video_rows, location_rows) -> tuple[Video, ...]:
        """video_rows는 COLUMNS 순서, location_rows는 (video_id, path, mtime_ns)이며 경로 순이다."""
        located: dict[int, list[tuple]] = {}
        for video_id, path, mtime_ns in location_rows:
            located.setdefault(video_id, []).append((path, mtime_ns))
        with self._lock:
            known, known_locations = self._videos, self._locations
            videos, locations, result = {}, {}, []
            for row in video_rows:
                row = tuple(row)
                video_id = row[0]
                places = tuple(located.get(video_id, ()))
                built = known.get(video_id)
                if built is None or built[0] != row or built[1] != places:
                    own = []
                    for place in places:
                        location = known_locations.get(place)
                        own.append(Location(Path(place[0]), place[1]) if location is None else location)
                    built = (row, places, Video(
                        video_id, row[1], row[2], row[3], row[4], thumbnail_path(self._thumbnails, row[5]),
                        datetime.fromisoformat(row[6]), tuple(own), bool(row[7]), row[8], row[9]))
                videos[video_id] = built
                for place, location in zip(places, built[2].locations):
                    locations[place] = location
                result.append(built[2])
            self._videos, self._locations = videos, locations
        return tuple(result)


class Library:
    def __init__(self, connect, media, clock, thumbnails, settings, *, on_registered=None):
        self._connect, self._media, self._clock = connect, media, clock
        self._thumbnails = thumbnails
        self._settings = settings
        self._on_registered = on_registered or (lambda video_id: None)
        # 검사와 화면에서 하는 위치/제외 변경의 순서를 보장한다.
        self._lock = RLock()
        # 목록(제외 아님)과 제외 목록은 따로 읽으므로 만든 Video도 따로 둔다.
        self._built = {False: _BuiltVideos(thumbnails), True: _BuiltVideos(thumbnails)}
        with connect() as db:
            migrate_library(db)
            db.execute("CREATE INDEX IF NOT EXISTS locations_video_id ON locations(video_id)")
        self.external_subtitles = ExternalSubtitles(connect, settings)

    def location_lock(self) -> RLock:
        return self._lock

    def add_watched_folder(self, path: Path) -> WatchedFolder:
        path = Path(path).resolve()
        if not path.is_dir():
            raise ValueError(f"폴더가 아닙니다: {path}")
        with self._lock, self._connect() as db:
            db.execute("INSERT OR IGNORE INTO watched_folders VALUES (?)", (str(path),))
        return WatchedFolder(path)

    def watched_folders(self) -> tuple[WatchedFolder, ...]:
        with self._connect() as db:
            return tuple(WatchedFolder(Path(row[0])) for row in db.execute("SELECT path FROM watched_folders ORDER BY path"))

    def remove_watched_folder(self, path: Path) -> None:
        path = Path(path).resolve()
        with self._lock, self._connect() as db:
            if not db.execute("DELETE FROM watched_folders WHERE path=?", (str(path),)).rowcount:
                raise ValueError("감시 폴더를 찾을 수 없습니다.")
            # 해제한 폴더 아래의 위치를 모두 해제한다. 실제 파일과 영상 기록은 남긴다.
            paths = [row[0] for row in db.execute("SELECT path FROM locations")
                     if Path(row[0]).is_relative_to(path)]
            db.executemany("DELETE FROM locations WHERE path=?", ((p,) for p in paths))

    @property
    def minimum_duration(self) -> float:
        return self._settings.get("library.min_duration_seconds", 60.0)

    def set_minimum_duration(self, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("최소 길이는 0 이상의 유한한 초 단위 값이어야 합니다.")
        with self._lock:
            self._settings.set("library.min_duration_seconds", float(seconds))

    def rename_video(self, video_id: int, title: str) -> None:
        title = title.strip()
        if not title:
            raise ValueError("영상 제목을 입력하세요.")
        with self._lock, self._connect() as db:
            if not db.execute("UPDATE videos SET title=? WHERE id=?", (title, video_id)).rowcount:
                raise ValueError("영상을 찾을 수 없습니다.")

    def set_excluded(self, video_id: int, excluded: bool) -> None:
        with self._lock, self._connect() as db:
            if not db.execute("UPDATE videos SET excluded=? WHERE id=?", (excluded, video_id)).rowcount:
                raise ValueError("영상을 찾을 수 없습니다.")

    def fingerprints(self) -> set[str]:
        """등록한 모든 영상의 지문(파일 없음·제외 포함). 한 번의 조회로 읽어, 읽는 사이 제외를 되돌린 영상도 빠지지 않는다."""
        with self._connect() as db:
            return {row[0] for row in db.execute("SELECT fingerprint FROM videos")}

    def videos(self, *, excluded: bool = False) -> tuple[Video, ...]:
        """제목 순 영상 목록. 지난 조회와 값이 같은 영상은 같은 Video 객체를 돌려준다."""
        with self._connect() as db:
            db.execute("BEGIN")
            location_rows = db.execute("SELECT video_id, path, mtime_ns FROM locations ORDER BY path").fetchall()
            video_rows = db.execute(f"SELECT {_BuiltVideos.COLUMNS} FROM videos WHERE excluded=? ORDER BY title, id",
                                    (excluded,)).fetchall()
        return self._built[bool(excluded)].build(video_rows, location_rows)

    def _forget_location(self, path: Path) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM locations WHERE path=?", (str(path),))

    @staticmethod
    def _not_added(path: Path, message: str) -> ScanResult:
        return ScanResult(0, (ScanIssue(path, message, failed=False),))

    def _already_registered(self, path: Path, excluded: bool, *, reconnected=False) -> ScanResult:
        if excluded:
            return self._not_added(path, "제외 목록에 있는 영상입니다. 제외 목록에서 되돌려 주세요.")
        if reconnected:
            return ScanResult(0, (ScanIssue(path, "파일 없음이던 영상을 다시 찾았습니다.", failed=False),),
                              reconnected=True)
        return self._not_added(path, "이미 등록된 영상입니다.")

    def _thumbnail_path(self, fingerprint: str) -> Path:
        from .thumbnails import THUMBNAIL_SUFFIX
        return self._thumbnails / (fingerprint.split(":")[-1] + THUMBNAIL_SUFFIX)

    def _register(self, path: Path, *, on_registered=None, missing_at_start=None,
                  signature=None, minimum=None, prefetch=None) -> ScanResult:
        from .scan_prefetch import ScanPrefetch
        prefetch = ScanPrefetch(self._media, self._thumbnail_path, workers=1) if prefetch is None else prefetch
        signature = _signature(path) if signature is None else signature
        minimum = self.minimum_duration if minimum is None else minimum
        with self._connect() as db:
            old = db.execute("""SELECT l.video_id, l.size, l.mtime_ns, v.excluded FROM locations l
                JOIN videos v ON v.id=l.video_id WHERE l.path=?""", (str(path),)).fetchone()
            if old and (old["size"], old["mtime_ns"]) == signature:
                return self._already_registered(path, old["excluded"])
            check = db.execute("SELECT * FROM library_file_checks WHERE path=?", (str(path),)).fetchone()
            if check and (check["size"], check["mtime_ns"]) == signature:
                if check["duration"] is None:
                    return self._not_added(path, "영상이 아닙니다(GIF 포함).")
                known = db.execute("SELECT id, excluded FROM videos WHERE fingerprint=?", (check["fingerprint"],)).fetchone()
                if known:
                    was_missing = not db.execute("SELECT 1 FROM locations WHERE video_id=?", (known[0],)).fetchone()
                    db.execute("INSERT OR REPLACE INTO locations(path, video_id, size, mtime_ns) VALUES (?, ?, ?, ?)",
                               (str(path), known[0], *signature))
                    db.execute("DELETE FROM library_file_checks WHERE path=?", (str(path),))
                    return self._already_registered(path, known["excluded"], reconnected=was_missing
                                                    and (missing_at_start is None or known[0] in missing_at_start))
                if check["duration"] < minimum:
                    return self._not_added(path, f"최소 길이({minimum:g}초) 미만입니다.")
            legacy_gifs = {row["fingerprint"]: row for row in db.execute(
                """SELECT id, fingerprint, excluded FROM videos
                   WHERE ',' || lower(format) || ',' LIKE '%,gif,%' AND fingerprint LIKE ?""",
                (f"v1:{signature[0]}:%",))}
        # 다른 내용으로 교체된 위치는 읽기/캡처 실패 시에도 옛 영상에 남기지 않는다.
        self._forget_location(path)
        # 새 GIF는 등록하지 않지만 이전 DB의 GIF와 사용자의 되돌리기 결정은 보존한다.
        legacy_gif = legacy_gifs.get(_fingerprint(path)) if legacy_gifs else None
        if legacy_gif:
            self._check_unchanged(path, signature)
            with self._connect() as db:
                was_missing = (not (old and old["video_id"] == legacy_gif["id"])
                               and not db.execute("SELECT 1 FROM locations WHERE video_id=?", (legacy_gif["id"],)).fetchone())
                db.execute("INSERT OR REPLACE INTO locations(path, video_id, size, mtime_ns) VALUES (?, ?, ?, ?)",
                           (str(path), legacy_gif["id"], *signature))
                db.execute("DELETE FROM library_file_checks WHERE path=?", (str(path),))
            return self._already_registered(path, legacy_gif["excluded"], reconnected=was_missing
                                            and (missing_at_start is None or legacy_gif["id"] in missing_at_start))
        info, fingerprint = prefetch.read(path, signature)
        with self._connect() as db:
            existing = db.execute("SELECT id, excluded FROM videos WHERE fingerprint=?", (fingerprint,)).fetchone()
        if info is None or (not existing and info.duration < minimum):
            self._check_unchanged(path, signature)
            with self._connect() as db:
                db.execute("INSERT OR REPLACE INTO library_file_checks VALUES (?, ?, ?, ?, ?)",
                           (str(path), *signature, info.duration if info else None, fingerprint))
            return self._not_added(path, "영상이 아닙니다(GIF 포함)." if info is None
                                   else f"최소 길이({minimum:g}초) 미만입니다.")
        thumbnail = self._thumbnail_path(fingerprint)
        if not existing:
            prefetch.capture(path, signature, fingerprint, min(10, info.duration / 10))
        self._check_unchanged(path, signature)
        with self._connect() as db:
            if existing:
                video_id = existing[0]
                was_missing = (not (old and old["video_id"] == video_id)
                               and not db.execute("SELECT 1 FROM locations WHERE video_id=?", (video_id,)).fetchone())
            else:
                video_id = db.execute(
                    "INSERT INTO videos (fingerprint, title, duration, format, thumbnail, registered_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (fingerprint, path.stem, info.duration, info.format,
                     str(Path("thumbnails") / thumbnail.name), self._clock().isoformat())).lastrowid
            db.execute("INSERT OR REPLACE INTO locations(path, video_id, size, mtime_ns) VALUES (?, ?, ?, ?)",
                       (str(path), video_id, *signature))
            db.execute("DELETE FROM library_file_checks WHERE path=?", (str(path),))
            db.execute("UPDATE videos SET width=?, height=?, resolution_checked=1 WHERE id=?",
                       (info.width, info.height, video_id))
            from .segments import store_chapters
            store_chapters(db, video_id, info.chapters)
        if not existing:
            (on_registered or self._on_registered)(video_id)
        return (self._already_registered(path, existing["excluded"], reconnected=was_missing
                                         and (missing_at_start is None or existing[0] in missing_at_start))
                if existing else ScanResult(1, ()))

    def video(self, video_id: int) -> Video:
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            if row is None:
                raise ValueError("영상을 찾을 수 없습니다.")
            locations = tuple(Location(Path(r[0]), r[1]) for r in db.execute(
                "SELECT path, mtime_ns FROM locations WHERE video_id = ? ORDER BY path", (video_id,)))
            return Video(row["id"], row["title"], row["fingerprint"], row["duration"], row["format"],
                         thumbnail_path(self._thumbnails, row["thumbnail"]), datetime.fromisoformat(row["registered_at"]),
                         locations, bool(row["excluded"]), row["width"], row["height"])

    @staticmethod
    def _check_unchanged(path, signature):
        if _signature(path) != signature:
            raise ValueError("검사 중 파일이 변경되었습니다. 다시 검사해 주세요.")

    def add_file(self, path: Path) -> ScanResult:
        with self._lock:
            path = Path(path).resolve()
            with self._connect() as db:
                affected = {row[0] for row in db.execute("SELECT video_id FROM locations WHERE path=?", (str(path),))}
            result = self._register(path)
            with self._connect() as db:
                affected.update(row[0] for row in db.execute("SELECT video_id FROM locations WHERE path=?", (str(path),)))
            warnings = self.external_subtitles.refresh(affected)
            return ScanResult(result.added, result.issues + tuple(ScanIssue(*warning, subtitle=True) for warning in warnings),
                              reconnected=result.reconnected)

    def reconnect_video(self, video_id: int, path: Path) -> None:
        with self._lock:
            with self._connect() as db:
                video = db.execute("SELECT fingerprint FROM videos WHERE id=?", (video_id,)).fetchone()
            if video is None:
                raise ValueError("영상을 찾을 수 없습니다.")
            path = Path(path).resolve()
            signature = _signature(path)
            if _fingerprint(path) != video[0]:
                raise ValueError("다른 내용의 파일입니다. 원래 영상과 같은 파일을 선택하세요.")
            self._check_unchanged(path, signature)
            with self._connect() as db:
                db.execute("INSERT OR REPLACE INTO locations(path, video_id, size, mtime_ns) VALUES (?, ?, ?, ?)",
                           (str(path), video_id, *signature))
                db.execute("DELETE FROM library_file_checks WHERE path=?", (str(path),))
                db.execute("UPDATE videos SET resolution_checked=0 WHERE id=? AND width IS NULL", (video_id,))

    def playback_location(self, video_id: int) -> Location:
        with self._connect() as db:
            video = db.execute("SELECT excluded FROM videos WHERE id=?", (video_id,)).fetchone()
            locations = [Location(Path(row[0]), row[1]) for row in db.execute(
                "SELECT path, mtime_ns FROM locations WHERE video_id=? ORDER BY path", (video_id,))]
        if video and video[0]:
            raise ValueError("제외된 영상입니다. 제외 목록에서 되돌려 주세요.")
        for location in locations:
            if location.path.is_file():
                return location
            self._forget_location(location.path)
        raise ValueError("파일 없음: 영상의 위치가 없습니다. 다시 검사하거나 파일을 다시 연결해 주세요.")

    def verified_location(self, video_id: int) -> tuple[Path, Callable[[], None]]:
        """내용이 지금도 이 영상의 지문과 같은 위치를 찾아 (경로, 다시 확인하는 함수)를 돌려준다.

        영상이 없거나 제외됐거나, 파일이 없거나 내용이 바뀌었으면 ValueError를 낸다. 다시 확인하는 함수는 그 뒤로
        영상이 제외됐거나 파일이 바뀌었으면 ValueError를 낸다. 크기·수정 시각·파일 식별자를 보고 내용 지문도 다시 읽어,
        제자리에서 크기·수정 시각을 그대로 두고 내용만 바꾼 것도 잡는다.
        둘 다 DB를 먼저 읽고 파일을 나중에 본다. 네트워크 드라이브에서 파일 확인이 오래 막혔다 돌아와도 그 뒤에 DB를 쓰지 않는다.
        """
        changed = "파일 내용이 바뀌었습니다. 라이브러리를 다시 검사한 뒤 색인하세요."
        with self._connect() as db:
            video = db.execute("SELECT fingerprint, excluded FROM videos WHERE id=?", (video_id,)).fetchone()
            paths = [Path(row[0]) for row in db.execute(
                "SELECT path FROM locations WHERE video_id=? ORDER BY path", (video_id,))]
        if video is None:
            raise ValueError("영상을 찾을 수 없습니다.")
        if video[1]:
            raise ValueError("제외된 영상입니다. 제외 목록에서 되돌려 주세요.")

        def check_unchanged(path, identity):
            with self._connect() as db:
                current = db.execute("SELECT excluded FROM videos WHERE id=?", (video_id,)).fetchone()
            if current is None or current[0]:
                raise ValueError("색인하는 동안 제외된 영상입니다. 제외 목록에서 되돌린 뒤 다시 색인하세요.")
            try:
                same = _identity(path) == identity and _fingerprint(path) == video[0] and _identity(path) == identity
            except OSError:
                same = False
            if not same:
                raise ValueError("색인하는 동안 " + changed)

        other_content = False
        for path in paths:
            try:
                identity = _identity(path)
                same = _fingerprint(path) == video[0] and _identity(path) == identity
            except OSError:
                continue
            if same:
                return path, lambda: check_unchanged(path, identity)
            other_content = True
        raise ValueError(changed if other_content else
                         "파일 없음: 영상의 위치가 없습니다. 다시 검사하거나 파일을 다시 연결해 주세요.")

    def _scan_roots(self, folders):
        watched = [folder.path for folder in self.watched_folders()]
        if folders is None:
            return watched
        if isinstance(folders, (str, os.PathLike)):
            raise TypeError("folders에는 경로 목록을 넘겨야 합니다.")
        roots = []
        logger = logging.getLogger(__name__)
        for folder in folders:
            # resolve 전에 연결의 각 경로 구성 요소를 확인한다. 감시 폴더 내부로
            # 향하는 정션도 직접 지정해서 순회 규칙을 우회할 수 없다.
            path = Path(os.path.abspath(folder))
            parents = [root for root in watched if path.is_relative_to(root)]
            if not parents:
                # 감시 폴더는 해석된 형태로 저장되므로 subst 드라이브나 8.3 이름처럼
                # 다른 표기로 들어온 같은 폴더는 실제 경로로 해석한 뒤 다시 확인한다.
                path = path.resolve(strict=False)
                parents = [root for root in watched if path.is_relative_to(root)]
            if not parents:
                logger.info("감시 폴더 밖 검사 경로를 건너뜁니다: %s", path)
                continue
            root = min(parents, key=lambda item: len(item.parts))
            linked = False
            try:
                ancestors = [path, *path.parents[:len(path.parts) - len(root.parts)]]
                for current in reversed(ancestors):
                    try:
                        info = current.lstat()
                    except (FileNotFoundError, NotADirectoryError):
                        break  # 사라진 폴더도 범위 안의 위치/캐시를 정리해야 한다.
                    if (stat.S_ISLNK(info.st_mode)
                            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        linked = True
                        break
                if linked:
                    logger.info("연결된 검사 경로를 건너뜁니다: %s", path)
                    continue
            except OSError:
                # 접근 실패는 순회에서 ScanIssue로 보고하고 캐시를 보존한다.
                pass
            if not any(path.is_relative_to(existing) for existing in roots):
                roots = [existing for existing in roots if not existing.is_relative_to(path)]
                roots.append(path)
        return roots

    def scan(self, *, folders=None, on_registered=None) -> ScanResult:
        with self._lock:
            roots = self._scan_roots(folders)
            if folders is not None and not roots:
                return ScanResult(0, ())
            skipped, disconnected = set(), set()
            result = self._scan(roots, include_direct=folders is None, skipped=skipped,
                                disconnected=disconnected, on_registered=on_registered)
            warnings = self.external_subtitles.refresh(
                folders=None if folders is None else roots,
                skipped_folders=() if folders is None else skipped, preserved_folders=disconnected,
                complete_scan=folders is None,
                failed_paths=tuple(issue.path for issue in result.issues if issue.failed))
            return ScanResult(result.added, result.issues + tuple(ScanIssue(*warning, subtitle=True) for warning in warnings),
                              reconnected=result.reconnected)

    def _scan(self, roots, *, include_direct, skipped, disconnected, on_registered=None) -> ScanResult:
        added, issues = 0, []
        reconnected = False
        processed: set[Path] = set()
        seen: set[Path] = set()
        inaccessible: set[Path] = set()
        # 직접 추가한 파일도 변경/사라짐을 확인한다. 읽기 권한 오류는 위치 삭제로 해석하지 않는다.
        with self._connect() as db:
            # 실패한 해상도는 유지한다. 파일 변경은 _register에서 다시 읽고,
            # 명시적 위치 연결은 reconnect_video에서 미확인으로 되돌린다.
            locations = {Path(row["path"]): (row["size"], row["mtime_ns"])
                         for row in db.execute("SELECT path, size, mtime_ns FROM locations")
                         if include_direct or any(Path(row["path"]).is_relative_to(root) for root in roots)}
            checks = {Path(row["path"]): row for row in db.execute("SELECT * FROM library_file_checks")
                      if include_direct or any(Path(row["path"]).is_relative_to(root) for root in roots)}
            known_fingerprints = {row[0] for row in db.execute("SELECT fingerprint FROM videos")}
            missing_at_start = {row[0] for row in db.execute(
                "SELECT id FROM videos WHERE NOT EXISTS (SELECT 1 FROM locations WHERE video_id = videos.id)")}
            # 이전 DB의 GIF와 크기가 같은 파일은 _register가 영상 정보를 읽지 않고 지문으로 연결한다.
            legacy_gif_prefixes = {row[0].rsplit(":", 1)[0] for row in db.execute(
                "SELECT fingerprint FROM videos WHERE ',' || lower(format) || ',' LIKE '%,gif,%'")}
        minimum = self.minimum_duration
        check_paths = set(checks)

        def registered(video_id):
            # 같은 검사에서 새로 등록된 영상의 짧은 복사본도 기존 영상에 연결한다.
            with self._connect() as db:
                known_fingerprints.add(db.execute("SELECT fingerprint FROM videos WHERE id=?", (video_id,)).fetchone()[0])
            (on_registered or self._on_registered)(video_id)

        def reads_media(path, signature):
            # register와 _register가 영상 정보를 읽지 않고 끝내는 파일은 미리 읽지 않는다.
            if locations.get(path) == signature:
                return False
            check = checks.get(path)
            if check and (check["size"], check["mtime_ns"]) == signature and (
                    check["duration"] is None or check["duration"] < minimum
                    or check["fingerprint"] in known_fingerprints):
                return False
            return f"v1:{signature[0]}" not in legacy_gif_prefixes

        def register(path, signature, prefetch):
            nonlocal reconnected
            # scan은 이미 등록됨/제외됨/비영상/최소 길이 미만 안내를 결과에 싣지 않는다.
            if locations.get(path) == signature:
                return 0
            check = checks.get(path)
            if check and (check["size"], check["mtime_ns"]) == signature:
                if check["duration"] is None:
                    return 0
                if check["duration"] < minimum and check["fingerprint"] not in known_fingerprints:
                    return 0
            # 순회 뒤 파일이 바뀌었거나 DirEntry 값이 늦을 수 있어 등록 시 서명을 새로 읽는다.
            result = self._register(path, on_registered=registered, missing_at_start=missing_at_start,
                                    minimum=minimum, prefetch=prefetch)
            check_paths.add(path)
            if result.reconnected:
                reconnected = True
                issues.extend(result.issues)
            return result.added

        pending = list(reversed(roots))
        watched_roots = {folder.path for folder in self.watched_folders()}
        visited: set[Path] = set()
        signatures: dict[Path, tuple[int, int]] = {}
        entries_in_order: list[Path | ScanIssue] = []
        # 먼저 순회 결과를 모아 기존 위치 확인에도 DirEntry의 stat을 재사용한다.
        # 등록/오류 보고는 기존처럼 저장된 위치 먼저, 이어서 순회 순서로 처리한다.
        while pending:
            directory = pending.pop()
            try:
                real_path = directory.resolve()
                if real_path in visited:
                    continue
                visited.add(real_path)
                with os.scandir(directory) as entries:
                    for entry in entries:
                        path = real_path / entry.name
                        try:
                            info = entry.stat(follow_symlinks=False)
                            if (stat.S_ISLNK(info.st_mode)
                                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                                skipped.add(path)
                                entries_in_order.append(ScanIssue(
                                    path, "건너뜀: 다른 폴더나 파일을 가리키는 연결(정션·심볼릭 링크)", failed=False))
                                continue
                            if stat.S_ISDIR(info.st_mode):
                                pending.append(path)
                            elif stat.S_ISREG(info.st_mode):
                                seen.add(path)
                                signatures[path] = (info.st_size, info.st_mtime_ns)
                                entries_in_order.append(path)
                        except (OSError, ValueError, RuntimeError) as error:
                            inaccessible.add(path)
                            entries_in_order.append(ScanIssue(path, str(error)))
            except (OSError, RuntimeError) as error:
                missing = isinstance(error, (FileNotFoundError, NotADirectoryError))
                if not missing:
                    inaccessible.add(directory)
                elif _disconnected(directory, watched_roots):
                    # 감시 폴더째 없으면 드라이브 분리와 삭제를 구분할 수 없다.
                    # 접근 불가 폴더처럼 그 아래 위치를 "파일 없음"으로 바꾸지 않는다.
                    disconnected.add(directory)
                # 지정 검사 중 사용자가 지운 하위 폴더는 정상 변경이다.
                failed = directory in disconnected or not (
                    missing and not include_direct and directory not in watched_roots)
                entries_in_order.append(ScanIssue(directory, str(error), failed=failed))

        stored = [path for path in locations
                  if (include_direct or not any(path.is_relative_to(blocked) for blocked in skipped))
                  and not any(path.is_relative_to(gone) for gone in disconnected)]
        processed.update(stored)
        from .scan_prefetch import ScanPrefetch
        with ScanPrefetch(self._media, self._thumbnail_path, directory=self._thumbnails,
                          known=known_fingerprints, minimum=minimum) as prefetch:
            # 다시 읽을 파일의 ffprobe·지문·썸네일을 처리 순서대로 미리 맡기고,
            # DB 반영과 등록 알림은 아래에서 이 스레드가 원래 순서대로 한다.
            for path in [*stored, *(entry for entry in entries_in_order
                                    if isinstance(entry, Path) and entry not in processed)]:
                try:
                    signature = signatures.get(path) or _signature(path)
                except (OSError, ValueError):
                    continue
                if reads_media(path, signature):
                    prefetch.submit(path)
            for path in stored:
                try:
                    signature = signatures.get(path)
                    added += register(path, _signature(path) if signature is None else signature, prefetch)
                except (FileNotFoundError, NotADirectoryError):
                    self._forget_location(path)
                except (OSError, ValueError, RuntimeError) as error:
                    issues.append(ScanIssue(path, str(error)))
            for entry in entries_in_order:
                if isinstance(entry, ScanIssue):
                    issues.append(entry)
                elif entry not in processed:
                    processed.add(entry)
                    try:
                        added += register(entry, signatures[entry], prefetch)
                    except (OSError, ValueError, RuntimeError) as error:
                        inaccessible.add(entry)
                        issues.append(ScanIssue(entry, str(error)))
        with self._connect() as db:
            stale = [path for path in check_paths if path not in seen
                     and any(path.is_relative_to(root) for root in roots)
                     and (include_direct or not any(path.is_relative_to(blocked) for blocked in skipped))
                     and not any(path.is_relative_to(blocked) for blocked in inaccessible)]
            db.executemany("DELETE FROM library_file_checks WHERE path=?", ((str(path),) for path in stale))
        return ScanResult(added, tuple(issues), reconnected=reconnected)

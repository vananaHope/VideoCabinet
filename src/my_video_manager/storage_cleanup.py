"""재생성 가능한 캐시(썸네일·미리보기 장면)와 장면 색인의 수동 정리."""
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import re
import sqlite3
import stat
import time

from .managed_paths import plain_directory
from .pinned_directory import PinnedDirectory
from .scene_index import SceneStoreClosed

SCENE_BATCH_SIZE = 1
THUMBNAIL_BATCH_SIZE = 16
PREVIEW_BATCH_SIZE = 16
_BATCH_YIELD_SECONDS = 0.001
_BATCH_TIME_BUDGET_SECONDS = 0.03
_SQLITE_IN_CHUNK = 500
_VIDEO_SELECT = (
    'SELECT v.id, v.fingerprint, v.thumbnail, v.excluded, '
    'EXISTS (SELECT 1 FROM locations l WHERE l.video_id = v.id) AS has_location '
    'FROM videos v'
)

_SCENE_SUMMARY_CORRUPT_WARNING = (
    '장면 색인 저장소를 읽지 못했습니다(파일이 손상되었거나 접근할 수 없습니다). '
    '썸네일과 미리보기 장면은 계속 집계하고 정리할 수 있습니다.'
)
_SCENE_CLEAN_CORRUPT_WARNING = (
    '장면 색인 저장소를 읽거나 정리하지 못했습니다(파일이 손상되었거나 접근할 수 없습니다). '
    '썸네일과 미리보기 장면 정리는 계속 진행했습니다.'
)


class StorageCleanupCategory(Enum):
    EXCLUDED = 'excluded'
    ORPHAN = 'orphan'
    MISSING = 'missing'


STORAGE_CLEANUP_CATEGORIES = (
    StorageCleanupCategory.EXCLUDED,
    StorageCleanupCategory.ORPHAN,
    StorageCleanupCategory.MISSING,
)

_APP_THUMBNAIL_PATTERN = re.compile(
    r'^(?:[0-9a-f]{64}|restored-[0-9a-f]{32})(?:\.640)?\.jpg$',
    re.IGNORECASE,
)


def parse_categories(categories: Iterable[StorageCleanupCategory | str]) -> frozenset[StorageCleanupCategory]:
    parsed: set[StorageCleanupCategory] = set()
    for item in categories:
        if isinstance(item, StorageCleanupCategory):
            parsed.add(item)
        elif isinstance(item, str):
            try:
                parsed.add(StorageCleanupCategory(item))
            except ValueError as error:
                raise ValueError(f'알 수 없는 정리 분류입니다: {item}') from error
        else:
            raise ValueError(f'알 수 없는 정리 분류입니다: {item!r}')
    if not parsed:
        raise ValueError('정리할 분류를 하나 이상 고르세요.')
    return frozenset(parsed)


@dataclass(frozen=True)
class StorageKindSummary:
    count: int = 0
    bytes: int = 0


@dataclass(frozen=True)
class StorageCategorySummary:
    category: StorageCleanupCategory
    target_count: int
    scene_index: StorageKindSummary
    thumbnails: StorageKindSummary
    previews: StorageKindSummary

    @property
    def total_count(self) -> int:
        return self.scene_index.count + self.thumbnails.count + self.previews.count

    @property
    def total_bytes(self) -> int:
        return self.scene_index.bytes + self.thumbnails.bytes + self.previews.bytes


@dataclass(frozen=True)
class StorageCleanupSummary:
    categories: tuple[StorageCategorySummary, ...]
    blocked_reason: str = ''
    scene_index_warning: str = ''

    @property
    def total_bytes(self) -> int:
        return sum(item.total_bytes for item in self.categories)

    def by_category(self, category: StorageCleanupCategory) -> StorageCategorySummary:
        return next(item for item in self.categories if item.category == category)


@dataclass(frozen=True)
class StorageKindResult:
    cleaned: int = 0
    skipped: int = 0
    failed: int = 0
    reclaimed_bytes: int = 0


@dataclass(frozen=True)
class StorageCleanupResult:
    categories: frozenset[StorageCleanupCategory]
    reclaimed_bytes: int
    scene_index: StorageKindResult
    thumbnails: StorageKindResult
    previews: StorageKindResult
    compaction_warning: str = ''


@dataclass(frozen=True)
class _VideoRecord:
    video_id: int
    fingerprint: str
    thumbnail: str
    thumbnail_name: str
    thumbnail_key: str
    preview_hash: str


@dataclass(frozen=True)
class _VideoGroups:
    excluded: tuple[_VideoRecord, ...]
    missing: tuple[_VideoRecord, ...]
    kept: tuple[_VideoRecord, ...]

    @property
    def all_records(self) -> tuple[_VideoRecord, ...]:
        return (*self.excluded, *self.missing, *self.kept)

    def partition(self, categories: frozenset[StorageCleanupCategory]) -> tuple[list[_VideoRecord], list[_VideoRecord]]:
        selected: list[_VideoRecord] = []
        preserved: list[_VideoRecord] = list(self.kept)
        if StorageCleanupCategory.EXCLUDED in categories:
            selected.extend(self.excluded)
        else:
            preserved.extend(self.excluded)
        if StorageCleanupCategory.MISSING in categories:
            selected.extend(self.missing)
        else:
            preserved.extend(self.missing)
        return selected, preserved


def _is_temp_file(name: str) -> bool:
    lower = name.casefold()
    return lower.startswith('.prefetch-') or lower.endswith('.tmp.jpg') or lower.endswith('.tmp')


def _is_app_thumbnail_name(name: str) -> bool:
    return not _is_temp_file(name) and bool(_APP_THUMBNAIL_PATTERN.match(name))


def _thumbnail_name(stored: str) -> str:
    if not stored:
        return ''
    name = Path(stored).name
    if not name or _is_temp_file(name):
        return ''
    return name


def _preview_hash(fingerprint: str) -> str:
    return fingerprint.split(':')[-1].lower()


def _group_video_rows(rows) -> _VideoGroups:
    excluded: list[_VideoRecord] = []
    missing: list[_VideoRecord] = []
    kept: list[_VideoRecord] = []
    for row in rows:
        raw_thumb = row['thumbnail'] or ''
        name = _thumbnail_name(raw_thumb)
        record = _VideoRecord(
            video_id=row['id'],
            fingerprint=row['fingerprint'],
            thumbnail=raw_thumb,
            thumbnail_name=name,
            thumbnail_key=name.casefold(),
            preview_hash=_preview_hash(row['fingerprint']),
        )
        if row['excluded']:
            excluded.append(record)
        elif not row['has_location']:
            missing.append(record)
        else:
            kept.append(record)
    return _VideoGroups(tuple(excluded), tuple(missing), tuple(kept))


def _fetch_videos_by_column(db, column: str, values: Iterable) -> list:
    unique = list(dict.fromkeys(values))
    if not unique:
        return []
    rows = []
    for offset in range(0, len(unique), _SQLITE_IN_CHUNK):
        chunk = unique[offset:offset + _SQLITE_IN_CHUNK]
        placeholders = ','.join('?' for _ in chunk)
        rows.extend(
            db.execute(f'{_VIDEO_SELECT} WHERE v.{column} IN ({placeholders})', chunk).fetchall()
        )
    return rows


class _KeyVideoIndex:
    def __init__(self, key_of: Callable[[_VideoRecord], str]):
        self._key_of = key_of
        self._ids_by_key: dict[str, set[int]] = {}
        self._max_id = 0

    def seed(self, groups: _VideoGroups) -> None:
        for record in groups.all_records:
            if record.video_id > self._max_id:
                self._max_id = record.video_id
            key = self._key_of(record)
            if key:
                self._ids_by_key.setdefault(key, set()).add(record.video_id)

    def refresh_and_classify(self, db, keys: Iterable[str]) -> _VideoGroups:
        # videos 행은 삭제되지 않아 새 행 id는 늘 더 크고, fingerprint는 불변이며,
        # 기존 행의 thumbnail 변경은 정리 중 ThumbnailBackfill.lock과 시작 시 백업 복원으로 배제된다.
        new_rows = db.execute(f'{_VIDEO_SELECT} WHERE v.id > ?', (self._max_id,)).fetchall()
        if new_rows:
            self.seed(_group_video_rows(new_rows))
        target_ids: set[int] = set()
        for key in keys:
            ids = self._ids_by_key.get(key)
            if ids:
                target_ids.update(ids)
        if not target_ids:
            return _VideoGroups((), (), ())
        return _group_video_rows(_fetch_videos_by_column(db, 'id', target_ids))


def _scan_thumbnail_directory(directory: Path) -> tuple[dict[str, tuple[Path, int, bool]], bool]:
    """(casefold 키 -> (경로, 크기, 링크 여부), 폴더가 링크인지)."""
    try:
        directory.lstat()
    except FileNotFoundError:
        return {}, False
    if not plain_directory(directory):
        return {}, True
    entries: dict[str, tuple[Path, int, bool]] = {}
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return {}, False
    for path in paths:
        if _is_temp_file(path.name):
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        is_link = stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)
        if not is_link and not stat.S_ISREG(info.st_mode):
            continue
        entries[path.name.casefold()] = (path, info.st_size if stat.S_ISREG(info.st_mode) else 0, is_link)
    return entries, False


class StorageCleaner:
    def __init__(self, connect, thumbnails_dir: Path, scenes, seek_previews,
                 thumbnail_backfill_lock, location_lock, blocker: Callable[[], str]):
        self._connect = connect
        self._thumbnails = thumbnails_dir
        self._scenes = scenes
        self._seek_previews = seek_previews
        self._thumbnail_lock = thumbnail_backfill_lock
        self._location_lock = location_lock
        self._blocker = blocker

    def _classify_videos(self) -> _VideoGroups:
        with self._connect() as db:
            db.execute('BEGIN')
            rows = db.execute(_VIDEO_SELECT).fetchall()
        return _group_video_rows(rows)

    def _classify_by_fingerprints(self, fingerprints: Iterable[str]) -> _VideoGroups:
        with self._connect() as db:
            db.execute('BEGIN')
            rows = _fetch_videos_by_column(db, 'fingerprint', fingerprints)
        return _group_video_rows(rows)

    def _classify_by_key_index(self, index: _KeyVideoIndex, keys: Iterable[str]) -> _VideoGroups:
        with self._connect() as db:
            db.execute('BEGIN')
            return index.refresh_and_classify(db, keys)

    def summary(self) -> StorageCleanupSummary:
        groups = self._classify_videos()
        scene_warning = ''
        try:
            scene_sizes = self._scenes.storage_fingerprint_sizes()
        except SceneStoreClosed:
            raise
        except (sqlite3.Error, OSError):
            scene_sizes = {}
            scene_warning = _SCENE_SUMMARY_CORRUPT_WARNING
        preview_sizes = self._seek_previews.storage_sizes()
        thumb_entries, _ = _scan_thumbnail_directory(self._thumbnails)

        excluded_fps = {r.fingerprint for r in groups.excluded}
        missing_fps = {r.fingerprint for r in groups.missing}
        kept_fps = {r.fingerprint for r in groups.kept}
        all_fps = excluded_fps | missing_fps | kept_fps

        scene_counts = {cat: [0, 0] for cat in STORAGE_CLEANUP_CATEGORIES}
        for fp, size in scene_sizes.items():
            if fp in kept_fps:
                continue
            if fp in excluded_fps:
                cat = StorageCleanupCategory.EXCLUDED
            elif fp in missing_fps:
                cat = StorageCleanupCategory.MISSING
            elif fp not in all_fps:
                cat = StorageCleanupCategory.ORPHAN
            else:
                continue
            scene_counts[cat][0] += 1
            scene_counts[cat][1] += size

        excluded_hashes = {r.preview_hash for r in groups.excluded}
        missing_hashes = {r.preview_hash for r in groups.missing}
        kept_hashes = {r.preview_hash for r in groups.kept}
        all_hashes = excluded_hashes | missing_hashes | kept_hashes

        preview_counts = {cat: [0, 0] for cat in STORAGE_CLEANUP_CATEGORIES}
        for preview_hash, size in preview_sizes.items():
            if preview_hash in kept_hashes:
                continue
            if preview_hash in excluded_hashes:
                cat = StorageCleanupCategory.EXCLUDED
            elif preview_hash in missing_hashes:
                cat = StorageCleanupCategory.MISSING
            elif preview_hash not in all_hashes:
                cat = StorageCleanupCategory.ORPHAN
            else:
                continue
            preview_counts[cat][0] += 1
            preview_counts[cat][1] += size

        kept_thumb_keys = {r.thumbnail_key for r in groups.kept if r.thumbnail_key}
        excluded_thumb_keys = {r.thumbnail_key for r in groups.excluded if r.thumbnail_key}
        missing_thumb_keys = {r.thumbnail_key for r in groups.missing if r.thumbnail_key}
        all_thumb_keys = kept_thumb_keys | excluded_thumb_keys | missing_thumb_keys

        thumb_counts = {cat: [0, 0] for cat in STORAGE_CLEANUP_CATEGORIES}
        for key, (path, size, is_link) in thumb_entries.items():
            if is_link or key in kept_thumb_keys:
                continue
            if key in excluded_thumb_keys and key not in missing_thumb_keys:
                cat = StorageCleanupCategory.EXCLUDED
            elif key in missing_thumb_keys and key not in excluded_thumb_keys:
                cat = StorageCleanupCategory.MISSING
            elif key in excluded_thumb_keys:
                cat = StorageCleanupCategory.EXCLUDED
            elif key not in all_thumb_keys and _is_app_thumbnail_name(path.name):
                cat = StorageCleanupCategory.ORPHAN
            else:
                continue
            thumb_counts[cat][0] += 1
            thumb_counts[cat][1] += size

        orphan_target_count = (
            scene_counts[StorageCleanupCategory.ORPHAN][0]
            + thumb_counts[StorageCleanupCategory.ORPHAN][0]
            + preview_counts[StorageCleanupCategory.ORPHAN][0]
        )
        target_counts = {
            StorageCleanupCategory.EXCLUDED: len(groups.excluded),
            StorageCleanupCategory.ORPHAN: orphan_target_count,
            StorageCleanupCategory.MISSING: len(groups.missing),
        }
        categories = tuple(
            StorageCategorySummary(
                category=cat,
                target_count=target_counts[cat],
                scene_index=StorageKindSummary(*scene_counts[cat]),
                thumbnails=StorageKindSummary(*thumb_counts[cat]),
                previews=StorageKindSummary(*preview_counts[cat]),
            )
            for cat in STORAGE_CLEANUP_CATEGORIES
        )
        return StorageCleanupSummary(
            categories=categories,
            blocked_reason=self._blocker(),
            scene_index_warning=scene_warning,
        )

    def clean(self, categories: frozenset[StorageCleanupCategory]) -> StorageCleanupResult:
        scene_result, compaction_warning = self._clean_scenes(categories)
        thumb_result = self._clean_thumbnails(categories)
        preview_result = self._clean_previews(categories)

        total_reclaimed = (
            scene_result.reclaimed_bytes
            + thumb_result.reclaimed_bytes
            + preview_result.reclaimed_bytes
        )
        return StorageCleanupResult(
            categories=categories,
            reclaimed_bytes=total_reclaimed,
            scene_index=scene_result,
            thumbnails=thumb_result,
            previews=preview_result,
            compaction_warning=compaction_warning,
        )

    def _clean_scenes(
        self,
        categories: frozenset[StorageCleanupCategory],
    ) -> tuple[StorageKindResult, str]:
        try:
            before_bytes = self._scenes.storage_disk_bytes()
            stored_fps = self._scenes.storage_fingerprints()
        except SceneStoreClosed:
            raise
        except (sqlite3.Error, OSError):
            return StorageKindResult(failed=1), _SCENE_CLEAN_CORRUPT_WARNING

        if not stored_fps:
            return StorageKindResult(), ''

        initial_groups = self._classify_videos()
        initial_selected, initial_preserved = initial_groups.partition(categories)
        initial_protected = {r.fingerprint for r in initial_preserved}
        initial_targets = {
            r.fingerprint
            for r in initial_selected
            if r.fingerprint not in initial_protected
        }
        initial_all = {r.fingerprint for r in initial_groups.all_records}
        candidate_fps = sorted(
            fp for fp in stored_fps
            if fp in initial_targets or (StorageCleanupCategory.ORPHAN in categories and fp not in initial_all)
        )
        if not candidate_fps:
            return StorageKindResult(), ''

        cleaned = failed = 0
        scene_warning = ''
        with ExitStack() as stack:
            try:
                stack.enter_context(self._scenes.defer_storage_autocheckpoint())
            except SceneStoreClosed:
                raise
            except (sqlite3.Error, OSError):
                return StorageKindResult(failed=1), _SCENE_CLEAN_CORRUPT_WARNING

            last_yield = time.monotonic()
            for offset in range(0, len(candidate_fps), SCENE_BATCH_SIZE):
                if offset > 0 and time.monotonic() - last_yield >= _BATCH_TIME_BUDGET_SECONDS:
                    time.sleep(_BATCH_YIELD_SECONDS)
                    last_yield = time.monotonic()
                batch = candidate_fps[offset:offset + SCENE_BATCH_SIZE]
                with self._location_lock:
                    groups = self._classify_by_fingerprints(batch)
                    selected_records, preserved_records = groups.partition(categories)
                    protected_fps = {r.fingerprint for r in preserved_records}
                    target_fps = {
                        r.fingerprint
                        for r in selected_records
                        if r.fingerprint not in protected_fps
                    }
                    all_fps = {r.fingerprint for r in groups.all_records}
                    eligible = [
                        fp for fp in batch
                        if fp in target_fps or (StorageCleanupCategory.ORPHAN in categories and fp not in all_fps)
                    ]
                    if not eligible:
                        continue
                    try:
                        cleaned += self._scenes.forget_fingerprints(eligible)
                    except SceneStoreClosed:
                        raise
                    except (sqlite3.Error, OSError):
                        failed += 1
                        scene_warning = _SCENE_CLEAN_CORRUPT_WARNING
                        break

        if not cleaned:
            return StorageKindResult(failed=failed), scene_warning

        try:
            compaction = self._scenes.compact_storage(before_bytes=before_bytes)
        except SceneStoreClosed:
            raise
        except (sqlite3.Error, OSError):
            return StorageKindResult(cleaned=cleaned, failed=failed), scene_warning or _SCENE_CLEAN_CORRUPT_WARNING

        if scene_warning and compaction.warning:
            warning = f'{scene_warning} {compaction.warning}'
        else:
            warning = scene_warning or compaction.warning
        return StorageKindResult(cleaned=cleaned, failed=failed, reclaimed_bytes=compaction.reclaimed_bytes), warning

    def _clean_thumbnails(
        self,
        categories: frozenset[StorageCleanupCategory],
    ) -> StorageKindResult:
        with self._thumbnail_lock, ExitStack() as dir_stack:
            directory_linked = False
            pinned_dir: PinnedDirectory | None = None
            try:
                pinned_dir = dir_stack.enter_context(PinnedDirectory(self._thumbnails))
            except FileNotFoundError:
                disk_entries: dict[str, tuple[Path, int, bool]] = {}
            except NotADirectoryError:
                disk_entries = {}
                directory_linked = True
            except OSError:
                return StorageKindResult(failed=1)
            else:
                disk_entries, directory_linked = _scan_thumbnail_directory(self._thumbnails)
            thumb_index = _KeyVideoIndex(lambda r: r.thumbnail_key)
            with self._location_lock:
                initial_groups = self._classify_videos()
                thumb_index.seed(initial_groups)
                initial_selected, initial_preserved = initial_groups.partition(categories)
                initial_protected = {r.thumbnail_key for r in initial_preserved if r.thumbnail_key}
                initial_target_keys = {
                    r.thumbnail_key
                    for r in initial_selected
                    if r.thumbnail_key and r.thumbnail_key not in initial_protected
                }
                if directory_linked:
                    skipped = max(
                        len(initial_target_keys),
                        1 if StorageCleanupCategory.ORPHAN in categories else 0,
                    )
                    return StorageKindResult(skipped=skipped)
                initial_all_referenced = {r.thumbnail_key for r in initial_groups.all_records if r.thumbnail_key}
                initial_orphan_keys = (
                    {
                        key
                        for key, (path, _, _) in disk_entries.items()
                        if key not in initial_all_referenced and _is_app_thumbnail_name(path.name)
                    }
                    if StorageCleanupCategory.ORPHAN in categories
                    else set()
                )
                candidate_keys = sorted(initial_target_keys | initial_orphan_keys)

            cleaned = skipped = failed = reclaimed_bytes = 0
            idx = 0
            while idx < len(candidate_keys):
                if idx > 0:
                    time.sleep(_BATCH_YIELD_SECONDS)
                batch_keys = candidate_keys[idx:idx + THUMBNAIL_BATCH_SIZE]
                with self._location_lock:
                    batch_start = time.monotonic()
                    groups = self._classify_by_key_index(thumb_index, batch_keys)
                    selected_records, preserved_records = groups.partition(categories)
                    protected_keys = {r.thumbnail_key for r in preserved_records if r.thumbnail_key}
                    all_referenced_keys = {r.thumbnail_key for r in groups.all_records if r.thumbnail_key}
                    target_rows_by_key: dict[str, list[tuple[int, str]]] = {}
                    for record in selected_records:
                        if not record.thumbnail_key or record.thumbnail_key in protected_keys:
                            continue
                        target_rows_by_key.setdefault(record.thumbnail_key, []).append(
                            (record.video_id, record.thumbnail)
                        )

                    cleared_rows: list[tuple[int, str]] = []
                    processed = 0
                    try:
                        for key in batch_keys:
                            if processed > 0 and time.monotonic() - batch_start >= _BATCH_TIME_BUDGET_SECONDS:
                                break
                            idx += 1
                            processed += 1
                            rows = target_rows_by_key.get(key, [])
                            entry = disk_entries.get(key)
                            is_orphan = (
                                StorageCleanupCategory.ORPHAN in categories
                                and entry is not None
                                and key not in all_referenced_keys
                                and _is_app_thumbnail_name(entry[0].name)
                            )
                            if not rows and not is_orphan:
                                continue
                            if entry is None or pinned_dir is None:
                                cleared_rows.extend(rows)
                                continue
                            path, _, _ = entry
                            try:
                                with pinned_dir.open_file(path.name) as target_file:
                                    if not target_file.is_plain_regular_file:
                                        skipped += 1
                                        continue
                                    file_size = target_file.size
                                    target_file.delete()
                            except FileNotFoundError:
                                cleared_rows.extend(rows)
                            except OSError:
                                failed += 1
                            else:
                                cleaned += 1
                                reclaimed_bytes += file_size
                                cleared_rows.extend(rows)
                    finally:
                        if cleared_rows:
                            with self._connect() as db:
                                db.executemany(
                                    "UPDATE videos SET thumbnail = '' WHERE id = ? AND thumbnail = ?",
                                    cleared_rows,
                                )
            return StorageKindResult(
                cleaned=cleaned,
                skipped=skipped,
                failed=failed,
                reclaimed_bytes=reclaimed_bytes,
            )

    def _clean_previews(
        self,
        categories: frozenset[StorageCleanupCategory],
    ) -> StorageKindResult:
        with self._seek_previews.cleanup_session() as pin_state:
            if pin_state == 'failed':
                return StorageKindResult(failed=1)
            if pin_state == 'linked':
                cleanable, linked_hashes, directory_linked = {}, set(), True
            else:
                cleanable, linked_hashes, directory_linked = self._seek_previews.scan_entries()
            if directory_linked:
                with self._location_lock:
                    groups = self._classify_videos()
                    selected_records, preserved_records = groups.partition(categories)
                    protected_hashes = {r.preview_hash for r in preserved_records}
                    target_hashes = {r.preview_hash for r in selected_records if r.preview_hash not in protected_hashes}
                skipped = max(
                    len(target_hashes),
                    1 if StorageCleanupCategory.ORPHAN in categories else 0,
                )
                return StorageKindResult(skipped=skipped)

            disk_hashes = sorted(set(cleanable) | linked_hashes)
            if not disk_hashes:
                return StorageKindResult()

            preview_index = _KeyVideoIndex(lambda r: r.preview_hash)
            with self._location_lock:
                initial_groups = self._classify_videos()
                preview_index.seed(initial_groups)
                initial_selected, initial_preserved = initial_groups.partition(categories)
                initial_protected = {r.preview_hash for r in initial_preserved}
                initial_targets = {
                    r.preview_hash
                    for r in initial_selected
                    if r.preview_hash not in initial_protected
                }
                initial_all = {r.preview_hash for r in initial_groups.all_records}
                candidate_hashes = [
                    h for h in disk_hashes
                    if h in initial_targets or (StorageCleanupCategory.ORPHAN in categories and h not in initial_all)
                ]

            cleaned = skipped = failed = reclaimed_bytes = 0
            for offset in range(0, len(candidate_hashes), PREVIEW_BATCH_SIZE):
                if offset > 0:
                    time.sleep(_BATCH_YIELD_SECONDS)
                batch = candidate_hashes[offset:offset + PREVIEW_BATCH_SIZE]
                with self._location_lock:
                    groups = self._classify_by_key_index(preview_index, batch)
                    selected_records, preserved_records = groups.partition(categories)
                    protected_hashes = {r.preview_hash for r in preserved_records}
                    target_hashes = {r.preview_hash for r in selected_records if r.preview_hash not in protected_hashes}
                    all_hashes = {r.preview_hash for r in groups.all_records}
                    eligible = [
                        h for h in batch
                        if h in target_hashes or (StorageCleanupCategory.ORPHAN in categories and h not in all_hashes)
                    ]
                    if not eligible:
                        continue
                    outcome = self._seek_previews.clean_preview_hashes(eligible)
                    cleaned += outcome.cleaned
                    skipped += outcome.skipped
                    failed += outcome.failed
                    reclaimed_bytes += outcome.reclaimed_bytes
            return StorageKindResult(
                cleaned=cleaned,
                skipped=skipped,
                failed=failed,
                reclaimed_bytes=reclaimed_bytes,
            )

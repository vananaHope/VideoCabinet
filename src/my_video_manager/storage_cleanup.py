"""재생성 가능한 캐시(썸네일·미리보기 장면)와 장면 색인의 수동 정리."""
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import re
import stat

from .managed_paths import plain_directory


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
                 thumbnail_backfill_lock, blocker: Callable[[], str]):
        self._connect = connect
        self._thumbnails = thumbnails_dir
        self._scenes = scenes
        self._seek_previews = seek_previews
        self._thumbnail_lock = thumbnail_backfill_lock
        self._blocker = blocker

    def _classify_videos(self) -> _VideoGroups:
        with self._connect() as db:
            db.execute('BEGIN')
            rows = db.execute(
                'SELECT v.id, v.fingerprint, v.thumbnail, v.excluded, '
                'EXISTS (SELECT 1 FROM locations l WHERE l.video_id = v.id) AS has_location '
                'FROM videos v'
            ).fetchall()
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

    def summary(self) -> StorageCleanupSummary:
        groups = self._classify_videos()
        scene_sizes = self._scenes.storage_fingerprint_sizes()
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
        return StorageCleanupSummary(categories=categories, blocked_reason=self._blocker())

    def clean(self, categories: frozenset[StorageCleanupCategory]) -> StorageCleanupResult:
        groups = self._classify_videos()

        selected_records: list[_VideoRecord] = []
        preserved_records: list[_VideoRecord] = list(groups.kept)
        if StorageCleanupCategory.EXCLUDED in categories:
            selected_records.extend(groups.excluded)
        else:
            preserved_records.extend(groups.excluded)
        if StorageCleanupCategory.MISSING in categories:
            selected_records.extend(groups.missing)
        else:
            preserved_records.extend(groups.missing)

        scene_result, compaction_warning = self._clean_scenes(groups, selected_records, categories)
        thumb_result = self._clean_thumbnails(groups, selected_records, preserved_records, categories)
        preview_result = self._clean_previews(groups, selected_records, preserved_records, categories)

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
        groups: _VideoGroups,
        selected_records: list[_VideoRecord],
        categories: frozenset[StorageCleanupCategory],
    ) -> tuple[StorageKindResult, str]:
        target_fps = {r.fingerprint for r in selected_records}
        if StorageCleanupCategory.ORPHAN in categories:
            all_fps = {r.fingerprint for r in groups.all_records}
            stored_fps = set(self._scenes.storage_fingerprint_sizes())
            target_fps |= stored_fps - all_fps
        outcome = self._scenes.clean_fingerprints(target_fps)
        return (
            StorageKindResult(cleaned=outcome.cleaned, reclaimed_bytes=outcome.reclaimed_bytes),
            outcome.compaction_warning,
        )

    def _clean_thumbnails(
        self,
        groups: _VideoGroups,
        selected_records: list[_VideoRecord],
        preserved_records: list[_VideoRecord],
        categories: frozenset[StorageCleanupCategory],
    ) -> StorageKindResult:
        protected_keys = {r.thumbnail_key for r in preserved_records if r.thumbnail_key}
        all_referenced_keys = {r.thumbnail_key for r in groups.all_records if r.thumbnail_key}

        target_rows_by_key: dict[str, list[tuple[int, str]]] = {}
        for record in selected_records:
            if not record.thumbnail_key or record.thumbnail_key in protected_keys:
                continue
            target_rows_by_key.setdefault(record.thumbnail_key, []).append((record.video_id, record.thumbnail))

        with self._thumbnail_lock:
            disk_entries, directory_linked = _scan_thumbnail_directory(self._thumbnails)
            if directory_linked:
                skipped = max(
                    len(target_rows_by_key),
                    1 if StorageCleanupCategory.ORPHAN in categories else 0,
                )
                return StorageKindResult(skipped=skipped)

            orphan_keys = (
                {
                    key
                    for key, (path, _, _) in disk_entries.items()
                    if key not in all_referenced_keys and _is_app_thumbnail_name(path.name)
                }
                if StorageCleanupCategory.ORPHAN in categories
                else set()
            )
            all_target_keys = sorted(set(target_rows_by_key) | orphan_keys)

            cleaned = skipped = failed = reclaimed_bytes = 0
            cleared_rows: list[tuple[int, str]] = []
            try:
                for key in all_target_keys:
                    rows = target_rows_by_key.get(key, [])
                    entry = disk_entries.get(key)
                    if entry is None:
                        cleared_rows.extend(rows)
                        continue
                    path, _, _ = entry
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        cleared_rows.extend(rows)
                        continue
                    except OSError:
                        failed += 1
                        continue
                    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        skipped += 1
                        continue
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        cleared_rows.extend(rows)
                    except OSError:
                        failed += 1
                    else:
                        cleaned += 1
                        reclaimed_bytes += info.st_size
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
        groups: _VideoGroups,
        selected_records: list[_VideoRecord],
        preserved_records: list[_VideoRecord],
        categories: frozenset[StorageCleanupCategory],
    ) -> StorageKindResult:
        protected_hashes = {r.preview_hash for r in preserved_records}
        target_hashes = {r.preview_hash for r in selected_records if r.preview_hash not in protected_hashes}
        known_hashes = (
            {r.preview_hash for r in groups.all_records}
            if StorageCleanupCategory.ORPHAN in categories
            else None
        )
        outcome = self._seek_previews.clean_previews(target_hashes, known_hashes=known_hashes)
        return StorageKindResult(
            cleaned=outcome.cleaned,
            skipped=outcome.skipped,
            failed=outcome.failed,
            reclaimed_bytes=outcome.reclaimed_bytes,
        )

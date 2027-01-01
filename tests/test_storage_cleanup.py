"""AppCore 저장 공간 정리(AC-1~AC-5) 통합 테스트."""
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import threading
import time
from unittest.mock import patch

import numpy as np
import pytest

from my_video_manager.backup import apply_pending_backup_restore
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.duplicates import CleanupRequest
from my_video_manager.scene_index import SCENE_INDEX_FILE, SceneStoreClosed
from my_video_manager.seek_preview import PREVIEW_CACHE_SUFFIX, PreviewCache, preview_times
from my_video_manager.storage_cleanup import StorageCleanupCategory
from my_video_manager.web_library_data import thumbnail_url


class FakeMedia:
    def __init__(self, *, frame_count: int = 8):
        self.frame_count = frame_count
        self.captured_thumbnails: list[Path] = []
        self.preview_gate: threading.Event | None = None
        self.preview_entered: threading.Event | None = None
        self.capture_gate: threading.Event | None = None
        self.capture_entered: threading.Event | None = None

    def read(self, path: Path) -> MediaInfo:
        return MediaInfo(120.0, 'mp4', 1920, 1080)

    def capture(self, path: Path, destination: Path, seconds: float) -> None:
        if self.capture_entered is not None:
            self.capture_entered.set()
        if self.capture_gate is not None:
            self.capture_gate.wait(5)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b'\xff\xd8\xff\xe0' + path.name.encode('utf-8') * 32)
        self.captured_thumbnails.append(destination)

    def scene_frames(self, path: Path, *, start: float, interval: float, size: int, cancellation, hardware: bool):
        frame = bytes(size * size * 3)
        for index in range(self.frame_count):
            if cancellation.is_set():
                return
            yield start + index * interval, frame

    def capture_frames(self, path: Path, times, *, size: int, cancellation):
        for index, seconds in enumerate(times):
            if cancellation.is_set():
                return
            if index == 0 and self.preview_entered is not None:
                self.preview_entered.set()
            if self.preview_gate is not None:
                self.preview_gate.wait(5)
            if cancellation.is_set():
                return
            yield seconds, b'\xff\xd8\xff\xd9' + bytes(64)


class FakeSceneEncoder:
    def __init__(self, dim: int = 512, *, encode_gate: threading.Event | None = None,
                 encode_entered: threading.Event | None = None):
        self.dim = dim
        self.encode_gate = encode_gate
        self.encode_entered = encode_entered

    def prepare_images(self, acceleration: str) -> str:
        return 'cpu'

    def encode_images(self, pixels):
        if self.encode_entered is not None:
            self.encode_entered.set()
        if self.encode_gate is not None:
            self.encode_gate.wait(5)
        vec = np.zeros((1, self.dim), dtype=np.float32)
        vec[0, 0] = 1.0
        return vec

    def encode_text(self, query: str):
        vec = np.zeros(self.dim, dtype=np.float32)
        vec[0] = 1.0
        return vec


class FakeTrash:
    def prepare(self, path: Path):
        def move():
            path.unlink()
        return move


def _make_video(folder: Path, name: str, payload: bytes) -> Path:
    path = folder / name
    path.write_bytes(payload)
    return path


def _wait_until(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError('조건 대기 시간 초과')


def _index_videos(core: AppCore, video_ids: list[int]) -> None:
    before = core.scene_index_finished_count
    core.request_scene_index(video_ids)
    _wait_until(lambda: not core.scene_index_status().running
                and core.scene_index_finished_count >= before + len(video_ids))


def _write_preview(core: AppCore, fingerprint: str, duration: float = 120.0) -> Path:
    cache = PreviewCache(core.database.parent / 'previews')
    times = preview_times(duration)
    cache.save(fingerprint, times, {times[0]: b'\xff\xd8\xff\xd9' + b'P' * 512})
    return cache.path(fingerprint)


def _scene_disk_bytes(core: AppCore) -> int:
    base = core.database.parent / SCENE_INDEX_FILE
    total = 0
    for path in (base, Path(str(base) + '-wal')):
        if path.exists():
            total += path.stat().st_size
    return total


def _make_core(tmp_path: Path, *, media: FakeMedia | None = None,
               encoder: FakeSceneEncoder | None = None, trash=None) -> AppCore:
    return AppCore(
        database=tmp_path / 'data' / 'library.sqlite3',
        media=media or FakeMedia(),
        clock=lambda: datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        scene_encoder=encoder or FakeSceneEncoder(),
        trash=trash,
    )


def test_summary_classifies_mutually_exclusively_ignores_temps_and_never_creates_scene_db(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)

        _make_video(folder, 'kept.mp4', b'kept-video-' * 100)
        _make_video(folder, 'excluded_present.mp4', b'excl-present-' * 100)
        excluded_missing_path = _make_video(folder, 'excluded_missing.mp4', b'excl-missing-' * 100)
        missing_path = _make_video(folder, 'missing.mp4', b'missing-only-' * 100)
        core.scan()

        by_title = {v.title: v for v in core.videos()}
        core.exclude_video(by_title['excluded_present'].id)
        core.exclude_video(by_title['excluded_missing'].id)
        excluded_missing_path.unlink()
        missing_path.unlink()
        core.scan()

        assert not (core.database.parent / SCENE_INDEX_FILE).exists()
        summary_no_scene = core.storage_cleanup_summary()
        assert not (core.database.parent / SCENE_INDEX_FILE).exists()
        assert summary_no_scene.blocked_reason == ''

        thumbs_dir = core.database.parent / 'thumbnails'
        previews_dir = core.database.parent / 'previews'
        previews_dir.mkdir(exist_ok=True)

        orphan_hash = 'a' * 64
        orphan_thumb = thumbs_dir / f'{orphan_hash}.640.jpg'
        orphan_thumb.write_bytes(b'O' * 222)
        orphan_legacy = thumbs_dir / f'{"b" * 64}.jpg'
        orphan_legacy.write_bytes(b'L' * 333)
        orphan_restored = thumbs_dir / f'restored-{"c" * 32}.640.jpg'
        orphan_restored.write_bytes(b'R' * 444)

        (thumbs_dir / '.prefetch-deadbeef.jpg').write_bytes(b'T' * 500)
        (thumbs_dir / 'deadbeef.tmp.jpg').write_bytes(b'T' * 500)
        (thumbs_dir / 'notes.txt').write_bytes(b'user-note' * 50)
        (thumbs_dir / 'my_custom_cover.jpg').write_bytes(b'user-img' * 50)

        kept_preview = _write_preview(core, by_title['kept'].fingerprint)
        excl_preview = _write_preview(core, by_title['excluded_missing'].fingerprint)
        miss_preview = _write_preview(core, by_title['missing'].fingerprint)
        orphan_preview = _write_preview(core, f'v1:10:{orphan_hash}')
        (previews_dir / 'working.tmp').write_bytes(b'temp' * 100)
        (previews_dir / 'user-file.preview.zip').write_bytes(b'user' * 100)

        summary = core.storage_cleanup_summary()
        excluded_cat = summary.by_category(StorageCleanupCategory.EXCLUDED)
        orphan_cat = summary.by_category(StorageCleanupCategory.ORPHAN)
        missing_cat = summary.by_category(StorageCleanupCategory.MISSING)

        assert excluded_cat.target_count == 2
        assert missing_cat.target_count == 1
        assert excluded_cat.thumbnails.count == 2
        assert missing_cat.thumbnails.count == 1
        assert orphan_cat.thumbnails.count == 3
        assert orphan_cat.thumbnails.bytes == 222 + 333 + 444
        assert excluded_cat.previews.count == 1
        assert excluded_cat.previews.bytes == excl_preview.stat().st_size
        assert missing_cat.previews.count == 1
        assert missing_cat.previews.bytes == miss_preview.stat().st_size
        assert orphan_cat.previews.count == 1
        assert orphan_cat.previews.bytes == orphan_preview.stat().st_size
        assert kept_preview.exists()

        with pytest.raises(ValueError):
            core.clean_storage([])
        with pytest.raises(ValueError):
            core.clean_storage(['invalid'])

        result = core.clean_storage([StorageCleanupCategory.ORPHAN])
        assert result.thumbnails.cleaned == 3
        assert result.previews.cleaned == 1
        assert (thumbs_dir / '.prefetch-deadbeef.jpg').exists()
        assert (thumbs_dir / 'deadbeef.tmp.jpg').exists()
        assert (thumbs_dir / 'notes.txt').exists()
        assert (thumbs_dir / 'my_custom_cover.jpg').exists()
        assert (previews_dir / 'working.tmp').exists()
        assert (previews_dir / 'user-file.preview.zip').exists()
    finally:
        core.close()


def test_scene_index_cleanup_reclaims_disk_preserves_records_and_allows_reindex(tmp_path):
    media = FakeMedia(frame_count=80)
    core = _make_core(tmp_path, media=media, encoder=FakeSceneEncoder(dim=512))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        kept_path = _make_video(folder, 'kept.mp4', b'kept-scene-' * 128)
        ex1_path = _make_video(folder, 'ex1.mp4', b'ex1-scene-' * 128)
        ex2_path = _make_video(folder, 'ex2.mp4', b'ex2-scene-' * 128)
        core.scan()

        by_title = {v.title: v for v in core.videos()}
        kept_v, ex1_v, ex2_v = by_title['kept'], by_title['ex1'], by_title['ex2']

        tag = core.add_video_tag(ex1_v.id, '기억')
        core.add_video_tag(kept_v.id, '기억')
        core.playback.start(ex1_v.id, 10.0)
        core.playback.report(40.0)
        hl = core._highlights.add_point()
        core.update_highlight(hl.id, start=40.0, end=None, note='중요 장면')
        core.end_playback()
        core.create_series('시리즈A', (kept_v.id, ex1_v.id))

        _index_videos(core, [kept_v.id, ex1_v.id, ex2_v.id])
        assert core.scene_indexed_video_count() == 3

        core.exclude_video(ex1_v.id)
        core.exclude_video(ex2_v.id)

        summary = core.storage_cleanup_summary()
        excluded_cat = summary.by_category(StorageCleanupCategory.EXCLUDED)
        assert excluded_cat.scene_index.count == 2
        assert excluded_cat.scene_index.bytes > 0

        before_bytes = _scene_disk_bytes(core)
        result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        after_bytes = _scene_disk_bytes(core)

        assert result.scene_index.cleaned == 2
        assert after_bytes < before_bytes
        assert result.scene_index.reclaimed_bytes == before_bytes - after_bytes
        assert result.compaction_warning == ''

        core.prepare_scene_search()
        matches = core.scene_search('cat')
        assert {m.video_id for m in matches} == {kept_v.id}

        assert kept_path.exists() and ex1_path.exists() and ex2_path.exists()
        assert [t.id for t in core.video_tags(ex1_v.id)] == [tag.id]
        assert [h.note.text for h in core.highlights(ex1_v.id)] == ['중요 장면']
        assert len(core.viewings(ex1_v.id)) == 1
        core.restore_video(ex1_v.id)
        assert ex1_v.id in core.series_for_video(kept_v.id).video_ids
        assert core.scene_indexed_video_count() == 1

        _index_videos(core, [ex1_v.id])
        assert core.scene_indexed_video_count() == 2
    finally:
        core.close()


def test_scene_vacuum_failure_keeps_deleted_rows_and_reports_warning(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=10))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'v1.mp4', b'v1-data-' * 128)
        core.scan()
        vid = core.videos()[0].id
        _index_videos(core, [vid])
        core.exclude_video(vid)

        store = core._scenes.store()
        real_autocommit = store._run_autocommit

        def fail_vacuum(action):
            raise sqlite3.OperationalError('database or disk is full')

        with patch.object(store, '_run_autocommit', side_effect=fail_vacuum):
            result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert result.scene_index.cleaned == 1
        assert result.compaction_warning != ''
        assert core._scenes.indexed() == set()
        assert real_autocommit is not None
    finally:
        core.close()


def test_scene_cleanup_allows_concurrent_reads_during_vacuum(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=80), encoder=FakeSceneEncoder(dim=512))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'kept.mp4', b'kept-r-' * 128)
        _make_video(folder, 'excl.mp4', b'excl-r-' * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        _index_videos(core, [by_title['kept'].id, by_title['excl'].id])
        core.exclude_video(by_title['excl'].id)
        core.prepare_scene_search()

        store = core._scenes.store()
        entered, release = threading.Event(), threading.Event()
        real_autocommit = store._run_autocommit

        def observed_vacuum(action):
            def wrapped(db):
                in_vacuum = False

                def on_progress():
                    nonlocal in_vacuum
                    if not in_vacuum:
                        in_vacuum = True
                        entered.set()
                        release.wait(5)
                    return 0

                db.set_progress_handler(on_progress, 50)
                try:
                    return action(db)
                finally:
                    db.set_progress_handler(None, 0)

            return real_autocommit(wrapped)

        outcome = []
        with patch.object(store, '_run_autocommit', side_effect=observed_vacuum):
            worker = threading.Thread(
                target=lambda: outcome.append(core.clean_storage([StorageCleanupCategory.EXCLUDED]))
            )
            worker.start()
            assert entered.wait(5)
            assert store._compacting
            assert core.scene_indexed_video_count() == 1
            assert not core.scene_index_status().running
            matches = core.scene_search('cat')
            assert {m.video_id for m in matches} == {by_title['kept'].id}
            release.set()
            worker.join(5)
        assert len(outcome) == 1 and outcome[0].scene_index.cleaned == 1
        assert outcome[0].scene_index.reclaimed_bytes > 0
    finally:
        core.close()


def test_scene_cleanup_close_during_real_vacuum_does_not_hang_and_keeps_db_intact(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=120), encoder=FakeSceneEncoder(dim=512))
    folder = tmp_path / 'videos'
    folder.mkdir()
    core.add_watched_folder(folder)
    _make_video(folder, 'kept.mp4', b'kept-c-' * 128)
    _make_video(folder, 'excl.mp4', b'excl-c-' * 128)
    core.scan()
    by_title = {v.title: v for v in core.videos()}
    _index_videos(core, [by_title['kept'].id, by_title['excl'].id])
    core.exclude_video(by_title['excl'].id)

    store = core._scenes.store()
    entered, closed_called = threading.Event(), threading.Event()
    errors = []
    real_autocommit = store._run_autocommit

    def interruptible_vacuum(action):
        def wrapped(db):
            def on_progress():
                entered.set()
                closed_called.wait(5)
                time.sleep(0.02)
                return 0

            db.set_progress_handler(on_progress, 10)
            try:
                return action(db)
            finally:
                db.set_progress_handler(None, 0)

        return real_autocommit(wrapped)

    with patch.object(store, '_run_autocommit', side_effect=interruptible_vacuum):
        def run():
            try:
                core.clean_storage([StorageCleanupCategory.EXCLUDED])
            except SceneStoreClosed as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        assert entered.wait(5)
        start = time.monotonic()
        closed_called.set()
        store.close(timeout=0.05)
        worker.join(3)
        elapsed = time.monotonic() - start
    assert elapsed < 2.0
    assert any(isinstance(err, SceneStoreClosed) for err in errors)
    core.close()

    with sqlite3.connect(core.database.parent / SCENE_INDEX_FILE) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_scene_cleanup_preserves_similar_videos_and_near_duplicates_for_remaining_videos(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=20), encoder=FakeSceneEncoder(dim=512))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        for name in ('ex_tag1.mp4', 'ex_tag2.mp4', 'candidate.mp4', 'excluded.mp4'):
            _make_video(folder, name, f'sim-{name}-'.encode() * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        tag = core.add_video_tag(by_title['ex_tag1'].id, '고양이')
        core.add_video_tag(by_title['ex_tag2'].id, '고양이')
        _index_videos(core, [v.id for v in by_title.values()])
        core.exclude_video(by_title['excluded'].id)

        result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert result.scene_index.cleaned == 1

        similar = core.similar_videos(tag.id)
        assert similar is not None
        assert [c.video_id for c in similar.candidates()] == [by_title['candidate'].id]

        near = core.near_duplicates()
        assert near is not None and len(near.groups) == 1
        group_ids = {v.video_id for v in near.groups[0].videos}
        assert by_title['excluded'].id not in group_ids
        assert {by_title['ex_tag1'].id, by_title['ex_tag2'].id, by_title['candidate'].id} == group_ids
    finally:
        core.close()


def test_thumbnail_cleanup_legacy_restored_empty_paths_and_auto_regeneration(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'kept.mp4', b'thumb-kept-' * 128)
        _make_video(folder, 'excl.mp4', b'thumb-excl-' * 128)
        miss_path = _make_video(folder, 'miss.mp4', b'thumb-miss-' * 128)
        core.scan()

        by_title = {v.title: v for v in core.videos()}
        kept_v, excl_v, miss_v = by_title['kept'], by_title['excl'], by_title['miss']
        thumbs_dir = core.database.parent / 'thumbnails'

        legacy_name = f'{"d" * 64}.jpg'
        restored_name = f'restored-{"e" * 32}.640.jpg'
        (thumbs_dir / legacy_name).write_bytes(b'\xff\xd8\xff\xe0legacy')
        (thumbs_dir / restored_name).write_bytes(b'\xff\xd8\xff\xe0restored')
        excl_v.thumbnail.unlink(missing_ok=True)
        miss_v.thumbnail.unlink(missing_ok=True)
        with core._connect() as db:
            db.execute('UPDATE videos SET thumbnail = ? WHERE id = ?', (f'thumbnails/{legacy_name}', excl_v.id))
            db.execute('UPDATE videos SET thumbnail = ? WHERE id = ?', (f'thumbnails/{restored_name}', miss_v.id))

        core.exclude_video(excl_v.id)
        saved_miss_bytes = miss_path.read_bytes()
        miss_path.unlink()
        core.scan()

        result = core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.MISSING])
        assert result.thumbnails.cleaned == 2
        assert not (thumbs_dir / legacy_name).exists()
        assert not (thumbs_dir / restored_name).exists()
        assert kept_v.thumbnail.exists()

        reloaded_miss = core.video(miss_v.id)
        reloaded_excl = core.video(excl_v.id)
        assert reloaded_miss.thumbnail is None
        assert reloaded_excl.thumbnail is None
        assert thumbnail_url(reloaded_miss.id, reloaded_miss.thumbnail) is None

        assert core.duplicate_groups() == ()
        archive = core.create_backup(tmp_path / 'empty-thumb.zip', include_thumbnails=True).path
        assert archive.exists()

        core.restore_video(excl_v.id)
        miss_path.write_bytes(saved_miss_bytes)
        core.reconnect_video(miss_v.id, miss_path)

        cancel = threading.Event()
        for _ in range(5):
            step = core.fill_next_thumbnail(cancellation=cancel)
            if step.state == 'exhausted':
                break

        regen_excl = core.video(excl_v.id)
        regen_miss = core.video(miss_v.id)
        assert regen_excl.thumbnail is not None and regen_excl.thumbnail.name.endswith('.640.jpg')
        assert regen_excl.thumbnail.is_file()
        assert regen_miss.thumbnail is not None and regen_miss.thumbnail.name.endswith('.640.jpg')
        assert regen_miss.thumbnail.is_file()
    finally:
        core.close()


def test_shared_preview_is_kept_until_both_case_variants_are_excluded(tmp_path):
    core = _make_core(tmp_path)
    try:
        core.add_file(_make_video(tmp_path, 'a.mp4', b'a' * 128))
        core.add_file(_make_video(tmp_path, 'b.mp4', b'b' * 128))
        excluded, kept = core.videos()
        prefix, digest = excluded.fingerprint.rsplit(':', 1)
        uppercase = f'{prefix}:{digest.upper()}'
        with core._connect() as db:
            db.execute('UPDATE videos SET fingerprint = ? WHERE id = ?', (uppercase, kept.id))
        core.exclude_video(excluded.id)
        preview = _write_preview(core, uppercase)
        assert preview.name == digest + '.preview.zip'
        size = preview.stat().st_size

        category = StorageCleanupCategory.EXCLUDED
        assert core.storage_cleanup_summary().by_category(category).previews.count == 0
        assert core.clean_storage([category]).previews.cleaned == 0
        assert preview.is_file()

        core.exclude_video(kept.id)
        summary = core.storage_cleanup_summary().by_category(category).previews
        assert (summary.count, summary.bytes) == (1, size)
        result = core.clean_storage([category]).previews
        assert (result.cleaned, result.reclaimed_bytes) == (1, size)
        assert not preview.exists()
    finally:
        core.close()


def test_thumbnail_protected_by_kept_video_case_insensitively(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'kept.mp4', b'shared-k-' * 128)
        _make_video(folder, 'excl.mp4', b'shared-e-' * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        kept_v, excl_v = by_title['kept'], by_title['excl']

        shared_name = kept_v.thumbnail.name
        excl_v.thumbnail.unlink(missing_ok=True)
        with core._connect() as db:
            db.execute('UPDATE videos SET thumbnail = ? WHERE id = ?',
                       (f'thumbnails/{shared_name.upper()}', excl_v.id))
        core.exclude_video(excl_v.id)

        result = core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])
        assert result.thumbnails.cleaned == 0
        assert kept_v.thumbnail.exists()
    finally:
        core.close()


def test_thumbnail_partial_exception_still_clears_already_deleted_rows(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'a.mp4', b'part-a-' * 128)
        _make_video(folder, 'b.mp4', b'part-b-' * 128)
        core.scan()
        videos = sorted(core.videos(), key=lambda v: v.thumbnail.name.casefold())
        for v in videos:
            core.exclude_video(v.id)

        from my_video_manager.pinned_directory import PinnedFile

        real_delete = PinnedFile.delete
        unlinked = []

        def crash_on_second(self):
            if unlinked:
                raise RuntimeError('unexpected boom')
            unlinked.append(self.name)
            return real_delete(self)

        with patch.object(PinnedFile, 'delete', crash_on_second):
            with pytest.raises(RuntimeError, match='unexpected boom'):
                core.clean_storage([StorageCleanupCategory.EXCLUDED])

        assert len(unlinked) == 1
        assert not videos[0].thumbnail.exists()
        assert core.video(videos[0].id).thumbnail is None
        assert videos[1].thumbnail.exists()
        assert core.video(videos[1].id).thumbnail is not None
    finally:
        core.close()


def test_preview_cleanup_skips_safely_when_playing_fingerprint_is_pending(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'v1.mp4', b'pend-v1-' * 128)
        _make_video(folder, 'v2.mp4', b'pend-v2-' * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        v1, v2 = by_title['v1'], by_title['v2']
        p2 = _write_preview(core, v2.fingerprint)
        core.exclude_video(v2.id)

        source_entered, source_gate = threading.Event(), threading.Event()
        real_source = core._seek_previews._source

        def slow_source(video_id):
            source_entered.set()
            source_gate.wait(5)
            return real_source(video_id)

        with patch.object(core._seek_previews, '_source', side_effect=slow_source):
            core.playback.start(v1.id, 0.0)
            assert source_entered.wait(5)
            result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
            assert result.previews.cleaned == 0
            assert result.previews.skipped == 1
            assert p2.exists()
            source_gate.set()
            core.end_playback()
    finally:
        core.close()


def test_empty_thumbnail_survives_backup_restore_and_near_duplicates(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=10))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        p1 = _make_video(folder, 'n1.mp4', b'near-1-' * 128)
        _make_video(folder, 'n2.mp4', b'near-2-' * 128)
        core.scan()
        v1, v2 = core.videos()
        _index_videos(core, [v1.id, v2.id])

        raw_p1 = p1.read_bytes()
        p1.unlink()
        core.scan()
        core.clean_storage([StorageCleanupCategory.MISSING])
        assert core.video(v1.id).thumbnail is None
        p1.write_bytes(raw_p1)
        core.reconnect_video(v1.id, p1)
        _index_videos(core, [v1.id])

        found = core.near_duplicates()
        assert found is not None and len(found.groups) == 1
        assert any(video.thumbnail is None for video in found.groups[0].videos)

        from test_backup import ownership
        archive = core.create_backup(tmp_path / 'roundtrip.zip', include_thumbnails=True).path
        v2.thumbnail.write_bytes(b'\xff\xd8\xff\xe0colliding-different-bytes')
        core.request_backup_restore(archive)
        core.close()
        with ownership(core.database) as instance:
            restore_result = apply_pending_backup_restore(core.database, instance=instance)
        assert restore_result.status == 'applied'
    finally:
        core.close()


def test_reclassification_inside_lock_protects_restored_video(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'v1.mp4', b'reclass-' * 128)
        core.scan()
        vid = core.videos()[0]
        core.exclude_video(vid.id)

        summary = core.storage_cleanup_summary()
        assert summary.by_category(StorageCleanupCategory.EXCLUDED).thumbnails.count == 1

        core.restore_video(vid.id)
        result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert result.thumbnails.cleaned == 0
        assert vid.thumbnail.exists()
    finally:
        core.close()


def test_preview_cleanup_protects_playing_and_prevents_dying_worker_resurrection(tmp_path):
    entered, gate = threading.Event(), threading.Event()
    media = FakeMedia()
    media.preview_entered = entered
    media.preview_gate = gate
    core = _make_core(tmp_path, media=media)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'v1.mp4', b'prev-v1-' * 128)
        _make_video(folder, 'v2.mp4', b'prev-v2-' * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        v1, v2 = by_title['v1'], by_title['v2']

        p1 = _write_preview(core, v1.fingerprint)
        p2 = _write_preview(core, v2.fingerprint)

        core.playback.start(v1.id, 0.0)
        assert entered.wait(5)
        core.exclude_video(v2.id)

        result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert result.previews.cleaned == 1
        assert not p2.exists()
        assert p1.exists()

        core.end_playback()
        core.exclude_video(v1.id)
        result2 = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert result2.previews.cleaned == 1
        assert not p1.exists()

        gate.set()
        time.sleep(0.15)
        assert not p1.exists()

        media.preview_entered = None
        media.preview_gate = None
        core.restore_video(v1.id)
        core.playback.start(v1.id, 0.0)
        _wait_until(lambda: p1.exists())
        core.end_playback()
    finally:
        gate.set()
        core.close()


def test_blocking_mutual_exclusion_for_scan_duplicates_scenes_and_backup(tmp_path):
    encode_entered, encode_gate = threading.Event(), threading.Event()
    core = _make_core(tmp_path, encoder=FakeSceneEncoder(encode_gate=encode_gate, encode_entered=encode_entered),
                      trash=FakeTrash())
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        p1 = _make_video(folder, 'v1.mp4', b'block-v1-' * 128)
        p2 = _make_video(folder, 'v2.mp4', b'block-v2-' * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        core.exclude_video(by_title['v2'].id)

        core.request_scene_index([by_title['v1'].id])
        assert encode_entered.wait(5)
        assert core.storage_cleanup_summary().blocked_reason != ''
        with pytest.raises(ValueError):
            core.clean_storage([StorageCleanupCategory.EXCLUDED])
        core.stop_scene_index()
        encode_gate.set()
        _wait_until(lambda: not core.scene_index_status().running)
        assert core.storage_cleanup_summary().blocked_reason == ''

        scan_entered, scan_gate = threading.Event(), threading.Event()
        real_read = core._library.scan

        def slow_scan(*args, **kwargs):
            scan_entered.set()
            scan_gate.wait(5)
            return real_read(*args, **kwargs)

        with patch.object(core._library, 'scan', side_effect=slow_scan):
            t = threading.Thread(target=core.scan)
            t.start()
            assert scan_entered.wait(5)
            assert '검사' in core.storage_cleanup_summary().blocked_reason
            with pytest.raises(ValueError):
                core.clean_storage([StorageCleanupCategory.EXCLUDED])
            scan_gate.set()
            t.join(5)

        backup_entered, backup_gate = threading.Event(), threading.Event()
        from my_video_manager import backup as backup_mod
        real_create = backup_mod.create_backup

        def slow_backup(*args, **kwargs):
            backup_entered.set()
            backup_gate.wait(5)
            return real_create(*args, **kwargs)

        with patch.object(backup_mod, 'create_backup', side_effect=slow_backup):
            t = threading.Thread(target=lambda: core.create_backup(tmp_path / 'b.zip'))
            t.start()
            assert backup_entered.wait(5)
            assert '백업' in core.storage_cleanup_summary().blocked_reason
            with pytest.raises(ValueError):
                core.clean_storage([StorageCleanupCategory.EXCLUDED])
            backup_gate.set()
            t.join(5)

        clean_entered, clean_gate = threading.Event(), threading.Event()
        real_scan_entries = core._seek_previews.scan_entries

        def slow_clean(*args, **kwargs):
            clean_entered.set()
            clean_gate.wait(5)
            return real_scan_entries(*args, **kwargs)

        with patch.object(core._seek_previews, 'scan_entries', side_effect=slow_clean):
            t = threading.Thread(target=lambda: core.clean_storage([StorageCleanupCategory.EXCLUDED]))
            t.start()
            assert clean_entered.wait(5)
            with pytest.raises(ValueError):
                core.create_backup(tmp_path / 'during.zip')
            with pytest.raises(ValueError):
                core.request_scene_index([by_title['v1'].id])
            with pytest.raises(ValueError):
                core.clean_duplicates(CleanupRequest(by_title['v1'].id, (p1,), (p2,)))
            clean_gate.set()
            t.join(5)
    finally:
        encode_gate.set()
        core.close()


def test_links_are_skipped_and_partial_failures_do_not_abort_cleanup(tmp_path, make_directory_link):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'e1.mp4', b'link-e1-' * 128)
        _make_video(folder, 'e2.mp4', b'link-e2-' * 128)
        _make_video(folder, 'e3.mp4', b'link-e3-' * 128)
        core.scan()
        videos = list(core.videos())
        for v in videos:
            core.exclude_video(v.id)

        from my_video_manager.pinned_directory import PinnedFile

        hardlink_copy = tmp_path / 'external_hardlink.jpg'
        os.link(videos[0].thumbnail, hardlink_copy)
        real_delete = PinnedFile.delete
        fail_target_name = videos[1].thumbnail.name.casefold()
        intercepted = []

        def failing_delete(self):
            if self.name.casefold() == fail_target_name:
                intercepted.append(self.name)
                raise PermissionError('locked by another process')
            return real_delete(self)

        with patch.object(PinnedFile, 'delete', failing_delete):
            result = core.clean_storage([StorageCleanupCategory.EXCLUDED])

        assert len(intercepted) == 1
        assert result.thumbnails.skipped == 1
        assert result.thumbnails.failed == 1
        assert result.thumbnails.cleaned == 1
        assert videos[0].thumbnail.exists() and core.video(videos[0].id).thumbnail is not None
        assert videos[1].thumbnail.exists() and core.video(videos[1].id).thumbnail is not None
        assert not videos[2].thumbnail.exists() and core.video(videos[2].id).thumbnail is None
    finally:
        core.close()

    core2 = _make_core(tmp_path / 'linked')
    try:
        folder2 = tmp_path / 'linked' / 'videos'
        folder2.mkdir()
        core2.add_watched_folder(folder2)
        _make_video(folder2, 'x.mp4', b'dir-link-' * 128)
        core2.scan()
        vx = core2.videos()[0]
        core2.exclude_video(vx.id)

        shared_thumbs = tmp_path / 'shared_thumbs'
        shared_thumbs.mkdir()
        moved_thumb = shared_thumbs / vx.thumbnail.name
        vx.thumbnail.replace(moved_thumb)
        thumbs_dir = core2.database.parent / 'thumbnails'
        thumbs_dir.rmdir()
        make_directory_link(thumbs_dir, shared_thumbs)

        shared_previews = tmp_path / 'shared_previews'
        shared_previews.mkdir()
        preview_file = shared_previews / (vx.fingerprint.split(':')[-1] + PREVIEW_CACHE_SUFFIX)
        preview_file.write_bytes(b'zipdata')
        make_directory_link(core2.database.parent / 'previews', shared_previews)

        res = core2.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])
        assert res.thumbnails.cleaned == 0 and res.thumbnails.skipped >= 1
        assert res.previews.cleaned == 0 and res.previews.skipped >= 1
        assert moved_thumb.exists()
        assert preview_file.exists()
        assert core2.video(vx.id).thumbnail is not None
    finally:
        core2.close()


def test_r1_backfill_overlap_preserves_upgraded_thumbnail_during_orphan_cleanup(tmp_path):
    media = FakeMedia()
    core = _make_core(tmp_path, media=media)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'excl.mp4', b'r1-excl-' * 128)
        _make_video(folder, 'kept.mp4', b'r1-kept-' * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        excl_v, kept_v = by_title['excl'], by_title['kept']
        thumbs_dir = core.database.parent / 'thumbnails'

        legacy_name = f"{kept_v.fingerprint.split(':')[-1]}.jpg"
        (thumbs_dir / legacy_name).write_bytes(b'\xff\xd8\xff\xe0legacy-kept')
        kept_v.thumbnail.unlink(missing_ok=True)
        with core._connect() as db:
            db.execute('UPDATE videos SET thumbnail = ? WHERE id = ?', (f'thumbnails/{legacy_name}', kept_v.id))
        core.exclude_video(excl_v.id)

        capture_entered, capture_gate = threading.Event(), threading.Event()
        media.capture_entered = capture_entered
        media.capture_gate = capture_gate
        cancel = threading.Event()

        backfill_res = []
        clean_res = []
        t_backfill = threading.Thread(
            target=lambda: backfill_res.append(core.fill_next_thumbnail(cancellation=cancel))
        )
        t_clean = threading.Thread(
            target=lambda: clean_res.append(
                core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])
            )
        )
        t_backfill.start()
        assert capture_entered.wait(5)
        t_clean.start()
        time.sleep(0.15)
        capture_gate.set()
        t_backfill.join(5)
        t_clean.join(5)

        assert backfill_res and backfill_res[0].state == 'completed'
        assert clean_res
        reloaded_kept = core.video(kept_v.id)
        assert reloaded_kept.thumbnail is not None
        assert reloaded_kept.thumbnail.name.endswith('.640.jpg')
        assert reloaded_kept.thumbnail.is_file()
    finally:
        media.capture_gate = None
        core.close()


def test_r2_ui_library_actions_do_not_block_during_vacuum_or_backfill_and_restored_video_is_protected(tmp_path):
    media = FakeMedia(frame_count=20)
    core = _make_core(tmp_path, media=media)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'excl1.mp4', b'r2-e1-' * 128)
        _make_video(folder, 'excl2.mp4', b'r2-e2-' * 128)
        _make_video(folder, 'kept.mp4', b'r2-k-' * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        excl1, excl2, kept = by_title['excl1'], by_title['excl2'], by_title['kept']
        _index_videos(core, [excl1.id, kept.id])
        core.exclude_video(excl1.id)
        core.exclude_video(excl2.id)

        store = core._scenes.store()
        vac_entered, vac_gate = threading.Event(), threading.Event()
        real_autocommit = store._run_autocommit

        def paused_vacuum(action):
            vac_entered.set()
            vac_gate.wait(5)
            return real_autocommit(action)

        with patch.object(store, '_run_autocommit', side_effect=paused_vacuum):
            t_clean = threading.Thread(target=lambda: core.clean_storage([StorageCleanupCategory.EXCLUDED]))
            t_clean.start()
            assert vac_entered.wait(5)

            ui_done = threading.Event()
            def ui_actions():
                core.restore_video(excl2.id)
                core.rename_video(kept.id, '이름 바꿈')
                core.set_minimum_duration(30.0)
                ui_done.set()

            t_ui = threading.Thread(target=ui_actions)
            t_ui.start()
            finished_before_release = ui_done.wait(1.5)
            vac_gate.set()
            t_ui.join(5)
            t_clean.join(5)
            assert finished_before_release, 'VACUUM 중 화면 스레드 라이브러리 동작이 멈추지 않고 먼저 돌아와야 한다'

        thumbs_dir = core.database.parent / 'thumbnails'
        legacy_name = f"{kept.fingerprint.split(':')[-1]}.jpg"
        (thumbs_dir / legacy_name).write_bytes(b'\xff\xd8\xff\xe0legacy-r2')
        kept.thumbnail.unlink(missing_ok=True)
        with core._connect() as db:
            db.execute('UPDATE videos SET thumbnail = ? WHERE id = ?', (f'thumbnails/{legacy_name}', kept.id))
        core.exclude_video(excl2.id)

        cap_entered, cap_gate = threading.Event(), threading.Event()
        media.capture_entered = cap_entered
        media.capture_gate = cap_gate
        cancel = threading.Event()
        t_backfill = threading.Thread(target=lambda: core.fill_next_thumbnail(cancellation=cancel))
        t_clean2 = threading.Thread(
            target=lambda: core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])
        )
        t_backfill.start()
        assert cap_entered.wait(5)
        t_clean2.start()
        time.sleep(0.15)

        restore_done = threading.Event()
        t_restore = threading.Thread(target=lambda: (core.restore_video(excl2.id), restore_done.set()))
        t_restore.start()
        restored_before_release = restore_done.wait(1.5)
        cap_gate.set()
        t_restore.join(5)
        t_backfill.join(5)
        t_clean2.join(5)
        assert restored_before_release, '백필 캡처 대기 중에도 restore_video가 멈추지 않고 돌아와야 한다'
        assert core.video(excl2.id).thumbnail is not None and core.video(excl2.id).thumbnail.is_file()
    finally:
        media.capture_gate = None
        core.close()


def test_r3_busy_wal_checkpoint_reports_compaction_warning_and_keeps_deletions(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=40))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'kept.mp4', b'r3-k-' * 128)
        _make_video(folder, 'excl.mp4', b'r3-e-' * 128)
        core.scan()
        by_title = {v.title: v for v in core.videos()}
        _index_videos(core, [by_title['kept'].id, by_title['excl'].id])
        core.exclude_video(by_title['excl'].id)

        scene_db = core.database.parent / SCENE_INDEX_FILE
        reader = sqlite3.connect(scene_db, isolation_level=None)
        try:
            reader.execute('BEGIN')
            assert reader.execute('SELECT COUNT(*) FROM scene_videos').fetchone()[0] == 2
            result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        finally:
            reader.execute('ROLLBACK')
            reader.close()

        assert result.scene_index.cleaned == 1
        assert result.compaction_warning != ''
        assert core.scene_indexed_video_count() == 1
    finally:
        core.close()


def test_r4_scene_index_estimated_bytes_matches_actual_reclaimed_within_ratio(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=300), encoder=FakeSceneEncoder(dim=512))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        for idx in range(4):
            _make_video(folder, f'v{idx}.mp4', f'r4-video-{idx}-'.encode() * 128)
        core.scan()
        videos = list(core.videos())
        _index_videos(core, [v.id for v in videos])
        core.exclude_video(videos[0].id)
        core.exclude_video(videos[1].id)

        summary = core.storage_cleanup_summary()
        estimated = summary.by_category(StorageCleanupCategory.EXCLUDED).scene_index.bytes
        scene_db = core.database.parent / SCENE_INDEX_FILE
        with sqlite3.connect(scene_db) as db:
            page_size = db.execute('PRAGMA page_size').fetchone()[0]
            page_count = db.execute('PRAGMA page_count').fetchone()[0]
            freelist = db.execute('PRAGMA freelist_count').fetchone()[0]
        used_bytes = (page_count - freelist) * page_size
        assert estimated <= used_bytes

        result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        actual = result.scene_index.reclaimed_bytes
        assert actual > 0
        ratio = estimated / actual
        assert 0.7 <= ratio <= 1.4, f'estimated={estimated}, actual={actual}, ratio={ratio:.3f}'
    finally:
        core.close()


def test_r2_restored_video_between_thumbnail_batches_is_protected(tmp_path):
    import my_video_manager.storage_cleanup as storage_cleanup_mod
    from my_video_manager.storage_cleanup import THUMBNAIL_BATCH_SIZE

    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        count = THUMBNAIL_BATCH_SIZE + 6
        for idx in range(count):
            _make_video(folder, f'b{idx:03d}.mp4', f'batch-video-{idx:03d}-'.encode() * 128)
        core.scan()
        videos = sorted(core.videos(), key=lambda v: v.thumbnail.name.casefold())
        for v in videos:
            core.exclude_video(v.id)
        victim_in_second_batch = videos[-1]

        restored = threading.Event()
        real_sleep = storage_cleanup_mod.time.sleep

        def restore_between_batches(seconds):
            if not restored.is_set():
                def do_restore():
                    core.restore_video(victim_in_second_batch.id)
                    restored.set()

                t = threading.Thread(target=do_restore)
                t.start()
                assert restored.wait(5), '배치 사이에서 restore_video가 잠금을 기다리지 않고 끝나야 한다'
                t.join(timeout=5)
            real_sleep(seconds)

        with patch.object(storage_cleanup_mod.time, 'sleep', restore_between_batches):
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED])

        assert restored.is_set()
        reloaded = core.video(victim_in_second_batch.id)
        assert not reloaded.excluded
        assert reloaded.thumbnail is not None and reloaded.thumbnail.is_file()
        assert res.thumbnails.cleaned == count - 1
    finally:
        core.close()


def test_r6_corrupted_scene_index_still_summarizes_and_cleans_thumbnails_and_previews(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'excl.mp4', b'r6-excl-' * 128)
        core.scan()
        excl_v = core.videos()[0]
        excl_preview = _write_preview(core, excl_v.fingerprint)
        core.exclude_video(excl_v.id)

        scene_db = core.database.parent / SCENE_INDEX_FILE
        corrupt_payload = b'not-a-valid-sqlite-database-file'
        scene_db.write_bytes(corrupt_payload)

        summary = core.storage_cleanup_summary()
        assert summary.scene_index_warning != ''
        assert 'file is not a database' not in summary.scene_index_warning
        assert summary.by_category(StorageCleanupCategory.EXCLUDED).thumbnails.count == 1
        assert summary.by_category(StorageCleanupCategory.EXCLUDED).previews.count == 1
        assert scene_db.read_bytes() == corrupt_payload

        result = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert result.thumbnails.cleaned == 1
        assert result.previews.cleaned == 1
        assert result.scene_index.failed == 1
        assert result.compaction_warning != ''
        assert 'file is not a database' not in result.compaction_warning
        assert not excl_v.thumbnail.exists()
        assert not excl_preview.exists()
        assert scene_db.read_bytes() == corrupt_payload
    finally:
        core.close()


def test_r2_restored_video_between_scene_batches_is_protected(tmp_path):
    import my_video_manager.storage_cleanup as storage_cleanup_mod

    core = _make_core(tmp_path, media=FakeMedia(frame_count=10))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        for idx in range(4):
            _make_video(folder, f's{idx:02d}.mp4', f'scene-batch-{idx:02d}-'.encode() * 128)
        core.scan()
        videos = sorted(core.videos(), key=lambda v: v.fingerprint)
        _index_videos(core, [v.id for v in videos])
        for v in videos:
            core.exclude_video(v.id)
        victim = videos[-1]

        restored = threading.Event()
        real_sleep = storage_cleanup_mod.time.sleep

        def restore_between_batches(seconds):
            if not restored.is_set():
                def do_restore():
                    core.restore_video(victim.id)
                    restored.set()

                t = threading.Thread(target=do_restore)
                t.start()
                assert restored.wait(5), '장면 색인 묶음 사이에서 restore_video가 잠금을 기다리지 않고 끝나야 한다'
                t.join(timeout=5)
            real_sleep(seconds)

        with (
            patch.object(storage_cleanup_mod, '_BATCH_TIME_BUDGET_SECONDS', 0),
            patch.object(storage_cleanup_mod.time, 'sleep', restore_between_batches),
        ):
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED])

        assert restored.is_set(), '장면 색인 정리가 묶음 사이에서 잠금을 풀고 양보해야 한다'
        assert not core.video(victim.id).excluded
        assert victim.fingerprint in core._scenes.indexed()
        assert res.scene_index.cleaned == 3
    finally:
        core.close()


def test_fix2_scene_cleanup_partial_error_keeps_cleaned_and_library_error_is_not_masked(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=20))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        for idx in range(3):
            _make_video(folder, f'p{idx:02d}.mp4', f'partial-scene-{idx:02d}-'.encode() * 128)
        core.scan()
        videos = sorted(core.videos(), key=lambda v: v.fingerprint)
        _index_videos(core, [v.id for v in videos])
        for v in videos:
            core.exclude_video(v.id)

        real_forget = core._scenes.forget_fingerprints
        calls = 0

        def fail_on_second_batch(fps):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise sqlite3.DatabaseError('database disk image is malformed')
            return real_forget(fps)

        with patch.object(core._scenes, 'forget_fingerprints', side_effect=fail_on_second_batch):
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED])

        assert calls >= 2
        assert res.scene_index.cleaned >= 1
        assert res.scene_index.failed == 1
        assert res.compaction_warning != ''
        assert 'malformed' not in res.compaction_warning

        real_classify = core._storage_cleanup._classify_videos
        classify_calls = 0

        def fail_first_classify():
            nonlocal classify_calls
            classify_calls += 1
            if classify_calls == 1:
                raise sqlite3.OperationalError('library database is locked')
            return real_classify()

        with patch.object(core._storage_cleanup, '_classify_videos', side_effect=fail_first_classify):
            with pytest.raises(sqlite3.OperationalError, match='library database is locked'):
                core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert classify_calls == 1
    finally:
        core.close()


def _interleave_action(action, wait_seconds: float = 0.25) -> threading.Thread:
    done = threading.Event()
    thread = threading.Thread(target=lambda: (action(), done.set()))
    thread.start()
    done.wait(wait_seconds)
    return thread


def test_scene_index_delete_holds_location_lock_against_concurrent_restore(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=10))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'a.mp4', b'race-scene-' * 128)
        core.scan()
        video = core.videos()[0]
        _index_videos(core, [video.id])
        core.exclude_video(video.id)

        real_forget = core._scenes.forget_fingerprints
        threads: list[threading.Thread] = []
        excluded_at_delete: list[bool] = []

        def forget_with_restore(fps):
            threads.append(_interleave_action(lambda: core.restore_video(video.id)))
            excluded_at_delete.append(core.video(video.id).excluded)
            return real_forget(fps)

        with patch.object(core._scenes, 'forget_fingerprints', side_effect=forget_with_restore):
            core.clean_storage([StorageCleanupCategory.EXCLUDED])

        for thread in threads:
            thread.join(timeout=5)
        assert excluded_at_delete == [True]
        assert not core.video(video.id).excluded
    finally:
        core.close()


def test_orphan_thumbnail_delete_holds_location_lock_against_concurrent_add_file(tmp_path):
    from my_video_manager.library import _fingerprint

    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        path = _make_video(folder, 'n.mp4', b'race-thumb-' * 128)
        name = _fingerprint(path).split(':')[-1] + '.640.jpg'
        thumbs = core.database.parent / 'thumbnails'
        thumbs.mkdir(exist_ok=True)
        (thumbs / name).write_bytes(b'\xff\xd8\xff\xe0old')

        from my_video_manager.pinned_directory import PinnedFile

        real_delete = PinnedFile.delete
        threads: list[threading.Thread] = []

        def delete_with_add_file(self):
            if self.name.casefold() == name.casefold() and not threads:
                threads.append(_interleave_action(lambda: core.add_file(path)))
            return real_delete(self)

        with patch.object(PinnedFile, 'delete', delete_with_add_file):
            core.clean_storage([StorageCleanupCategory.ORPHAN])

        assert len(threads) == 1
        for thread in threads:
            thread.join(timeout=5)
        video = core.videos()[0]
        while core.fill_next_thumbnail(cancellation=threading.Event()).state not in ('exhausted', 'unknown'):
            pass
        reloaded = core.video(video.id)
        assert reloaded.thumbnail is not None and reloaded.thumbnail.is_file()
    finally:
        core.close()


def test_preview_delete_holds_location_lock_against_concurrent_restore(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'p.mp4', b'race-preview-' * 128)
        core.scan()
        video = core.videos()[0]
        _write_preview(core, video.fingerprint)
        core.exclude_video(video.id)

        real_clean = core._seek_previews.clean_preview_hashes
        threads: list[threading.Thread] = []
        excluded_at_delete: list[bool] = []

        def clean_with_restore(hashes):
            threads.append(_interleave_action(lambda: core.restore_video(video.id)))
            excluded_at_delete.append(core.video(video.id).excluded)
            return real_clean(hashes)

        with patch.object(core._seek_previews, 'clean_preview_hashes', side_effect=clean_with_restore):
            core.clean_storage([StorageCleanupCategory.EXCLUDED])

        for thread in threads:
            thread.join(timeout=5)
        assert excluded_at_delete == [True]
        assert not core.video(video.id).excluded
    finally:
        core.close()


def test_scene_cleanup_restores_wal_autocheckpoint_after_success_and_error(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=10))
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        for idx in range(2):
            _make_video(folder, f'w{idx}.mp4', f'wal-auto-{idx}-'.encode() * 128)
        core.scan()
        videos = sorted(core.videos(), key=lambda v: v.fingerprint)
        _index_videos(core, [v.id for v in videos])
        for v in videos:
            core.exclude_video(v.id)

        store = core._scenes.store()
        with store._connections() as db:
            initial_cp = int(db.execute('PRAGMA wal_autocheckpoint').fetchone()[0])
        assert initial_cp > 0

        during_forget: list[int] = []
        real_forget = core._scenes.forget_fingerprints

        def capture_cp(fps):
            with store._connections() as db:
                during_forget.append(int(db.execute('PRAGMA wal_autocheckpoint').fetchone()[0]))
            return real_forget(fps)

        with patch.object(core._scenes, 'forget_fingerprints', side_effect=capture_cp):
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert res.scene_index.cleaned == 2
        assert during_forget and all(val == 0 for val in during_forget)
        with store._connections() as db:
            assert int(db.execute('PRAGMA wal_autocheckpoint').fetchone()[0]) == initial_cp

        core.restore_video(videos[0].id)
        _index_videos(core, [videos[0].id])
        core.exclude_video(videos[0].id)

        with patch.object(
            core._scenes,
            'forget_fingerprints',
            side_effect=sqlite3.DatabaseError('database disk image is malformed'),
        ):
            err_res = core.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert err_res.scene_index.failed == 1
        with store._connections() as db:
            assert int(db.execute('PRAGMA wal_autocheckpoint').fetchone()[0]) == initial_cp
    finally:
        core.close()


def _seed_bulk_excluded_videos(core: AppCore, count: int) -> tuple[list[str], list[str]]:
    import hashlib

    hexes = [hashlib.sha256(f'bulk-{i}'.encode()).hexdigest() for i in range(count)]
    fps = [f'v1:{i}:{h}' for i, h in enumerate(hexes)]
    with core._connect() as db:
        db.executemany(
            'INSERT INTO videos (fingerprint, title, duration, format, thumbnail, registered_at, excluded) '
            "VALUES (?, ?, 60.0, 'mp4', ?, '2026-01-01T00:00:00+00:00', 1)",
            [(fp, fp, f'thumbnails/{h}.640.jpg') for fp, h in zip(fps, hexes)],
        )
        db.executemany(
            'INSERT INTO locations (path, video_id, size, mtime_ns) '
            'SELECT ?, id, 1, 1 FROM videos WHERE fingerprint = ?',
            [(f'C:/bulk/{h}.mp4', fp) for fp, h in zip(fps, hexes)],
        )
    return fps, hexes


def test_storage_cleanup_db_work_scales_linearly_across_scenes_thumbnails_and_previews(tmp_path):
    from contextlib import nullcontext
    from my_video_manager.scene_index import SceneCompactionOutcome
    from my_video_manager.seek_preview import PreviewCleanupOutcome

    def measure_ops(case_name: str, count: int, kind: str) -> int:
        core = _make_core(tmp_path / f'{case_name}_{kind}_{count}')
        try:
            fps, hexes = _seed_bulk_excluded_videos(core, count)
            with core._connect() as db:
                conn = db
                ticks = 0

                def count_op():
                    nonlocal ticks
                    ticks += 1
                    return 0

                conn.set_progress_handler(count_op, 10)
            try:
                if kind == 'scene':
                    with (
                        patch.object(core._scenes, 'storage_disk_bytes', return_value=0),
                        patch.object(core._scenes, 'storage_fingerprints', return_value=set(fps)),
                        patch.object(core._scenes, 'defer_storage_autocheckpoint', side_effect=nullcontext),
                        patch.object(core._scenes, 'forget_fingerprints', side_effect=lambda batch: len(batch)),
                        patch.object(core._scenes, 'compact_storage', return_value=SceneCompactionOutcome()),
                        patch.object(core._seek_previews, 'scan_entries', return_value=({}, set(), False)),
                    ):
                        with core._connect() as db:
                            db.execute("UPDATE videos SET thumbnail = ''")
                        ticks = 0
                        res = core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])
                    assert res.scene_index.cleaned == count
                elif kind == 'thumb':
                    with (
                        patch.object(core._scenes, 'storage_fingerprints', return_value=set()),
                        patch.object(core._seek_previews, 'scan_entries', return_value=({}, set(), False)),
                    ):
                        ticks = 0
                        core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])
                else:
                    cleanable = {h: 1 for h in hexes}
                    with (
                        patch.object(core._scenes, 'storage_fingerprints', return_value=set()),
                        patch.object(core._seek_previews, 'scan_entries', return_value=(cleanable, set(), False)),
                        patch.object(
                            core._seek_previews,
                            'clean_preview_hashes',
                            side_effect=lambda batch: PreviewCleanupOutcome(cleaned=len(batch)),
                        ),
                    ):
                        with core._connect() as db:
                            db.execute("UPDATE videos SET thumbnail = ''")
                        ticks = 0
                        res = core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])
                    assert res.previews.cleaned == count
                return ticks
            finally:
                conn.set_progress_handler(None, 0)
        finally:
            core.close()

    for kind in ('scene', 'thumb', 'preview'):
        ops_small = measure_ops('linear', 300, kind)
        ops_large = measure_ops('linear', 1200, kind)
        assert ops_small > 0
        ratio = ops_large / ops_small
        assert ratio < 8.0, f'{kind}: ops_300={ops_small}, ops_1200={ops_large}, ratio={ratio:.2f}'


def test_storage_cleanup_5000_excluded_videos_finishes_within_budget(tmp_path):
    from contextlib import nullcontext
    from my_video_manager.scene_index import SceneCompactionOutcome
    from my_video_manager.seek_preview import PreviewCleanupOutcome

    core = _make_core(tmp_path)
    try:
        fps, hexes = _seed_bulk_excluded_videos(core, 5000)
        cleanable_previews = {h: 1 for h in hexes}

        started = time.perf_counter()
        with (
            patch.object(core._scenes, 'storage_disk_bytes', return_value=0),
            patch.object(core._scenes, 'storage_fingerprints', return_value=set(fps)),
            patch.object(core._scenes, 'defer_storage_autocheckpoint', side_effect=nullcontext),
            patch.object(core._scenes, 'forget_fingerprints', side_effect=lambda batch: len(batch)),
            patch.object(core._scenes, 'compact_storage', return_value=SceneCompactionOutcome()),
            patch.object(core._seek_previews, 'scan_entries', return_value=(cleanable_previews, set(), False)),
            patch.object(
                core._seek_previews,
                'clean_preview_hashes',
                side_effect=lambda batch: PreviewCleanupOutcome(cleaned=len(batch)),
            ),
        ):
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])
        elapsed = time.perf_counter() - started

        assert res.scene_index.cleaned == 5000
        assert res.previews.cleaned == 5000
        assert all(video.thumbnail is None for video in core.excluded_videos())
        assert elapsed < 90.0, f'5000편 정리 시간 초과: {elapsed:.2f}s'
    finally:
        core.close()


def test_newly_added_video_between_batches_protects_remaining_orphan_caches(tmp_path):
    import my_video_manager.storage_cleanup as storage_cleanup_mod
    from my_video_manager.library import _fingerprint
    from my_video_manager.storage_cleanup import PREVIEW_BATCH_SIZE, THUMBNAIL_BATCH_SIZE

    def run_for_kind(kind: str) -> None:
        core = _make_core(tmp_path / f'late_{kind}', media=FakeMedia(frame_count=6))
        try:
            folder = tmp_path / f'late_{kind}_videos'
            folder.mkdir()
            late_path = _make_video(folder, f'late_{kind}.mp4', f'late-orphan-{kind}-'.encode() * 128)
            late_fp = _fingerprint(late_path)
            late_hex = late_fp.split(':')[-1].lower()
            late_thumb = None
            late_preview = None

            if kind == 'scene':
                scene_store = core._scenes.store()
                vec = np.ones((1, 512), dtype=np.float32)
                for fp in (f'v1:10:{0:064x}', f'v1:10:{1:064x}', late_fp):
                    scene_store.append(fp, [0.0], vec, 2.0)
                    scene_store.finish(fp, 2.0)
            elif kind == 'thumb':
                thumbs_dir = core.database.parent / 'thumbnails'
                thumbs_dir.mkdir(exist_ok=True)
                for idx in range(THUMBNAIL_BATCH_SIZE + 2):
                    (thumbs_dir / f'{idx:064x}.640.jpg').write_bytes(b'\xff\xd8\xff\xe0old')
                late_thumb = thumbs_dir / f'{late_hex}.640.jpg'
                late_thumb.write_bytes(b'\xff\xd8\xff\xe0late')
            else:
                for idx in range(PREVIEW_BATCH_SIZE + 2):
                    _write_preview(core, f'v1:10:{idx:064x}')
                late_preview = _write_preview(core, late_fp)

            added = threading.Event()
            real_sleep = storage_cleanup_mod.time.sleep

            def add_video_between_batches(seconds):
                if not added.is_set():
                    def do_add():
                        core.add_file(late_path)
                        added.set()

                    thread = threading.Thread(target=do_add)
                    thread.start()
                    assert added.wait(5), f'{kind}: 묶음 사이에서 add_file이 잠금을 기다리지 않고 끝나야 한다'
                    thread.join(timeout=5)
                real_sleep(seconds)

            with (
                patch.object(storage_cleanup_mod, '_BATCH_TIME_BUDGET_SECONDS', 0),
                patch.object(storage_cleanup_mod.time, 'sleep', add_video_between_batches),
            ):
                res = core.clean_storage([StorageCleanupCategory.ORPHAN])

            assert added.is_set()
            if kind == 'scene':
                assert late_fp in core._scenes.indexed()
                assert res.scene_index.cleaned == 2
            elif kind == 'thumb':
                assert late_thumb is not None and late_thumb.is_file()
                assert res.thumbnails.cleaned == THUMBNAIL_BATCH_SIZE + 2
            else:
                assert late_preview is not None and late_preview.is_file()
                assert res.previews.cleaned == PREVIEW_BATCH_SIZE + 2
        finally:
            core.close()

    for kind in ('scene', 'thumb', 'preview'):
        run_for_kind(kind)


def test_case_insensitive_shared_thumbnail_protected_across_different_ids_during_batch_reclassification(tmp_path):
    import my_video_manager.storage_cleanup as storage_cleanup_mod
    from my_video_manager.storage_cleanup import THUMBNAIL_BATCH_SIZE

    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        count = THUMBNAIL_BATCH_SIZE + 4
        for idx in range(count):
            _make_video(folder, f'ci{idx:03d}.mp4', f'ci-batch-{idx:03d}-'.encode() * 128)
        core.scan()
        videos = sorted(core.videos(), key=lambda v: v.thumbnail.name.casefold())
        kept_later = videos[-2]
        excl_stays = videos[-1]

        shared_name = 'f' * 64 + '.640.jpg'
        thumbs_dir = core.database.parent / 'thumbnails'
        shared_path = thumbs_dir / shared_name
        shared_path.write_bytes(b'\xff\xd8\xff\xe0shared')
        kept_later.thumbnail.unlink(missing_ok=True)
        excl_stays.thumbnail.unlink(missing_ok=True)
        with core._connect() as db:
            db.execute('UPDATE videos SET thumbnail = ? WHERE id = ?', (f'thumbnails/{shared_name.upper()}', kept_later.id))
            db.execute('UPDATE videos SET thumbnail = ? WHERE id = ?', (f'thumbnails/{shared_name.lower()}', excl_stays.id))

        for v in videos:
            core.exclude_video(v.id)

        restored = threading.Event()
        real_sleep = storage_cleanup_mod.time.sleep

        def restore_between_batches(seconds):
            if not restored.is_set():
                def do_restore():
                    core.restore_video(kept_later.id)
                    restored.set()

                thread = threading.Thread(target=do_restore)
                thread.start()
                assert restored.wait(5)
                thread.join(timeout=5)
            real_sleep(seconds)

        with patch.object(storage_cleanup_mod.time, 'sleep', restore_between_batches):
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN])

        assert restored.is_set()
        assert shared_path.is_file()
        assert core.video(kept_later.id).thumbnail is not None and core.video(kept_later.id).thumbnail.is_file()
        assert core.video(excl_stays.id).thumbnail is not None
        assert res.thumbnails.cleaned == count - 2
    finally:
        core.close()


def test_restored_video_between_preview_batches_is_protected(tmp_path):
    import my_video_manager.storage_cleanup as storage_cleanup_mod
    from my_video_manager.storage_cleanup import PREVIEW_BATCH_SIZE

    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        count = PREVIEW_BATCH_SIZE + 4
        for idx in range(count):
            _make_video(folder, f'pr{idx:03d}.mp4', f'preview-batch-{idx:03d}-'.encode() * 128)
        core.scan()
        videos = sorted(core.videos(), key=lambda v: v.fingerprint.split(':')[-1].lower())
        previews_by_id = {v.id: _write_preview(core, v.fingerprint) for v in videos}
        for v in videos:
            core.exclude_video(v.id)
        victim = videos[-1]

        restored = threading.Event()
        real_sleep = storage_cleanup_mod.time.sleep

        def restore_between_batches(seconds):
            if not restored.is_set():
                def do_restore():
                    core.restore_video(victim.id)
                    restored.set()

                thread = threading.Thread(target=do_restore)
                thread.start()
                assert restored.wait(5)
                thread.join(timeout=5)
            real_sleep(seconds)

        with core._connect() as db:
            db.execute("UPDATE videos SET thumbnail = ''")

        with patch.object(storage_cleanup_mod.time, 'sleep', restore_between_batches):
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED])

        assert restored.is_set()
        assert not core.video(victim.id).excluded
        assert previews_by_id[victim.id].is_file()
        assert res.previews.cleaned == count - 1
    finally:
        core.close()


def _create_directory_junction_or_symlink(link: Path, target: Path) -> None:
    if os.name == 'nt':
        import subprocess

        subprocess.run(
            ['cmd', '/d', '/c', 'mklink', '/J', str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        os.symlink(target, link)


def _remove_directory_junction_or_symlink(link: Path) -> None:
    if link.exists() or link.is_symlink():
        if os.name == 'nt':
            os.rmdir(link)
        else:
            link.unlink()


def _set_inplace_junction_nt(directory: Path, target: Path) -> None:
    import ctypes
    from ctypes import wintypes
    import struct

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    bad = wintypes.HANDLE(-1).value
    handle = k32.CreateFileW(str(directory), 0x40000000, 7, None, 3, 0x02000000 | 0x00200000, None)
    if handle == bad:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        sub = ('\\??\\' + str(target)).encode('utf-16-le')
        prt = str(target).encode('utf-16-le')
        body = struct.pack('<HHHH', 0, len(sub), len(sub) + 2, len(prt)) + sub + b'\0\0' + prt + b'\0\0'
        buf = struct.pack('<LHH', 0xA0000003, len(body), 0) + body
        returned = wintypes.DWORD()
        if not k32.DeviceIoControl(handle, 0x900A4, buf, len(buf), None, 0, ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(handle)


def test_directory_rename_swap_attack_between_batches_preserves_victim_for_thumbnails_and_previews(tmp_path):
    import my_video_manager.storage_cleanup as storage_cleanup_mod
    from my_video_manager.storage_cleanup import PREVIEW_BATCH_SIZE, THUMBNAIL_BATCH_SIZE

    for kind in ('thumb', 'preview'):
        core = _make_core(tmp_path / f'swap_{kind}')
        target_dir = core.database.parent / ('thumbnails' if kind == 'thumb' else 'previews')
        moved_dir = tmp_path / f'moved_{kind}'
        victim_dir = tmp_path / f'victim_{kind}'
        victim_dir.mkdir()
        swapped = False
        try:
            folder = tmp_path / f'videos_{kind}'
            folder.mkdir()
            core.add_watched_folder(folder)
            batch_size = THUMBNAIL_BATCH_SIZE if kind == 'thumb' else PREVIEW_BATCH_SIZE
            for idx in range(batch_size + 2):
                _make_video(folder, f'{kind}{idx:03d}.mp4', f'swap-{kind}-{idx:03d}-'.encode() * 128)
            core.scan()
            videos = core.videos()

            if kind == 'thumb':
                videos = sorted(videos, key=lambda v: v.thumbnail.name.casefold())
                victim_video = videos[-1]
                victim_name = 'important.txt'
                victim_video.thumbnail.unlink(missing_ok=True)
                (target_dir / victim_name).write_bytes(b'cache-copy')
                with core._connect() as db:
                    db.execute(
                        'UPDATE videos SET thumbnail = ? WHERE id = ?',
                        (f'thumbnails/{victim_name}', victim_video.id),
                    )
            else:
                videos = sorted(videos, key=lambda v: v.fingerprint.split(':')[-1].lower())
                for v in videos:
                    _write_preview(core, v.fingerprint)
                victim_video = videos[-1]
                victim_name = victim_video.fingerprint.split(':')[-1].lower() + '.preview.zip'
                with core._connect() as db:
                    db.execute("UPDATE videos SET thumbnail = ''")

            for v in videos:
                core.exclude_video(v.id)

            victim_file = victim_dir / victim_name
            victim_file.write_bytes(b'victim-precious-data')

            attacked = threading.Event()
            rename_blocked: list[bool] = []
            real_sleep = storage_cleanup_mod.time.sleep

            def attack_between_batches(seconds):
                nonlocal swapped
                if not attacked.is_set():
                    attacked.set()
                    try:
                        target_dir.rename(moved_dir)
                    except OSError:
                        rename_blocked.append(True)
                    else:
                        rename_blocked.append(False)
                        _create_directory_junction_or_symlink(target_dir, victim_dir)
                        swapped = True
                real_sleep(seconds)

            with patch.object(storage_cleanup_mod.time, 'sleep', attack_between_batches):
                core.clean_storage([StorageCleanupCategory.EXCLUDED])

            assert attacked.is_set()
            assert victim_file.is_file() and victim_file.read_bytes() == b'victim-precious-data'
            if os.name == 'nt':
                assert rename_blocked == [True], f'{kind}: Windows에서 고정된 폴더 이름 변경이 차단되어야 한다'
        finally:
            if swapped:
                _remove_directory_junction_or_symlink(target_dir)
            core.close()


@pytest.mark.skipif(os.name != 'nt', reason='Windows 전용 제자리 FSCTL_SET_REPARSE_POINT junction 공격')
def test_inplace_junction_attack_between_batches_preserves_victim_for_thumbnails_and_previews(tmp_path):
    import my_video_manager.storage_cleanup as storage_cleanup_mod
    from my_video_manager.storage_cleanup import PREVIEW_BATCH_SIZE, THUMBNAIL_BATCH_SIZE

    for kind in ('thumb', 'preview'):
        core = _make_core(tmp_path / f'inplace_{kind}')
        target_dir = core.database.parent / ('thumbnails' if kind == 'thumb' else 'previews')
        parked_dir = tmp_path / f'parked_{kind}'
        parked_dir.mkdir()
        victim_dir = tmp_path / f'victim_inplace_{kind}'
        victim_dir.mkdir()
        junction_set = False
        try:
            folder = tmp_path / f'videos_inplace_{kind}'
            folder.mkdir()
            core.add_watched_folder(folder)
            batch_size = THUMBNAIL_BATCH_SIZE if kind == 'thumb' else PREVIEW_BATCH_SIZE
            for idx in range(batch_size + 2):
                _make_video(folder, f'ip{kind}{idx:03d}.mp4', f'inplace-{kind}-{idx:03d}-'.encode() * 128)
            core.scan()
            videos = core.videos()

            if kind == 'thumb':
                videos = sorted(videos, key=lambda v: v.thumbnail.name.casefold())
                victim_video = videos[-1]
                victim_name = 'important.txt'
                victim_video.thumbnail.unlink(missing_ok=True)
                (target_dir / victim_name).write_bytes(b'cache-copy')
                with core._connect() as db:
                    db.execute(
                        'UPDATE videos SET thumbnail = ? WHERE id = ?',
                        (f'thumbnails/{victim_name}', victim_video.id),
                    )
            else:
                videos = sorted(videos, key=lambda v: v.fingerprint.split(':')[-1].lower())
                for v in videos:
                    _write_preview(core, v.fingerprint)
                victim_video = videos[-1]
                victim_name = victim_video.fingerprint.split(':')[-1].lower() + '.preview.zip'
                with core._connect() as db:
                    db.execute("UPDATE videos SET thumbnail = ''")

            for v in videos:
                core.exclude_video(v.id)

            victim_file = victim_dir / victim_name
            victim_file.write_bytes(b'victim-inplace-secret')

            attacked = threading.Event()
            path_reaches_victim: list[bool] = []
            real_sleep = storage_cleanup_mod.time.sleep

            def inplace_attack(seconds):
                nonlocal junction_set
                if not attacked.is_set():
                    attacked.set()
                    for remaining in list(target_dir.iterdir()):
                        remaining.rename(parked_dir / remaining.name)
                    _set_inplace_junction_nt(target_dir, victim_dir)
                    junction_set = True
                    path_reaches_victim.append(
                        (target_dir / victim_name).is_file()
                        and (target_dir / victim_name).read_bytes() == b'victim-inplace-secret'
                    )
                real_sleep(seconds)

            with patch.object(storage_cleanup_mod.time, 'sleep', inplace_attack):
                core.clean_storage([StorageCleanupCategory.EXCLUDED])

            assert attacked.is_set()
            assert path_reaches_victim == [True], f'{kind}: 경로 접근이 피해자 파일에 닿아 공격이 성립해야 한다'
            assert victim_file.is_file() and victim_file.read_bytes() == b'victim-inplace-secret'
        finally:
            if junction_set:
                _remove_directory_junction_or_symlink(target_dir)
            core.close()


def test_cleanup_closes_pinned_handles_on_success_failure_and_unexpected_error_without_leaking(tmp_path):
    from my_video_manager.pinned_directory import PinnedFile

    def assert_dirs_unlocked(core: AppCore, tag: str) -> None:
        thumbs = core.database.parent / 'thumbnails'
        previews = core.database.parent / 'previews'
        for idx, directory in enumerate((thumbs, previews)):
            if not directory.exists():
                continue
            for leftover in list(directory.iterdir()):
                leftover.unlink()
            moved = tmp_path / f'renamed_{tag}_{idx}'
            directory.rename(moved)
            moved.rmdir()

    def seed_one(name: str) -> AppCore:
        core = _make_core(tmp_path / name)
        folder = tmp_path / f'{name}_videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'one.mp4', f'handle-close-{name}-'.encode() * 128)
        core.scan()
        video = core.videos()[0]
        _write_preview(core, video.fingerprint)
        core.exclude_video(video.id)
        return core

    core_ok = seed_one('ok')
    try:
        res = core_ok.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert res.thumbnails.cleaned == 1 and res.previews.cleaned == 1
        assert_dirs_unlocked(core_ok, 'ok')
    finally:
        core_ok.close()

    core_fail = seed_one('oserr')
    try:
        with patch.object(PinnedFile, 'delete', side_effect=PermissionError('denied')):
            res = core_fail.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert res.thumbnails.failed == 1 and res.previews.failed == 1
        assert_dirs_unlocked(core_fail, 'oserr')
    finally:
        core_fail.close()

    core_boom = seed_one('boom')
    try:
        with patch.object(PinnedFile, 'delete', side_effect=RuntimeError('unexpected')):
            with pytest.raises(RuntimeError, match='unexpected'):
                core_boom.clean_storage([StorageCleanupCategory.EXCLUDED])
        assert_dirs_unlocked(core_boom, 'boom')
    finally:
        core_boom.close()

    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetProcessHandleCount.restype = wintypes.BOOL

        def handle_count() -> int:
            val = wintypes.DWORD()
            assert k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(val))
            return int(val.value)

        core_loop = _make_core(tmp_path / 'handle_loop')
        try:
            thumbs = core_loop.database.parent / 'thumbnails'
            previews = core_loop.database.parent / 'previews'
            thumbs.mkdir(exist_ok=True)
            previews.mkdir(exist_ok=True)
            repeat_fp = f'v1:10:{"0" * 64}'
            (thumbs / f'{"0" * 64}.640.jpg').write_bytes(b'x')
            _write_preview(core_loop, repeat_fp)
            core_loop.clean_storage([StorageCleanupCategory.ORPHAN])
            before = handle_count()
            for idx in range(1, 21):
                (thumbs / f'{idx:064x}.640.jpg').write_bytes(b'x')
                _write_preview(core_loop, repeat_fp)
                res = core_loop.clean_storage([StorageCleanupCategory.ORPHAN])
                assert res.thumbnails.cleaned == 1 and res.previews.cleaned == 1
            after = handle_count()
            assert after - before < 10, f'핸들 누수 의심: before={before}, after={after}'
        finally:
            core_loop.close()


def test_playing_preview_open_for_reading_is_skipped_without_open_file(tmp_path):
    from types import SimpleNamespace
    from my_video_manager.pinned_directory import PinnedDirectory

    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'playing.mp4', b'playing-preview-' * 128)
        core.scan()
        video = core.videos()[0]
        preview_path = _write_preview(core, video.fingerprint)
        with core._connect() as db:
            db.execute("UPDATE videos SET thumbnail = ''")
        core.exclude_video(video.id)

        real_open_file = PinnedDirectory.open_file
        opened_names: list[str] = []

        def spy_open_file(self, name: str):
            opened_names.append(name)
            return real_open_file(self, name)

        core._seek_previews._current = SimpleNamespace(fingerprint=video.fingerprint)
        try:
            with patch.object(PinnedDirectory, 'open_file', spy_open_file), open(preview_path, 'rb'):
                res = core.clean_storage([StorageCleanupCategory.EXCLUDED])
            assert res.previews.skipped == 1
            assert res.previews.failed == 0
            assert res.previews.cleaned == 0
            assert preview_path.is_file()
            assert preview_path.name not in opened_names

            opened_names.clear()
            core._seek_previews._current = SimpleNamespace(fingerprint=None)
            with patch.object(PinnedDirectory, 'open_file', spy_open_file), open(preview_path, 'rb'):
                res_pending = core.clean_storage([StorageCleanupCategory.EXCLUDED])
            assert res_pending.previews.skipped == 1
            assert res_pending.previews.failed == 0
            assert res_pending.previews.cleaned == 0
            assert preview_path.is_file()
            assert preview_path.name not in opened_names
        finally:
            core._seek_previews._current = None
    finally:
        core.close()


def test_pin_failure_reports_failed_without_deleting_files_or_clearing_thumbnail_rows(tmp_path):
    from my_video_manager import seek_preview as seek_preview_mod
    from my_video_manager import storage_cleanup as storage_cleanup_mod

    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'a.mp4', b'pin-fail-a-' * 128)
        _make_video(folder, 'b.mp4', b'pin-fail-b-' * 128)
        core.scan()
        videos = sorted(core.videos(), key=lambda v: v.title)
        v_with_thumb, v_missing_thumb = videos[0], videos[1]
        assert v_with_thumb.thumbnail is not None and v_with_thumb.thumbnail.is_file()
        assert v_missing_thumb.thumbnail is not None and v_missing_thumb.thumbnail.is_file()
        v_missing_thumb.thumbnail.unlink()
        preview_a = _write_preview(core, v_with_thumb.fingerprint)
        preview_b = _write_preview(core, v_missing_thumb.fingerprint)
        core.exclude_video(v_with_thumb.id)
        core.exclude_video(v_missing_thumb.id)

        with (
            patch.object(storage_cleanup_mod, 'PinnedDirectory', side_effect=PermissionError('thumb denied')),
            patch.object(seek_preview_mod, 'PinnedDirectory', side_effect=PermissionError('preview denied')),
        ):
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED])

        assert res.thumbnails.failed == 1
        assert res.thumbnails.cleaned == 0
        assert v_with_thumb.thumbnail.is_file()
        assert core.video(v_with_thumb.id).thumbnail == v_with_thumb.thumbnail
        assert core.video(v_missing_thumb.id).thumbnail == v_missing_thumb.thumbnail

        assert res.previews.failed == 1
        assert res.previews.cleaned == 0
        assert preview_a.is_file()
        assert preview_b.is_file()
    finally:
        core.close()


def test_preview_cleanup_generation_bump_prevents_dying_worker_resurrection(tmp_path):
    frame_captured = threading.Event()
    capture_gate = threading.Event()
    save_entered = threading.Event()
    save_gate = threading.Event()
    save_finished = threading.Event()

    class CapturingMedia(FakeMedia):
        def capture_frames(self, path: Path, times, *, size: int, cancellation):
            for index, seconds in enumerate(times):
                if cancellation.is_set():
                    return
                if index == 0:
                    yield seconds, b'\xff\xd8\xff\xd9' + b'F' * 64
                    frame_captured.set()
                    capture_gate.wait(5)
                    return

    core = _make_core(tmp_path, media=CapturingMedia())
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'resurrect.mp4', b'dying-worker-' * 128)
        core.scan()
        video = core.videos()[0]
        preview_path = _write_preview(core, video.fingerprint)

        real_save = core._seek_previews._save

        def paused_save(preparation, times, images):
            save_entered.set()
            assert save_gate.wait(5)
            saved = real_save(preparation, times, images)
            save_finished.set()
            return saved

        with patch.object(core._seek_previews, '_save', side_effect=paused_save):
            core.playback.start(video.id, 0.0)
            assert frame_captured.wait(5)

            core.end_playback()
            capture_gate.set()
            assert save_entered.wait(5)

            core.exclude_video(video.id)
            res = core.clean_storage([StorageCleanupCategory.EXCLUDED])
            assert res.previews.cleaned == 1
            assert not preview_path.exists()

            save_gate.set()
            assert save_finished.wait(5)

        assert not preview_path.exists()
    finally:
        capture_gate.set()
        save_gate.set()
        core.close()


def test_preview_cleanup_recheck_after_open_file_skips_newly_playing_video(tmp_path):
    from types import SimpleNamespace
    from my_video_manager.pinned_directory import PinnedDirectory

    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        _make_video(folder, 'recheck.mp4', b'post-open-recheck-' * 128)
        core.scan()
        video = core.videos()[0]
        preview_path = _write_preview(core, video.fingerprint)
        with core._connect() as db:
            db.execute("UPDATE videos SET thumbnail = ''")
        core.exclude_video(video.id)

        opened = threading.Event()
        real_open_file = PinnedDirectory.open_file

        def open_then_start_playing(self, name: str):
            pinned_file = real_open_file(self, name)
            if name == preview_path.name:
                opened.set()
                core._seek_previews._current = SimpleNamespace(fingerprint=video.fingerprint)
            return pinned_file

        try:
            with patch.object(PinnedDirectory, 'open_file', open_then_start_playing):
                res = core.clean_storage([StorageCleanupCategory.EXCLUDED])
            assert opened.is_set()
            assert res.previews.skipped == 1
            assert res.previews.cleaned == 0
            assert res.previews.failed == 0
            assert preview_path.is_file()
        finally:
            core._seek_previews._current = None
    finally:
        core.close()

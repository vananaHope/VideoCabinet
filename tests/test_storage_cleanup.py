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

    def read(self, path: Path) -> MediaInfo:
        return MediaInfo(120.0, 'mp4', 1920, 1080)

    def capture(self, path: Path, destination: Path, seconds: float) -> None:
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

        kept_path = _make_video(folder, 'kept.mp4', b'kept-video-' * 100)
        excluded_present_path = _make_video(folder, 'excluded_present.mp4', b'excl-present-' * 100)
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
        series = core.create_series('시리즈A', (kept_v.id, ex1_v.id))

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


def test_scene_cleanup_allows_concurrent_reads_and_respects_close_deadline(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=20))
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

        store = core._scenes.store()
        entered, release = threading.Event(), threading.Event()
        real_autocommit = store._run_autocommit

        def slow_vacuum(action):
            entered.set()
            release.wait(5)
            return real_autocommit(action)

        outcome = []
        with patch.object(store, '_run_autocommit', side_effect=slow_vacuum):
            worker = threading.Thread(
                target=lambda: outcome.append(core.clean_storage([StorageCleanupCategory.EXCLUDED]))
            )
            worker.start()
            assert entered.wait(5)
            assert core.scene_indexed_video_count() == 1
            assert not core.scene_index_status().running
            release.set()
            worker.join(5)
        assert len(outcome) == 1 and outcome[0].scene_index.cleaned == 1
    finally:
        core.close()


def test_scene_cleanup_close_during_vacuum_does_not_hang_and_keeps_db_intact(tmp_path):
    core = _make_core(tmp_path, media=FakeMedia(frame_count=20))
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
    entered, release = threading.Event(), threading.Event()
    errors = []

    def stuck_vacuum(action):
        entered.set()
        release.wait(10)
        store._deadline.refuse_after()
        return action

    with patch.object(store, '_run_autocommit', side_effect=stuck_vacuum):
        def run():
            try:
                core.clean_storage([StorageCleanupCategory.EXCLUDED])
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        assert entered.wait(5)
        start = time.monotonic()
        store.close(timeout=0.15)
        release.set()
        worker.join(3)
        elapsed = time.monotonic() - start
    assert elapsed < 2.0
    assert any(isinstance(err, SceneStoreClosed) for err in errors)
    core.close()

    with sqlite3.connect(core.database.parent / SCENE_INDEX_FILE) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_thumbnail_cleanup_legacy_restored_empty_paths_and_auto_regeneration(tmp_path):
    core = _make_core(tmp_path)
    try:
        folder = tmp_path / 'videos'
        folder.mkdir()
        core.add_watched_folder(folder)
        kept_path = _make_video(folder, 'kept.mp4', b'thumb-kept-' * 128)
        excl_path = _make_video(folder, 'excl.mp4', b'thumb-excl-' * 128)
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

        real_unlink = Path.unlink
        unlinked = []

        def crash_on_second(self, *args, **kwargs):
            if self.parent == core.database.parent / 'thumbnails':
                if unlinked:
                    raise RuntimeError('unexpected boom')
                unlinked.append(self)
            return real_unlink(self, *args, **kwargs)

        with patch.object(Path, 'unlink', crash_on_second):
            with pytest.raises(RuntimeError, match='unexpected boom'):
                core.clean_storage([StorageCleanupCategory.EXCLUDED])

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
        p2 = _make_video(folder, 'n2.mp4', b'near-2-' * 128)
        core.scan()
        v1, v2 = core.videos()
        _index_videos(core, [v1.id, v2.id])

        # v1을 파일 없음으로 만들어 썸네일 비운 뒤 재연결 → 유사 중복 비교·백업 복원 확인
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
        # 복원 시 이름 충돌(renamed) 경로에서도 빈 videos.thumbnail이 안전하게 처리되는지 확인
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
        v1_path = _make_video(folder, 'v1.mp4', b'prev-v1-' * 128)
        v2_path = _make_video(folder, 'v2.mp4', b'prev-v2-' * 128)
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

        # 1. 장면 색인 진행 중 차단
        core.request_scene_index([by_title['v1'].id])
        assert encode_entered.wait(5)
        assert core.storage_cleanup_summary().blocked_reason != ''
        with pytest.raises(ValueError):
            core.clean_storage([StorageCleanupCategory.EXCLUDED])
        core.stop_scene_index()
        encode_gate.set()
        _wait_until(lambda: not core.scene_index_status().running)
        assert core.storage_cleanup_summary().blocked_reason == ''

        # 2. 폴더 검사 중 차단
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

        # 3. 백업 중 차단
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

        # 4. 저장 공간 정리 중 백업·중복정리·장면색인 거부
        clean_entered, clean_gate = threading.Event(), threading.Event()
        real_clean_previews = core._seek_previews.clean_previews

        def slow_clean(*args, **kwargs):
            clean_entered.set()
            clean_gate.wait(5)
            return real_clean_previews(*args, **kwargs)

        with patch.object(core._seek_previews, 'clean_previews', side_effect=slow_clean):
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

        # e1 썸네일은 하드링크, e2 썸네일은 unlink 실패(OSError), e3는 정상 삭제
        hardlink_copy = tmp_path / 'external_hardlink.jpg'
        os.link(videos[0].thumbnail, hardlink_copy)
        real_unlink = Path.unlink
        fail_target = videos[1].thumbnail

        def failing_unlink(self, *args, **kwargs):
            if self == fail_target:
                raise PermissionError('locked by another process')
            return real_unlink(self, *args, **kwargs)

        with patch.object(Path, 'unlink', failing_unlink):
            result = core.clean_storage([StorageCleanupCategory.EXCLUDED])

        assert result.thumbnails.skipped == 1
        assert result.thumbnails.failed == 1
        assert result.thumbnails.cleaned == 1
        assert videos[0].thumbnail.exists() and core.video(videos[0].id).thumbnail is not None
        assert videos[1].thumbnail.exists() and core.video(videos[1].id).thumbnail is not None
        assert not videos[2].thumbnail.exists() and core.video(videos[2].id).thumbnail is None
    finally:
        core.close()

    # 디렉터리 정션/심볼릭 링크 보호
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

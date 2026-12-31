"""공개 설정 브리지와 AppCore로 저장 공간 정리 화면의 집계·정리·잠금·오류 수명을 확인한다."""
from wait_helpers import UI_READY_TIMEOUT

import json
import threading
import time

from PySide6.QtCore import QEventLoop, QObject, QTimer, QUrl
from PySide6.QtWebEngineCore import QWebEngineUrlRequestJob
from PySide6.QtWidgets import QFileDialog, QMessageBox

from test_web_library_data import core as core
from test_web_library_page import window_factory as window_factory
from my_video_manager.core import ScanResult
from my_video_manager.seek_preview import PreviewCache, preview_times
from my_video_manager.web_thumbnail import ThumbnailHandler


def bridge_for(window):
    return window.web_host.controllers['settings'].bridge


def storage_state(bridge):
    return json.loads(bridge.storageSnapshot())


def tick(ms=20):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_idle(bridge):
    deadline = time.monotonic() + UI_READY_TIMEOUT
    while storage_state(bridge)['busy']:
        assert time.monotonic() < deadline, '저장 공간 작업 대기 시간 초과'
        tick()
    return storage_state(bridge)


def wait_backup_idle(bridge):
    deadline = time.monotonic() + UI_READY_TIMEOUT
    while json.loads(bridge.backupSnapshot())['busy']:
        assert time.monotonic() < deadline, '백업 작업 대기 시간 초과'
        tick()


def wait_scan_idle(window):
    deadline = time.monotonic() + UI_READY_TIMEOUT
    while window.worker is not None:
        assert time.monotonic() < deadline, '검사 작업 대기 시간 초과'
        tick()


def refresh_storage(bridge):
    reply = json.loads(bridge.storageRefresh())
    assert reply == {'ok': True}, reply
    return wait_idle(bridge)


def clean_storage(bridge, categories):
    reply = json.loads(bridge.storageClean(json.dumps(categories)))
    assert reply == {'ok': True}, reply
    return wait_idle(bridge)


def _category(state, name):
    return next(item for item in state['categories'] if item['category'] == name)


def _write_preview(core, fingerprint, payload=b'P' * 512):
    cache = PreviewCache(core.database.parent / 'previews')
    times = preview_times(100.0)
    cache.save(fingerprint, times, {times[0]: b'\xff\xd8\xff\xd9' + payload})
    return cache.path(fingerprint)


class _ThumbJob(QObject):
    def __init__(self, url):
        super().__init__()
        self.url, self.failed, self.content = QUrl(url), None, None

    def requestUrl(self):
        return self.url

    def requestMethod(self):
        return b'GET'

    def fail(self, reason):
        self.failed = reason

    def reply(self, mime, file):
        try:
            self.content = mime, bytes(file.readAll())
        finally:
            file.close()


def _seed_storage_items(core):
    videos = core.videos()
    excluded_video = videos[0]
    missing_video = videos[1]

    _write_preview(core, excluded_video.fingerprint)
    core.exclude_video(excluded_video.id)

    missing_path = missing_video.locations[0].path
    missing_path.unlink()
    core.scan()
    _write_preview(core, missing_video.fingerprint)

    orphan_thumb = core.database.parent / 'thumbnails' / ('a' * 64 + '.640.jpg')
    orphan_thumb.parent.mkdir(parents=True, exist_ok=True)
    orphan_thumb.write_bytes(b'O' * 256)
    orphan_preview = _write_preview(core, 'sha256:' + 'b' * 64)
    return excluded_video, missing_video, orphan_thumb, orphan_preview


def test_snapshot_is_lazy_refresh_runs_async_and_timer_does_not_scan_disk(window_factory, core, monkeypatch):
    _seed_storage_items(core)
    summary_calls = 0
    real_summary = core.storage_cleanup_summary

    def counted_summary():
        nonlocal summary_calls
        summary_calls += 1
        return real_summary()

    monkeypatch.setattr(core, 'storage_cleanup_summary', counted_summary)
    window = window_factory()
    window.navigate_web_tab('settings')
    settings = window.web_host.controllers['settings']
    bridge = settings.bridge

    initial = storage_state(bridge)
    assert summary_calls == 0
    assert not initial['loaded'] and not initial['busy'] and initial['operation'] == ''
    assert initial['lockReason'] == '' and initial['totalBytes'] == 0
    assert initial['lastResult'] is None and initial['error'] == ''
    assert initial['generation'] >= 1
    assert [c['category'] for c in initial['categories']] == ['excluded', 'orphan', 'missing']
    assert _category(initial, 'excluded')['defaultSelected'] is True
    assert _category(initial, 'orphan')['defaultSelected'] is True
    assert _category(initial, 'missing')['defaultSelected'] is False
    assert _category(initial, 'missing')['warning']

    emitted = []
    bridge.storageChanged.connect(lambda raw: emitted.append(json.loads(raw)))

    loaded = refresh_storage(bridge)
    assert summary_calls == 1
    assert loaded['loaded'] and not loaded['busy'] and loaded['operation'] == ''
    assert loaded['totalBytes'] > 0
    assert _category(loaded, 'excluded')['thumbnails']['count'] == 1
    assert _category(loaded, 'excluded')['previews']['count'] == 1
    assert _category(loaded, 'orphan')['thumbnails']['count'] == 1
    assert _category(loaded, 'orphan')['previews']['count'] == 1
    assert _category(loaded, 'missing')['thumbnails']['count'] == 1
    assert _category(loaded, 'missing')['previews']['count'] == 1
    assert any(event['busy'] and event['operation'] == 'refresh' for event in emitted)
    assert emitted[-1]['loaded'] and not emitted[-1]['busy']
    assert [e['generation'] for e in emitted] == sorted(e['generation'] for e in emitted)
    assert len({e['generation'] for e in emitted}) == len(emitted)

    emitted.clear()
    for _ in range(10):
        settings.refresh()
    assert summary_calls == 1
    assert emitted == []


def test_clean_updates_result_resummarizes_and_invalidates_library_cards_and_thumb_scheme(window_factory, core):
    excluded_video, missing_video, orphan_thumb, orphan_preview = _seed_storage_items(core)
    window = window_factory()
    bridge = bridge_for(window)
    refresh_storage(bridge)

    assert window.library_page.card_index[missing_video.id]['thumbnail'] is not None
    before_change = window.web_host.change

    result_state = clean_storage(bridge, ['excluded', 'orphan'])
    assert result_state['error'] == ''
    last = result_state['lastResult']
    assert last is not None
    assert last['categories'] == ['excluded', 'orphan']
    assert last['reclaimedBytes'] > 0
    assert last['thumbnails']['cleaned'] == 2
    assert last['previews']['cleaned'] == 2
    assert not orphan_thumb.exists() and not orphan_preview.exists()
    assert _category(result_state, 'excluded')['totalBytes'] == 0
    assert _category(result_state, 'orphan')['totalBytes'] == 0
    assert _category(result_state, 'missing')['thumbnails']['count'] == 1
    assert window.web_host.change > before_change
    assert window.library_page.card_index[missing_video.id]['thumbnail'] is not None

    handler = ThumbnailHandler(core)
    before_job = _ThumbJob(f'mvm-thumb://video/{missing_video.id}')
    handler.requestStarted(before_job)
    assert before_job.content == (b'image/jpeg', b'thumbnail')

    change_before_missing = window.web_host.change
    missing_state = clean_storage(bridge, ['missing'])
    assert missing_state['error'] == ''
    assert missing_state['lastResult']['categories'] == ['missing']
    assert missing_state['lastResult']['thumbnails']['cleaned'] == 1
    assert missing_state['lastResult']['previews']['cleaned'] == 1
    assert missing_state['totalBytes'] == 0
    assert window.web_host.change > change_before_missing
    assert window.library_page.card_index[missing_video.id]['thumbnail'] is None

    after_job = _ThumbJob(f'mvm-thumb://video/{missing_video.id}')
    handler.requestStarted(after_job)
    assert after_job.failed == QWebEngineUrlRequestJob.Error.UrlNotFound


def test_live_lock_reason_tracks_scan_duplicate_cleanup_backup_and_scene_index(window_factory, core, tmp_path, monkeypatch):
    _seed_storage_items(core)
    window = window_factory()
    window.navigate_web_tab('settings')
    settings = window.web_host.controllers['settings']
    bridge = settings.bridge
    refresh_storage(bridge)

    emitted = []
    bridge.storageChanged.connect(lambda raw: emitted.append(json.loads(raw)))

    scan_entered, scan_release = threading.Event(), threading.Event()
    def slow_scan():
        scan_entered.set()
        assert scan_release.wait(10)
        return ScanResult()

    try:
        window.library_page.scan(operation=slow_scan)
        while not scan_entered.is_set():
            tick()
        assert any('폴더 검사' in e['lockReason'] for e in emitted)
        rejected = json.loads(bridge.storageClean(json.dumps(['excluded'])))
        assert '폴더 검사' in rejected['error']
    finally:
        scan_release.set()
        wait_scan_idle(window)
    assert emitted[-1]['lockReason'] == ''

    emitted.clear()
    dup_entered, dup_release = threading.Event(), threading.Event()
    def slow_dup():
        dup_entered.set()
        assert dup_release.wait(10)
        return None

    try:
        window.library_page.cleaning = True
        window.library_page.start_worker(slow_dup, lambda _: None, lambda _: None)
        window.library_page.worker.start()
        while not dup_entered.is_set():
            tick()
        assert any('중복 정리' in e['lockReason'] for e in emitted)
        rejected = json.loads(bridge.storageClean(json.dumps(['excluded'])))
        assert '중복 정리' in rejected['error']
    finally:
        dup_release.set()
        wait_scan_idle(window)
    assert emitted[-1]['lockReason'] == ''

    emitted.clear()
    backup_entered, backup_release = threading.Event(), threading.Event()
    real_create = core.create_backup
    def slow_backup(*args, **kwargs):
        backup_entered.set()
        assert backup_release.wait(10)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(core, 'create_backup', slow_backup)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: (str(tmp_path / 'lock.zip'), ''))
    try:
        bridge.backupAction('create', '', False)
        while not backup_entered.is_set():
            tick()
        assert any('백업 작업' in e['lockReason'] for e in emitted)
        rejected = json.loads(bridge.storageClean(json.dumps(['excluded'])))
        assert '백업 작업' in rejected['error']
    finally:
        backup_release.set()
        wait_backup_idle(bridge)
    assert emitted[-1]['lockReason'] == ''

    emitted.clear()
    monkeypatch.setattr(core._scenes, 'is_busy', lambda: True)
    settings.refresh()
    assert emitted and '장면 색인' in emitted[-1]['lockReason']
    rejected = json.loads(bridge.storageClean(json.dumps(['excluded'])))
    assert '장면 색인' in rejected['error']
    monkeypatch.setattr(core._scenes, 'is_busy', lambda: False)
    settings.refresh()
    assert emitted[-1]['lockReason'] == ''


def test_validation_and_worker_errors_and_partial_resummary_failure(window_factory, core, monkeypatch):
    _seed_storage_items(core)
    window = window_factory()
    bridge = bridge_for(window)

    for raw in ('not-json', '{}', '[]', '["unknown"]'):
        reply = json.loads(bridge.storageClean(raw))
        assert 'error' in reply and not storage_state(bridge)['busy']

    loaded = refresh_storage(bridge)
    saved_bytes = loaded['totalBytes']
    assert saved_bytes > 0

    real_summary = core.storage_cleanup_summary
    def fail_summary():
        raise OSError('디스크 읽기 실패')

    monkeypatch.setattr(core, 'storage_cleanup_summary', fail_summary)
    failed_refresh = refresh_storage(bridge)
    assert failed_refresh['loaded'] is True
    assert failed_refresh['totalBytes'] == saved_bytes
    assert '디스크 읽기 실패' in failed_refresh['error']
    assert not failed_refresh['busy']

    monkeypatch.setattr(core, 'storage_cleanup_summary', real_summary)
    real_clean = core.clean_storage
    def fail_clean(categories):
        raise RuntimeError('정리 실패 시뮬레이션')

    monkeypatch.setattr(core, 'clean_storage', fail_clean)
    failed_clean = clean_storage(bridge, ['excluded'])
    assert '정리 실패 시뮬레이션' in failed_clean['error']
    assert failed_clean['lastResult'] is None
    assert failed_clean['totalBytes'] == saved_bytes
    assert not failed_clean['busy']

    monkeypatch.setattr(core, 'clean_storage', real_clean)
    monkeypatch.setattr(core, 'storage_cleanup_summary', fail_summary)
    before_change = window.web_host.change
    partial = clean_storage(bridge, ['excluded'])
    assert partial['lastResult'] is not None
    assert partial['lastResult']['thumbnails']['cleaned'] == 1
    assert '정리는 완료했지만 용량을 다시 계산하지 못했습니다' in partial['error']
    assert '디스크 읽기 실패' in partial['error']
    assert window.web_host.change > before_change
    assert not partial['busy']


def test_clean_blocks_quit_and_concurrent_requests_and_queues_refresh(window_factory, core, monkeypatch):
    _seed_storage_items(core)
    window = window_factory()
    settings = window.web_host.controllers['settings']
    bridge = settings.bridge

    entered, release = threading.Event(), threading.Event()
    real_clean = core.clean_storage
    summary_calls = 0
    real_summary = core.storage_cleanup_summary

    def slow_clean(categories):
        entered.set()
        assert release.wait(10)
        return real_clean(categories)

    def counted_summary():
        nonlocal summary_calls
        summary_calls += 1
        return real_summary()

    monkeypatch.setattr(core, 'clean_storage', slow_clean)
    monkeypatch.setattr(core, 'storage_cleanup_summary', counted_summary)
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: warnings.append(args))

    try:
        assert json.loads(bridge.storageClean(json.dumps(['excluded']))) == {'ok': True}
        while not entered.is_set():
            tick()
        busy_state = storage_state(bridge)
        assert busy_state['busy'] and busy_state['operation'] == 'clean'
        assert busy_state['lockReason'] == ''
        assert 'error' in json.loads(bridge.storageClean(json.dumps(['orphan'])))
        assert json.loads(bridge.storageRefresh()) == {'ok': True}

        window.tray.quit()
        assert not window.tray.quitting and window.isVisible()
        assert '저장 공간 정리' in warnings[-1][2]
    finally:
        release.set()
        final = wait_idle(bridge)

    assert summary_calls == 2
    assert final['loaded'] and not final['busy']
    assert final['lastResult'] is not None


def test_refresh_does_not_block_quit_and_wait_for_database_workers_joins_worker(window_factory, core, monkeypatch):
    window = window_factory()
    settings = window.web_host.controllers['settings']
    bridge = settings.bridge

    entered, release = threading.Event(), threading.Event()
    real_summary = core.storage_cleanup_summary

    def slow_summary():
        entered.set()
        assert release.wait(10)
        return real_summary()

    monkeypatch.setattr(core, 'storage_cleanup_summary', slow_summary)
    try:
        assert json.loads(bridge.storageRefresh()) == {'ok': True}
        while not entered.is_set():
            tick()
        assert window.tray.quit_blocker() == ''
        assert json.loads(bridge.storageRefresh()) == {'ok': True}
        assert 'error' in json.loads(bridge.storageClean(json.dumps(['excluded'])))
        QTimer.singleShot(50, release.set)
        window.wait_for_database_workers()
        assert settings.storage.worker is None or not settings.storage.worker.isRunning()
    finally:
        release.set()
        wait_idle(bridge)


def test_r6_corrupted_scene_db_surfaces_korean_warning_and_clean_exception_refreshes_summary_and_library(
    window_factory, core, monkeypatch
):
    from my_video_manager.scene_index import SCENE_INDEX_FILE

    _, missing_video, _, _ = _seed_storage_items(core)
    scene_db = core.database.parent / SCENE_INDEX_FILE
    corrupt_bytes = b'corrupted-scene-sqlite-file'
    scene_db.write_bytes(corrupt_bytes)

    window = window_factory()
    bridge = bridge_for(window)

    loaded = refresh_storage(bridge)
    assert loaded['error'] == ''
    assert '장면 색인' in loaded['warning']
    assert _category(loaded, 'excluded')['thumbnails']['count'] == 1
    assert _category(loaded, 'missing')['thumbnails']['count'] == 1
    assert scene_db.read_bytes() == corrupt_bytes

    assert window.library_page.card_index[missing_video.id]['thumbnail'] is not None
    before_change = window.web_host.change
    before_total = loaded['totalBytes']
    real_clean = core.clean_storage

    def clean_then_fail(categories):
        real_clean(categories)
        raise RuntimeError('부분 정리 뒤 예외')

    monkeypatch.setattr(core, 'clean_storage', clean_then_fail)
    failed = clean_storage(bridge, ['missing'])
    assert '부분 정리 뒤 예외' in failed['error']
    assert failed['lastResult'] is None
    assert failed['totalBytes'] < before_total
    assert _category(failed, 'missing')['thumbnails']['count'] == 0
    assert '장면 색인' in failed['warning']
    assert window.web_host.change > before_change
    assert window.library_page.card_index[missing_video.id]['thumbnail'] is None
    assert scene_db.read_bytes() == corrupt_bytes


def test_unexpected_summary_exception_clears_busy_reports_error_and_allows_next_refresh(
    window_factory, core, monkeypatch
):
    _seed_storage_items(core)
    window = window_factory()
    bridge = bridge_for(window)

    real_summary = core.storage_cleanup_summary

    def fail_unexpected():
        raise KeyError('unexpected summary bug')

    monkeypatch.setattr(core, 'storage_cleanup_summary', fail_unexpected)
    failed = refresh_storage(bridge)
    assert not failed['busy']
    assert failed['operation'] == ''
    assert failed['error'] != ''

    monkeypatch.setattr(core, 'storage_cleanup_summary', real_summary)
    recovered = refresh_storage(bridge)
    assert not recovered['busy']
    assert recovered['loaded'] is True
    assert recovered['error'] == ''
    assert recovered['totalBytes'] > 0


def test_unexpected_clean_exception_clears_busy_reports_error_and_refreshes_library(
    window_factory, core, monkeypatch
):
    _seed_storage_items(core)
    window = window_factory()
    bridge = bridge_for(window)
    refresh_storage(bridge)

    before_change = window.web_host.change

    def fail_unexpected(categories):
        raise KeyError('unexpected clean bug')

    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: None)
    monkeypatch.setattr(core, 'clean_storage', fail_unexpected)
    failed = clean_storage(bridge, ['excluded'])
    assert not failed['busy']
    assert failed['operation'] == ''
    assert failed['lastResult'] is None
    assert failed['error'] != ''
    assert window.web_host.change > before_change


def test_unexpected_completed_exception_clears_busy_and_keeps_error_notice(
    window_factory, core, monkeypatch
):
    _seed_storage_items(core)
    window = window_factory()
    bridge = bridge_for(window)
    refresh_storage(bridge)

    def fail_library_refresh(*args, **kwargs):
        raise KeyError('unexpected library refresh bug')

    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: None)
    monkeypatch.setattr(window.library_page, 'refresh', fail_library_refresh)
    failed = clean_storage(bridge, ['excluded'])
    assert not failed['busy']
    assert failed['operation'] == ''
    assert failed['error'] != ''

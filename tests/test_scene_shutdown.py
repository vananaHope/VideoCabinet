from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, Thread, current_thread, enumerate as threads, main_thread
import time

import numpy as np
import pytest

from my_video_manager.core import AppCore
from my_video_manager.database import ThreadConnections, close_connections
from my_video_manager.scene_index import (SCENE_SHUTDOWN_WAIT_SECONDS, SceneIndex, SceneSource, SceneStore,
                                          SceneStoreClosed, SceneVideo)
from test_library import NOW, Media
from test_scene_index import FakeEncoder, FakeMedia, wait_until

SHORT_SHUTDOWN_DEADLINE_SECONDS = 0.3
SLOW_MACHINE_SLACK_SECONDS = 2.5
SHORT_SHUTDOWN_BOUND_SECONDS = SHORT_SHUTDOWN_DEADLINE_SECONDS + SLOW_MACHINE_SLACK_SECONDS


class Hang:
    def __init__(self):
        self.entered, self.release = Event(), Event()

    def __call__(self, *args, **kwargs):
        self.entered.set()
        self.release.wait(60)


def calls_end_within(seconds, *calls):
    errors = []

    def run():
        try:
            for call in calls:
                call()
        except BaseException as error:
            errors.append(error)

    thread = Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if errors:
        raise errors[0]
    return not thread.is_alive()


class SqlStarted:
    def __init__(self, monkeypatch, database):
        self.statements, self.waiting = [], []
        connect = sqlite3.connect

        def traced(target, *args, **kwargs):
            connection = connect(target, *args, **kwargs)
            if Path(target).name == database.name and current_thread() is not main_thread():
                connection.set_trace_callback(self.started)
            return connection

        monkeypatch.setattr(sqlite3, 'connect', traced)

    def started(self, statement):
        self.statements.append(statement)
        for prefixes, event in self.waiting:
            if statement.startswith(prefixes):
                event.set()

    def event(self, *prefixes):
        event = Event()
        self.waiting.append((prefixes, event))
        return event


def shutdown_keeps_the_deadline(index):
    return calls_end_within(SHORT_SHUTDOWN_BOUND_SECONDS, lambda: index.shutdown(SHORT_SHUTDOWN_DEADLINE_SECONDS))


def only_earlier_scene_workers_left(earlier):
    return wait_until(lambda: not any(thread.name.startswith('scene-') and thread not in earlier for thread in threads()),
                      seconds=10)


class SceneWorkersStartedInThisTest:
    def __init__(self, monkeypatch):
        self.threads, start = [], Thread.start

        def started_and_kept(thread):
            start(thread)
            if thread.name.startswith('scene-'):
                self.threads.append(thread)

        monkeypatch.setattr(Thread, 'start', started_and_kept)

    def have_ended_and_let_go_of_their_connections(self, seconds=10):
        patience = time.monotonic() + seconds
        for thread in list(self.threads):
            thread.join(max(0.0, patience - time.monotonic()))
        return not any(thread.is_alive() for thread in self.threads)


@pytest.fixture
def scene_workers(monkeypatch):
    return SceneWorkersStartedInThisTest(monkeypatch)


def stuck_index(tmp_path, stage, hang):
    calls = []
    media = FakeMedia({'a.mp4': [1] * 20})
    encoder = FakeEncoder()
    kwargs = {'ready': lambda directory: True}

    def source(video_id):
        calls.append('source')
        if stage == 'source':
            hang()
        return SceneSource(Path('a.mp4'), 'v1:a', 40.0, 'a', lambda: calls.append('check'))

    if stage == 'ready':
        kwargs['ready'] = lambda directory: hang() or True
    if stage == 'prepare':
        kwargs.update(ready=lambda directory: False, prepare=hang)
    if stage == 'frames':
        frames = media.scene_frames

        def stuck_frames(path, **options):
            for count, item in enumerate(frames(path, **options)):
                if count == 17:
                    hang()
                yield item

        media.scene_frames = stuck_frames
    if stage == 'encode':
        encode = encoder.encode_images
        encoder.encode_images = lambda pixels: (hang() if len(encoder.batches) == 17 else None) or encode(pixels)
    index = SceneIndex(tmp_path, media, source, lambda: False, encoder=encoder, known=lambda: calls.append('known') or [],
                       **kwargs)
    return index, calls


@pytest.mark.parametrize('stage', ['source', 'ready', 'prepare', 'frames', 'encode'])
def test_shutdown_ends_within_the_deadline_while_the_worker_is_stuck_and_the_late_worker_touches_nothing(
        tmp_path, scene_workers, stage):
    hang = Hang()
    index, calls = stuck_index(tmp_path, stage, hang)
    index.request([1])
    try:
        assert hang.entered.wait(5)
        assert shutdown_keeps_the_deadline(index), (
            f'{stage}: 기한 {SHORT_SHUTDOWN_DEADLINE_SECONDS}초를 준 종료가 {SHORT_SHUTDOWN_BOUND_SECONDS}초 안에 끝나지 않았다')

        database, moved = tmp_path / 'scene_index.sqlite', tmp_path / 'moved.sqlite'
        if database.exists():
            os.replace(database, moved)  # 닫혀 있어야 옮길 수 있다(Windows).
        before = list(calls)
    finally:
        hang.release.set()
    assert scene_workers.have_ended_and_let_go_of_their_connections()
    assert not database.exists() and calls == before
    if moved.exists():
        store = SceneStore(moved)
        stored = store.vectors('v1:a')
        store.close()
        assert stored is not None and stored[0].tolist() == [2.0 * i for i in range(16)]


@pytest.mark.parametrize('callback', ['library', 'source', 'check', 'known'])
def test_library_callback_still_running_when_the_index_closes_cannot_open_the_library_database_again(
        tmp_path, scene_workers, callback):
    hang = Hang()
    database = tmp_path / 'library.sqlite3'
    library = ThreadConnections(database)
    with library() as db:
        db.execute('CREATE TABLE videos (fingerprint TEXT)')

    def read(stage, result):
        if stage == callback:
            hang()
        with library() as db:
            db.execute('SELECT fingerprint FROM videos').fetchall()
        return result

    index = SceneIndex(
        tmp_path, FakeMedia({'a.mp4': [1, 1]}),
        lambda video_id: read('source', SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a', lambda: read('check', None))),
        lambda: False, encoder=FakeEncoder(), ready=lambda directory: True,
        known=lambda: read('known', ['v1:a']), library=lambda: read('library', [SceneVideo(1, 'v1:a')]))
    if callback == 'library':
        index.search('1')
    else:
        index.request([1])
    try:
        assert hang.entered.wait(5)
        index.shutdown(0.05)
        library.close()
        os.replace(database, tmp_path / 'library.moved')
    finally:
        hang.release.set()
    try:
        assert scene_workers.have_ended_and_let_go_of_their_connections()
        assert not database.exists()
    finally:
        library.close()


def test_search_waiting_for_the_model_files_when_the_core_closes_does_not_create_the_library_database_again(
        tmp_path, monkeypatch, scene_workers):
    hang = Hang()
    database = tmp_path / 'data' / 'library.sqlite3'
    core = AppCore(media=Media(), clock=lambda: NOW, database=database)
    read_text = Path.read_text
    monkeypatch.setattr(Path, 'read_text', lambda self, *args, **kwargs: (
        hang() if self.name == 'ready.json' else None) or read_text(self, *args, **kwargs))
    core.request_scene_search('바다')
    try:
        assert hang.entered.wait(5)
        core.close()
        os.replace(database, database.with_name('library.moved'))
    finally:
        hang.release.set()
    assert scene_workers.have_ended_and_let_go_of_their_connections()
    assert not database.exists()


def test_status_request_stop_and_shutdown_do_not_wait_for_a_scene_database_someone_else_has_locked(
        tmp_path, monkeypatch, scene_workers):
    database = tmp_path / 'scene_index.sqlite'
    other = sqlite3.connect(database, isolation_level=None, check_same_thread=False)
    other.execute('BEGIN EXCLUSIVE')
    opening, connect = Event(), sqlite3.connect
    monkeypatch.setattr(sqlite3, 'connect', lambda *args, **kwargs: opening.set() or connect(*args, **kwargs))
    index = SceneIndex(tmp_path, FakeMedia({'a.mp4': [1, 1]}),
                       lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a'), lambda: False,
                       encoder=FakeEncoder(), ready=lambda directory: True, library=lambda: [SceneVideo(1, 'v1:a')])
    index.search('1')
    try:
        assert opening.wait(5)
        ended = calls_end_within(SHORT_SHUTDOWN_BOUND_SECONDS, index.status, lambda: index.request([1]), index.stop,
                                 lambda: index.shutdown(SHORT_SHUTDOWN_DEADLINE_SECONDS))
    finally:
        other.rollback()
        other.close()
    assert ended, '잠긴 장면 DB를 여는 동안 상태·요청·멈춤과 기한을 준 종료가 제때 돌아오지 않았다'
    assert scene_workers.have_ended_and_let_go_of_their_connections()
    with pytest.raises(RuntimeError, match='닫'):
        index.store()
    os.replace(database, tmp_path / 'moved.sqlite')
    late = connect(tmp_path / 'moved.sqlite')
    tables = late.execute('SELECT count(*) FROM sqlite_master').fetchone()[0]
    late.close()
    assert tables == 0


def test_status_request_and_stop_do_not_wait_for_the_path_of_the_scene_database_to_be_resolved(
        tmp_path, monkeypatch, scene_workers):
    hang = Hang()
    (tmp_path / 'scene_index.sqlite').touch()
    index = SceneIndex(tmp_path, FakeMedia({'a.mp4': [1, 1]}),
                       lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a'), lambda: False,
                       encoder=FakeEncoder(), ready=lambda directory: True, library=lambda: [SceneVideo(1, 'v1:a')])
    resolve = Path.resolve
    monkeypatch.setattr(Path, 'resolve', lambda self, *args, **kwargs: (
        hang() if self.name == 'scene_index.sqlite' else None) or resolve(self, *args, **kwargs))
    index.search('1')
    try:
        assert wait_until(lambda: hang.entered.is_set() or not index.search_state().searching)
        ended = calls_end_within(SLOW_MACHINE_SLACK_SECONDS, index.status, lambda: index.request([1]), index.stop)
    finally:
        hang.release.set()
    assert ended, '장면 DB의 경로를 푸는 동안 상태·요청·멈춤이 돌아오지 않았다'
    index.shutdown()
    assert scene_workers.have_ended_and_let_go_of_their_connections()


@pytest.mark.parametrize('work', ['search', 'index'])
def test_core_closes_within_the_deadline_while_a_scene_worker_waits_for_a_locked_library_database(
        tmp_path, scene_workers, work):
    reading = Event()
    database = tmp_path / 'data' / 'library.sqlite3'
    core = AppCore(media=Media(), clock=lambda: NOW, database=database, scene_encoder=FakeEncoder())

    def announced(read):
        def announce_then_read(*args, **kwargs):
            if current_thread().name.startswith('scene-'):
                reading.set()
            return read(*args, **kwargs)
        return announce_then_read

    core.videos, core.video = announced(core.videos), announced(core.video)
    close_connections(database)
    other = sqlite3.connect(database, isolation_level=None, check_same_thread=False)
    other.execute('PRAGMA locking_mode = EXCLUSIVE')
    other.execute('BEGIN EXCLUSIVE')
    other.execute('SELECT count(*) FROM videos').fetchall()
    if work == 'search':
        core.request_scene_search('바다')
    else:
        core.request_scene_index([1])
    try:
        assert reading.wait(5)
        ended = calls_end_within(SCENE_SHUTDOWN_WAIT_SECONDS + SLOW_MACHINE_SLACK_SECONDS, core.close)
    finally:
        other.rollback()
        other.close()
    assert ended, '장면 작업자가 잠긴 라이브러리 DB를 기다리는 동안 AppCore.close()가 기한 안에 끝나지 않았다'
    assert scene_workers.have_ended_and_let_go_of_their_connections()
    os.replace(database, database.with_name('library.moved'))
    assert not database.exists()


def test_shutdown_does_not_wait_for_a_write_another_connection_blocks_and_the_late_write_is_not_kept(
        tmp_path, monkeypatch, scene_workers):
    database = tmp_path / 'scene_index.sqlite'
    index = SceneIndex(tmp_path, FakeMedia({'a.mp4': [1, 1]}),
                       lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a'), lambda: False,
                       encoder=FakeEncoder(), ready=lambda directory: True)
    assert index.store().progress('v1:a') == (0.0, False)
    writing = SqlStarted(monkeypatch, database).event('INSERT', 'BEGIN IMMEDIATE')
    other = sqlite3.connect(database, isolation_level=None, check_same_thread=False)
    other.execute('BEGIN IMMEDIATE')
    index.request([1])
    try:
        assert writing.wait(5)
        ended = shutdown_keeps_the_deadline(index)
    finally:
        other.rollback()
        other.close()
    assert ended, '다른 연결이 막은 쓰기를 종료가 기한을 넘겨 기다렸다'
    assert scene_workers.have_ended_and_let_go_of_their_connections()
    os.replace(database, tmp_path / 'moved.sqlite')
    store = SceneStore(tmp_path / 'moved.sqlite')
    try:
        assert store.vectors('v1:a') is None and store.progress('v1:a') == (0.0, False)
    finally:
        store.close()


def test_commit_that_was_waiting_for_another_connection_when_the_deadline_passed_is_not_kept(
        tmp_path, monkeypatch, scene_workers):
    database = tmp_path / 'scene_index.sqlite'
    index = SceneIndex(tmp_path, FakeMedia({'a.mp4': [1, 1]}),
                       lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a'), lambda: False,
                       encoder=FakeEncoder(), ready=lambda directory: True)
    assert index.store().progress('v1:a') == (0.0, False)
    close_connections(database)
    other = sqlite3.connect(database, isolation_level=None, check_same_thread=False)
    assert other.execute('PRAGMA journal_mode = DELETE').fetchone()[0] == 'delete'
    other.execute('BEGIN')
    other.execute('SELECT count(*) FROM sqlite_master').fetchall()
    committing = SqlStarted(monkeypatch, database).event('COMMIT')
    index.request([1])
    try:
        assert committing.wait(5)
        ended = shutdown_keeps_the_deadline(index)
    finally:
        other.rollback()
        other.close()
    assert ended, '다른 연결을 기다리는 COMMIT을 종료가 기한을 넘겨 기다렸다'
    assert scene_workers.have_ended_and_let_go_of_their_connections()
    os.replace(database, tmp_path / 'moved.sqlite')
    store = SceneStore(tmp_path / 'moved.sqlite')
    try:
        assert store.vectors('v1:a') is None and store.progress('v1:a') == (0.0, False)
    finally:
        store.close()


def test_tables_are_not_created_after_the_deadline_when_another_connection_blocked_creating_them(
        tmp_path, monkeypatch, scene_workers):
    database = tmp_path / 'scene_index.sqlite'
    other = sqlite3.connect(database, isolation_level=None, check_same_thread=False)
    assert other.execute('PRAGMA journal_mode = WAL').fetchone()[0] == 'wal'
    other.execute('BEGIN IMMEDIATE')
    creating = SqlStarted(monkeypatch, database).event('BEGIN IMMEDIATE', 'CREATE TABLE')
    index = SceneIndex(tmp_path, FakeMedia({'a.mp4': [1, 1]}),
                       lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a'), lambda: False,
                       encoder=FakeEncoder(), ready=lambda directory: True, library=lambda: [SceneVideo(1, 'v1:a')])
    index.search('1')
    try:
        assert creating.wait(5)
        ended = shutdown_keeps_the_deadline(index)
    finally:
        other.rollback()
    assert ended, '다른 연결이 막은 표 만들기를 종료가 기한을 넘겨 기다렸다'
    assert scene_workers.have_ended_and_let_go_of_their_connections()
    tables = other.execute('SELECT count(*) FROM sqlite_master').fetchone()[0]
    other.close()
    assert tables == 0
    os.replace(database, tmp_path / 'moved.sqlite')


class WhileWarning(logging.Handler):
    def __init__(self, act):
        super().__init__(logging.WARNING)
        self.act, self.acted = act, False

    def emit(self, record):
        if not self.acted:
            self.acted = True
            self.act()


class DeadlineAnnouncedTo:
    def __init__(self, store, monkeypatch):
        self.monotonic_time, close_by = None, store.close_by

        def announced_and_kept(deadline):
            self.monotonic_time = deadline
            close_by(deadline)

        monkeypatch.setattr(store, 'close_by', announced_and_kept)

    def wait_until_it_has_passed(self):
        assert self.monotonic_time is not None, '저장소에 닫는 기한을 알리지 않았다'
        never_set = Event()
        while (left := self.monotonic_time - time.monotonic()) > 0:
            never_set.wait(left)


def locked_by_another_connection(database, waiting_in):
    other = sqlite3.connect(database, isolation_level=None, check_same_thread=False)
    if waiting_in == 'COMMIT':
        assert other.execute('PRAGMA journal_mode = DELETE').fetchone()[0] == 'delete'
        other.execute('BEGIN')
        other.execute('SELECT count(*) FROM sqlite_master').fetchall()
    else:
        other.execute('BEGIN EXCLUSIVE')
    return other


def one_scene_written_from_another_thread(store):
    def write():
        try:
            store.append('v1:b', [0.0], np.eye(1, 4), sampled_until=2.0)
        except SceneStoreClosed:
            pass

    return Thread(target=write, name='scene-test-writer', daemon=True)


@pytest.mark.parametrize('waiting_in', ['the write lock', 'COMMIT'])
def test_write_whose_lock_is_released_while_the_shutdown_warning_is_logged_is_not_kept(
        tmp_path, monkeypatch, scene_workers, waiting_in):
    hang = Hang()
    index, _ = stuck_index(tmp_path, 'source', hang)
    database = tmp_path / 'scene_index.sqlite'
    store = index.store()
    assert store.progress('v1:b') == (0.0, False)
    close_connections(database)
    other = locked_by_another_connection(database, waiting_in)
    sql = SqlStarted(monkeypatch, database)
    waiting = sql.event('COMMIT') if waiting_in == 'COMMIT' else sql.event('INSERT', 'BEGIN IMMEDIATE')
    writer = one_scene_written_from_another_thread(store)
    deadline = DeadlineAnnouncedTo(store, monkeypatch)

    def release_the_lock_once_the_deadline_has_passed_and_let_the_writer_end():
        deadline.wait_until_it_has_passed()
        other.rollback()
        writer.join(SLOW_MACHINE_SLACK_SECONDS)

    warning = WhileWarning(release_the_lock_once_the_deadline_has_passed_and_let_the_writer_end)
    logger = logging.getLogger('my_video_manager.scene_index')
    index.request([1])
    try:
        assert hang.entered.wait(5)
        writer.start()
        assert waiting.wait(5)
        logger.addHandler(warning)
        ended = calls_end_within(SHORT_SHUTDOWN_BOUND_SECONDS + SLOW_MACHINE_SLACK_SECONDS,
                                 lambda: index.shutdown(SHORT_SHUTDOWN_DEADLINE_SECONDS))
    finally:
        logger.removeHandler(warning)
        hang.release.set()
        if other.in_transaction:
            other.rollback()
    assert ended and warning.acted, '기한이 지나 경고를 쓰는 동안 잠금을 풀지 못했다'
    writer.join(10)
    assert not writer.is_alive() and scene_workers.have_ended_and_let_go_of_their_connections()
    kept = other.execute('SELECT count(*) FROM scene_vectors').fetchone()[0]
    other.close()
    assert kept == 0, '종료 기한이 지난 뒤에 풀린 쓰기가 커밋됐다'
    os.replace(database, tmp_path / 'moved.sqlite')


def test_write_whose_lock_is_released_after_the_store_was_closed_directly_is_not_kept(tmp_path, monkeypatch):
    database = tmp_path / 'scene_index.sqlite'
    store = SceneStore(database)
    assert store.progress('v1:b') == (0.0, False)
    close_connections(database)
    other = locked_by_another_connection(database, 'the write lock')
    waiting = SqlStarted(monkeypatch, database).event('INSERT', 'BEGIN IMMEDIATE')
    writer = one_scene_written_from_another_thread(store)
    writer.start()
    try:
        assert waiting.wait(5)
        ended = calls_end_within(SHORT_SHUTDOWN_BOUND_SECONDS, lambda: store.close(SHORT_SHUTDOWN_DEADLINE_SECONDS))
    finally:
        other.rollback()
    assert ended, '다른 연결이 막은 쓰기를 닫기가 기한을 넘겨 기다렸다'
    writer.join(10)
    assert not writer.is_alive()
    kept = other.execute('SELECT count(*) FROM scene_vectors').fetchone()[0]
    other.close()
    assert kept == 0
    os.replace(database, tmp_path / 'moved.sqlite')


def test_statement_running_when_the_deadline_comes_is_cut_and_the_rest_of_the_write_does_not_run(tmp_path, monkeypatch):
    database = tmp_path / 'scene_index.sqlite'
    store = SceneStore(database)
    assert store.progress('v1:b') == (0.0, False)
    sql = SqlStarted(monkeypatch, database)
    record, inserting, resume = sql.started, Event(), Event()

    def held_at_the_first_insert(statement):
        record(statement)
        if statement.startswith('INSERT') and not inserting.is_set():
            inserting.set()
            assert resume.wait(10)

    sql.started = held_at_the_first_insert

    with ThreadPoolExecutor(max_workers=1) as writer:
        writing = writer.submit(store.append, 'v1:b', [0.0, 2.0], np.eye(2, 4), sampled_until=4.0)
        try:
            assert inserting.wait(5)
            ended = calls_end_within(SHORT_SHUTDOWN_BOUND_SECONDS, lambda: store.close(SHORT_SHUTDOWN_DEADLINE_SECONDS))
        finally:
            resume.set()
        assert ended
        with pytest.raises(SceneStoreClosed):
            writing.result(10)
    assert not any(statement.startswith('INSERT INTO scene_videos') for statement in sql.statements)
    os.replace(database, tmp_path / 'moved.sqlite')


def test_requests_after_shutdown_are_ignored_and_the_store_stays_closed(tmp_path):
    media = FakeMedia({'a.mp4': [1, 1]})
    index = SceneIndex(tmp_path, media, lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a'), lambda: False,
                       encoder=FakeEncoder(), ready=lambda directory: True)
    index.request([1])
    assert wait_until(lambda: not index.status().running)
    store = index.store()
    assert store.vectors('v1:a') is not None and store.cached_bytes
    index.shutdown()
    index.request([1])
    assert not index.status().running and media.seen == [('a.mp4', 0.0), ('a.mp4', 2.0)]
    for use in (lambda: store.progress('v1:a'), lambda: store.vectors('v1:a'), store.indexed,
                lambda: store.append('v1:a', [4.0], [[1.0]], 6.0), lambda: store.finish('v1:a', 6.0),
                lambda: store.prune([]), index.store, index.indexed):
        with pytest.raises(RuntimeError, match='닫'):
            use()
    os.replace(tmp_path / 'scene_index.sqlite', tmp_path / 'moved.sqlite')
    index.shutdown()


CHILD = r'''
import json, os, sys, threading, time
from pathlib import Path
from threading import Event

sys.path.insert(0, sys.argv[1])
data, mode = Path(sys.argv[2]), sys.argv[3]
entered, never = Event(), Event()

def hang(*args, **kwargs):
    entered.set()
    never.wait()

from test_scene_index import FakeEncoder, FakeMedia
result = {}
if mode == 'index':
    from my_video_manager.scene_index import SceneIndex, SceneSource
    encoder = FakeEncoder()
    encoder.encode_images = hang
    index = SceneIndex(data, FakeMedia({'a.mp4': [1] * 4}), lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 8.0, 'a'),
                       lambda: False, encoder=encoder, ready=lambda directory: True)
    index.request([1])
    assert entered.wait(10)
    started = time.monotonic()
    index.shutdown()
    result['shutdown'] = time.monotonic() - started
else:
    from my_video_manager.core import AppCore
    from test_library import NOW, Media, video_file

    class SceneMedia(Media, FakeMedia):
        def __init__(self):
            Media.__init__(self)
            FakeMedia.__init__(self, {'a.mkv': [1] * 4})
            self.duration = 60

    encoder = FakeEncoder()
    core = AppCore(media=SceneMedia(), clock=lambda: NOW, database=data / 'library.sqlite3', scene_encoder=encoder)
    path = video_file(data / 'videos', 'a.mkv', b'a.mkv')
    core.add_file(path)
    video, = core.videos()
    if mode == 'core-file':
        stat = Path.stat
        Path.stat = lambda self, **kwargs: hang() if self.name == 'a.mkv' else stat(self, **kwargs)
    else:
        encoder.encode_images = hang
    core.request_scene_index([video.id])
    assert entered.wait(10)
    started = time.monotonic()
    core.close()
    result['shutdown'] = time.monotonic() - started
    os.replace(data / 'library.sqlite3', data / 'library.moved')
if (data / 'scene_index.sqlite').exists():
    os.replace(data / 'scene_index.sqlite', data / 'scene_index.moved')
result['stuck'] = sorted(thread.name for thread in threading.enumerate() if thread.name.startswith('scene-'))
print(json.dumps(result), flush=True)
'''


@pytest.mark.parametrize('mode', ['index', 'core-file', 'core-encode'])
def test_process_exits_within_the_deadline_while_the_scene_worker_is_stuck(tmp_path, mode):
    script = tmp_path / 'child.py'
    script.write_text(CHILD, encoding='utf-8')
    started = time.monotonic()
    try:
        done = subprocess.run([sys.executable, str(script), str(Path(__file__).parent), str(tmp_path / 'data'), mode],
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=40)
    except subprocess.TimeoutExpired as error:
        pytest.fail(f'프로세스가 40초 안에 끝나지 않았다: {error.stdout!r} {error.stderr!r}')
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result['stuck'] == ['scene-index']
    assert result['shutdown'] < SCENE_SHUTDOWN_WAIT_SECONDS + SLOW_MACHINE_SLACK_SECONDS
    assert time.monotonic() - started < 40
    assert not (tmp_path / 'data' / 'scene_index.sqlite').exists() and not (tmp_path / 'data' / 'library.sqlite3').exists()


@pytest.mark.parametrize('reopen', [False, True])
def test_cancelled_summary_does_not_wait_for_a_locked_scene_database(tmp_path, monkeypatch, reopen):
    database = tmp_path / 'scene_index.sqlite'
    store = SceneStore(database)
    store.append('a', [0.0], [np.ones(4)], 2.0)
    assert store.finish('a', 2.0)
    if reopen:
        store.close()
        store = SceneStore(database)
    writing = SqlStarted(monkeypatch, database).event('BEGIN IMMEDIATE')
    cancel = Event()
    with closing(sqlite3.connect(database)) as other, ThreadPoolExecutor(max_workers=1) as pool:
        other.execute('DELETE FROM scene_summaries')
        other.commit()
        other.execute('BEGIN IMMEDIATE')
        try:
            result = pool.submit(store.summaries, ['a'], cancelled=cancel.is_set)
            assert writing.wait(5)
            cancel.set()
            assert result.result(timeout=2) == {}
        finally:
            other.rollback()
            store.close()
        assert not other.execute('SELECT * FROM scene_summaries').fetchall()


def test_cancelled_summary_is_rolled_back_before_commit_and_can_be_retried(tmp_path, monkeypatch):
    database = tmp_path / 'scene_index.sqlite'
    store = SceneStore(database)
    cancel = Event()
    summarize = store._summarize

    def cancel_after_insert(db, fingerprint):
        summary = summarize(db, fingerprint)
        cancel.set()
        return summary

    try:
        store.append('a', [0.0], [np.ones(4)], 2.0)
        assert store.finish('a', 2.0)
        with closing(sqlite3.connect(database)) as other:
            other.execute('DELETE FROM scene_summaries')
            other.commit()
            with monkeypatch.context() as patch:
                patch.setattr(store, '_summarize', cancel_after_insert)
                assert store.summaries(['a'], cancelled=cancel.is_set) == {}
            assert not other.execute('SELECT * FROM scene_summaries').fetchall()
            assert 'a' in store.summaries(['a'])
    finally:
        store.close()

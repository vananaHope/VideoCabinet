"""진행 막대 미리보기 장면: AppCore + 가짜 미디어로 준비·찾기·취소·조용한 실패를 확인한다."""
from pathlib import Path
import shutil
from threading import Event
import time

import pytest

from my_video_manager.core import AppCore
from my_video_manager.backup import create_backup
from my_video_manager.seek_preview import coarse_first, preview_times
from test_library import NOW, Media, video_file


class PreviewMedia(Media):
    """장면 바이트에 경로 이름과 시각을 담는다. gate를 걸면 그 경로의 장면을 내보내기 전에 기다린다."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.gates = {}
        self.fail = set()

    def capture_frames(self, path, times, *, size, cancellation):
        self.calls.append(path.name)
        if path.name in self.fail:
            raise RuntimeError('ffmpeg failed')
        for seconds in times:
            gate = self.gates.get(path.name)
            while gate is not None and not gate.wait(0.01):
                if cancellation.is_set():
                    return
            if cancellation.is_set():
                return
            yield seconds, f'{path.name}@{seconds:g}'.encode()


def wait_until(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate()


@pytest.fixture
def media():
    return PreviewMedia()


@pytest.fixture
def core(tmp_path, media):
    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3')
    for name in ('a.mkv', 'b.mkv'):
        core.add_file(video_file(tmp_path / 'videos', name, name.encode()))
    return core


def ids(core):
    return {Path(v.locations[0].path).name: v.id for v in core.videos()}


def image(core, video_id, seconds):
    frame = core.seek_preview(video_id, seconds)
    return frame and frame.image.decode()


def complete(core, video, duration=100):
    """모든 장면이 준비됐다. 거친 간격부터 채우므로 끝 장면만으로는 다 됐는지 알 수 없다."""
    frame = core.seek_preview
    return all(frame(video, t) is not None and frame(video, t).seconds == t for t in preview_times(duration))


@pytest.mark.parametrize('duration,expected', [
    (0, ()), (-1, ()), (float('nan'), ()),
    (0.5, (0.25,)), (3, (0.5, 1.5, 2.5)), (3.5, (0.5833, 1.75, 2.9167)),
])
def test_short_videos_get_one_frame_per_second_centered_in_each_slot(duration, expected):
    assert preview_times(duration) == pytest.approx(expected, abs=1e-4)


def test_long_videos_are_capped_at_one_hundred_frames():
    times = preview_times(7200)
    assert len(times) == 100
    assert times[0] == 36 and times[-1] == 7164


def test_prepares_on_switch_and_returns_the_nearest_frame(core, media):
    video = ids(core)['a.mkv']
    assert core.seek_preview(video, 10) is None
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    assert image(core, video, 0) == 'a.mkv@0.5'
    assert image(core, video, 49.9) == 'a.mkv@49.5'
    assert image(core, video, 100) == 'a.mkv@99.5'
    assert core.seek_preview(video, 49.9).seconds == 49.5
    # 다른 영상의 장면을 묻거나, 같은 영상을 다시 열면 새로 만들지 않는다.
    assert core.seek_preview(ids(core)['b.mkv'], 10) is None
    core.switch_to(video, start=20)
    assert media.calls == ['a.mkv']


def test_switching_or_ending_cancels_and_never_mixes_videos(core, media):
    a, b = ids(core)['a.mkv'], ids(core)['b.mkv']
    media.gates['a.mkv'] = gate = Event()
    core.switch_to(a)
    wait_until(lambda: media.calls == ['a.mkv'])
    core.switch_to(b)
    gate.set()
    wait_until(lambda: complete(core, b))
    assert core.seek_preview(a, 10) is None
    assert image(core, b, 10.2) == 'b.mkv@10.5'

    core.end_playback()
    assert core.seek_preview(b, 10) is None
    wait_until(lambda: saved_ready(core, b) == 100)
    # 다시 열면 저장분을 쓴다. 장면을 하나도 못 만든 영상은 다시 만든다.
    core.switch_to(b)
    wait_until(lambda: complete(core, b))
    core.switch_to(a)
    wait_until(lambda: complete(core, a))
    assert media.calls == ['a.mkv', 'b.mkv', 'a.mkv']


def test_highlight_reel_style_start_also_prepares(core):
    video = ids(core)['b.mkv']
    core.playback.start(video, 0, record_viewing=False)
    wait_until(lambda: image(core, video, 5) is not None)


def test_missing_file_changed_file_and_media_failure_are_silent(core, media, tmp_path):
    a, b = ids(core)['a.mkv'], ids(core)['b.mkv']
    (tmp_path / 'videos/a.mkv').write_bytes(b'different content')
    core.switch_to(a)
    media.fail.add('b.mkv')
    core.switch_to(b)
    shutil.move(tmp_path / 'videos/a.mkv', tmp_path / 'gone.mkv')
    core.playback.start(a, 0, record_viewing=False)
    core.end_playback()
    time.sleep(0.1)
    for video in (a, b):
        assert core.seek_preview(video, 10) is None
    assert 'a.mkv' not in media.calls


def test_media_without_preview_frames_shows_time_only(tmp_path):
    core = AppCore(media=Media(), clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3')
    core.add_file(video_file(tmp_path / 'videos'))
    video, = core.videos()
    core.switch_to(video.id)
    assert core.seek_preview(video.id, 10) is None


def test_coarse_first_order_covers_the_whole_bar_early():
    times = tuple(range(10))
    order = coarse_first(times)
    assert order[:3] == [0, 9, 4]
    assert sorted(order) == list(times)
    assert coarse_first((1,)) == [1] and coarse_first(()) == []


def test_partly_prepared_video_already_answers_everywhere(core, media):
    video = ids(core)['a.mkv']
    media.gates['a.mkv'] = gate = Event()
    released = []

    def frames(path, times, *, size, cancellation):
        # 앞의 세 장만 내보내고 멈춘다.
        for seconds in list(times)[:3]:
            released.append(seconds)
            yield seconds, f'a@{seconds:g}'.encode()
        gate.wait(5)
    media.capture_frames = frames
    core.switch_to(video)
    wait_until(lambda: len(released) == 3 and image(core, video, 50) is not None)
    assert image(core, video, 0) == 'a@0.5'
    assert image(core, video, 60) == 'a@49.5'
    assert image(core, video, 100) == 'a@99.5'
    gate.set()


def test_every_new_frame_is_announced_until_cancelled(core, media):
    a, b = ids(core)['a.mkv'], ids(core)['b.mkv']
    announced = []
    core.subscribe_seek_previews(announced.append)
    core.switch_to(a)
    wait_until(lambda: len(announced) == 100)
    assert set(announced) == {a}
    media.gates['b.mkv'] = gate = Event()
    core.switch_to(b)
    core.end_playback()
    gate.set()
    time.sleep(0.1)
    assert len(announced) == 100


def test_looking_up_frames_never_touches_the_media(core, media):
    video = ids(core)['a.mkv']
    core.switch_to(video)
    wait_until(lambda: image(core, video, 99.5) is not None)
    calls = list(media.calls)
    for step in range(2000):
        assert core.seek_preview(video, step / 20) is not None
    assert media.calls == calls


def prepared(core, video):
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    core.end_playback()
    wait_until(lambda: saved_ready(core, video) == 100)


def saved_archive(path):
    """저장분을 메모리로 읽은 뒤 해석해 파일을 잡고 있는 시간을 읽는 순간으로 줄인다."""
    import io
    import zipfile
    return zipfile.ZipFile(io.BytesIO(path.read_bytes()))


def saved_ready(core, video):
    """저장분에 담긴 장면 수. 앱이 쓰는 중(.tmp가 있음)이면 읽지 않는다.

    Windows에서는 읽는 순간이 앱의 바꿔치기(.tmp → 저장분)와 겹치기만 해도 그 저장이 접근 거부로 실패한다.
    """
    import json
    import zipfile
    path = core.database.parent / 'previews' / (core.video(video).fingerprint.split(':')[-1] + '.preview.zip')
    if any(path.parent.glob('*.tmp')):
        return 0
    try:
        with saved_archive(path) as archive:
            return len(json.loads(archive.read('manifest.json'))['ready'])
    except (OSError, zipfile.BadZipFile, KeyError, ValueError):  # 아직 없거나 덜 쓰인 파일
        return 0


def cache_files(core):
    return sorted((core.database.parent / 'previews').glob('*'))


def test_reopening_uses_the_saved_frames_without_media(core, media):
    video = ids(core)['a.mkv']
    prepared(core, video)
    assert len(cache_files(core)) == 1
    reopened = AppCore(media=media, clock=lambda: NOW, database=core.database)
    reopened.switch_to(video)
    wait_until(lambda: complete(reopened, video))
    assert image(reopened, video, 49.9) == 'a.mkv@49.5'
    assert media.calls == ['a.mkv']


def test_moved_video_with_the_same_fingerprint_reuses_frames(core, media, tmp_path):
    video = ids(core)['a.mkv']
    prepared(core, video)
    moved = tmp_path / 'elsewhere/renamed.mkv'
    moved.parent.mkdir()
    shutil.move(tmp_path / 'videos/a.mkv', moved)
    core.reconnect_video(video, moved)
    core.switch_to(video)
    wait_until(lambda: image(core, video, 10.2) == 'a.mkv@10.5')
    assert media.calls == ['a.mkv']


@pytest.mark.parametrize('damage', ['garbage', 'format', 'times', 'list', 'negative', 'duplicate', 'empty',
                                    'oversized_frame', 'oversized_manifest'])
def test_broken_or_different_saved_frames_are_rebuilt(core, media, damage):
    import json
    import zipfile
    video = ids(core)['a.mkv']
    prepared(core, video)
    saved, = cache_files(core)
    if damage == 'garbage':
        saved.write_bytes(b'not a zip')
    else:
        with zipfile.ZipFile(saved) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            frames = {name: archive.read(name) for name in archive.namelist() if name != 'manifest.json'}
        if damage == 'format':
            manifest['format'] = 0
        elif damage == 'times':
            manifest['times'].pop()
        elif damage == 'list':
            manifest = []
        elif damage == 'negative':
            manifest['ready'][-1] = -1
            frames['-1.jpg'] = b'wrong frame'
        elif damage == 'duplicate':
            manifest['ready'].append(0)
        elif damage == 'empty':
            frames['0.jpg'] = b''
        elif damage == 'oversized_frame':
            frames['0.jpg'] = b'x' * (1024 * 1024 + 1)
        elif damage == 'oversized_manifest':
            manifest['extra'] = 'x' * (16 * 1024)
        with zipfile.ZipFile(saved, 'w') as archive:
            archive.writestr('manifest.json', json.dumps(manifest))
            for name, data in frames.items():
                archive.writestr(name, data)
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    assert media.calls == ['a.mkv', 'a.mkv']
    core.end_playback()
    wait_until(lambda: saved_ready(core, video) == 100)
    reopened = AppCore(media=media, clock=lambda: NOW, database=core.database)
    reopened.switch_to(video)
    wait_until(lambda: image(reopened, video, 99.5) is not None)
    assert media.calls == ['a.mkv', 'a.mkv']


def test_stopped_preparation_resumes_with_only_the_missing_frames(core, media):
    video = ids(core)['a.mkv']
    asked = []
    original = media.capture_frames

    def stops_after_25(path, times, *, size, cancellation):
        times = list(times)
        asked.append(len(times))
        for count, frame in enumerate(original(path, times, size=size, cancellation=cancellation)):
            if count == 25:
                raise RuntimeError('drive removed')
            yield frame
    media.capture_frames = stops_after_25
    core.switch_to(video)
    # 20장째의 중간 저장이 아니라 멈출 때의 마지막 저장까지 기다린다.
    wait_until(lambda: saved_ready(core, video) == 25)
    core.end_playback()
    media.capture_frames = lambda path, times, **kwargs: _record(asked, original, path, times, **kwargs)
    core.switch_to(video)
    wait_until(lambda: len(asked) == 2 and image(core, video, 99.5) is not None and image(core, video, 50.6) == 'a.mkv@50.5')
    assert asked == [100, 75]


def _record(asked, original, path, times, **kwargs):
    times = list(times)
    asked.append(len(times))
    return original(path, times, **kwargs)


def test_backups_and_database_version_ignore_saved_frames(core, tmp_path):
    import sqlite3
    import zipfile
    with sqlite3.connect(core.database) as db:
        version = db.execute('PRAGMA user_version').fetchone()[0]
    prepared(core, ids(core)['a.mkv'])
    assert cache_files(core)
    for include_thumbnails in (False, True):
        destination = tmp_path / f'backup-{include_thumbnails}.zip'
        create_backup(core.database, destination, include_thumbnails=include_thumbnails)
        with zipfile.ZipFile(destination) as archive:
            names = archive.namelist()
        assert not [name for name in names if 'preview' in name], names
    with sqlite3.connect(core.database) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == version


def test_linked_cache_keeps_external_archives_and_prepares_in_memory(core, tmp_path, make_directory_link):
    from my_video_manager.seek_preview import PreviewCache
    cache = PreviewCache(core.database.parent / 'previews')
    outside = tmp_path / 'other'
    outside.mkdir()
    make_directory_link(cache.directory, outside)
    video = ids(core)['a.mkv']
    path = cache.path(core.video(video).fingerprint)
    path.write_bytes(b'other archive')
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    core.playback.end()
    core.close()
    assert path.read_bytes() == b'other archive'
    assert list(outside.iterdir()) == [outside / path.name]


def test_pruning_a_linked_cache_leaves_other_archives(tmp_path, make_directory_link, monkeypatch):
    from my_video_manager import seek_preview
    outside = tmp_path / 'other'
    outside.mkdir()
    cache = seek_preview.PreviewCache(tmp_path / 'previews')
    make_directory_link(cache.directory, outside)
    saved = cache.path('e' * 64)
    saved.write_bytes(b'other')
    monkeypatch.setattr(seek_preview, 'PREVIEW_CACHE_LIMIT', 0)
    cache.prune(keep=set())
    assert saved.read_bytes() == b'other'


def test_failing_to_save_does_not_stop_preparation(core, monkeypatch):
    from my_video_manager.seek_preview import PreviewCache

    def full_disk(*args, **kwargs):
        raise OSError('No space left on device')
    monkeypatch.setattr(PreviewCache, 'save', full_disk)
    video = ids(core)['a.mkv']
    core.switch_to(video)
    wait_until(lambda: complete(core, video))


def test_undeletable_broken_cache_still_prepares(core, media, monkeypatch):
    video = ids(core)['a.mkv']
    prepared(core, video)
    saved, = cache_files(core)
    saved.write_bytes(b'not a zip')
    original = Path.unlink

    def locked(self, *args, **kwargs):
        if self == saved:
            raise PermissionError('in use')
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'unlink', locked)
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    assert media.calls == ['a.mkv', 'a.mkv']


@pytest.fixture
def three(tmp_path, media):
    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3')
    for name in ('a.mkv', 'b.mkv', 'c.mkv'):
        core.add_file(video_file(tmp_path / 'videos', name, name.encode()))
    return core


def saved_names(core):
    names = []
    for path in sorted((core.database.parent / 'previews').glob('*.preview.zip')):  # 쓰는 중인 .tmp는 뺀다.
        with saved_archive(path) as archive:
            names.append(archive.read('0.jpg').decode().split('@')[0])
    return sorted(names)


def limit_to_two(monkeypatch, core):
    from my_video_manager import seek_preview
    prepared(core, ids(core)['a.mkv'])
    size, = (path.stat().st_size for path in cache_files(core))
    monkeypatch.setattr(seek_preview, 'PREVIEW_CACHE_LIMIT', size * 2 + size // 2)


def test_cache_limit_only_counts_and_removes_own_files(core, monkeypatch):
    from my_video_manager import seek_preview
    cache = seek_preview.PreviewCache(core.database.parent / 'previews')
    cache.directory.mkdir()
    personal = cache.directory / '여행.preview.zip'
    personal.write_bytes(b'personal file')
    first = core.video(ids(core)['a.mkv']).fingerprint
    second = core.video(ids(core)['b.mkv']).fingerprint
    cache.save(first, (1,), {1: b'a'})
    monkeypatch.setattr(seek_preview, 'PREVIEW_CACHE_LIMIT', cache.path(first).stat().st_size)
    cache.prune(keep=set())
    assert personal.read_bytes() == b'personal file'
    assert cache.path(first).exists()
    cache.save(second, (1,), {1: b'b'})
    assert personal.read_bytes() == b'personal file'
    assert not cache.path(first).exists()
    assert cache.load(second, (1,)) == {1: b'b'}


def test_reading_and_pruning_leave_a_hard_linked_preview_untouched(tmp_path, monkeypatch):
    from my_video_manager import seek_preview
    cache = seek_preview.PreviewCache(tmp_path)
    fingerprint = 'd' * 64
    cache.save(fingerprint, (1,), {1: b'old image'})
    target, original = cache.path(fingerprint), tmp_path / 'other.zip'
    original.hardlink_to(target)
    saved = original.stat().st_mtime_ns
    assert cache.load(fingerprint, (1,)) == {}
    assert original.stat().st_mtime_ns == saved
    monkeypatch.setattr(seek_preview, 'PREVIEW_CACHE_LIMIT', 0)
    cache.prune(keep=set())
    assert target.samefile(original)


def test_prune_leaves_links_even_if_the_name_matches(tmp_path, monkeypatch):
    from my_video_manager import seek_preview
    cache = seek_preview.PreviewCache(tmp_path)
    other = tmp_path / 'other.zip'
    other.write_bytes(b'not a cache')
    link = cache.path('a' * 64)
    try:
        link.symlink_to(other)
    except OSError:
        pytest.skip('심볼릭 링크를 만들 수 없는 환경')
    monkeypatch.setattr(seek_preview, 'PREVIEW_CACHE_LIMIT', 0)
    cache.prune(keep=set())
    assert link.is_symlink()
    assert other.read_bytes() == b'not a cache'


def test_cache_over_the_limit_drops_least_recently_used(three, media, monkeypatch):
    core = three
    limit_to_two(monkeypatch, core)
    time.sleep(0.02)
    prepared(core, ids(core)['b.mkv'])
    time.sleep(0.02)
    # a를 다시 열면 "최근에 씀"이 되어 b가 먼저 지워진다.
    prepared(core, ids(core)['a.mkv'])
    time.sleep(0.02)
    prepared(core, ids(core)['c.mkv'])
    assert saved_names(core) == ['a.mkv', 'c.mkv']
    # 지운 영상을 다시 열면 장면을 다시 만든다.
    prepared(core, ids(core)['b.mkv'])
    assert media.calls == ['a.mkv', 'b.mkv', 'c.mkv', 'b.mkv']
    assert saved_names(core) == ['b.mkv', 'c.mkv']


def test_playing_video_is_kept_even_over_the_limit(three, media, monkeypatch):
    from my_video_manager import seek_preview
    core = three
    limit_to_two(monkeypatch, core)
    monkeypatch.setattr(seek_preview, 'PREVIEW_CACHE_LIMIT', 1)
    video = ids(core)['b.mkv']
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    wait_until(lambda: saved_names(core) == ['b.mkv'])
    assert image(core, video, 50.2) == 'b.mkv@50.5'


def test_unwritable_use_time_still_reuses_saved_frames(core, media, monkeypatch):
    import os
    video = ids(core)['a.mkv']
    prepared(core, video)

    def read_only(*args, **kwargs):
        raise PermissionError('read-only')
    monkeypatch.setattr(os, 'utime', read_only)
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    assert media.calls == ['a.mkv']
    assert len(cache_files(core)) == 1


def test_video_still_checking_its_file_keeps_its_saved_frames(core, media, monkeypatch):
    """A에서 B로 바꾼 직후, B의 파일 지문을 확인하는 동안 A가 남은 장면을 저장해도 B의 저장분은 지우지 않는다."""
    from my_video_manager import seek_preview
    a, b = ids(core)['a.mkv'], ids(core)['b.mkv']
    prepared(core, b)
    size, = (path.stat().st_size for path in cache_files(core))
    monkeypatch.setattr(seek_preview, 'PREVIEW_CACHE_LIMIT', size + 1)
    original = media.capture_frames

    def five_then_wait(path, times, *, size, cancellation):
        if path.name != 'a.mkv':
            yield from original(path, times, size=size, cancellation=cancellation)
            return
        yield from list(original(path, list(times)[:5], size=size, cancellation=cancellation))
        cancellation.wait()
    media.capture_frames = five_then_wait
    checked = Event()
    fingerprint = seek_preview._fingerprint

    def slow_check(path):
        if path.name == 'b.mkv':
            checked.wait(5)
        return fingerprint(path)
    monkeypatch.setattr(seek_preview, '_fingerprint', slow_check)
    core.switch_to(a)
    wait_until(lambda: sum(image(core, a, t) == f'a.mkv@{t:g}' for t in preview_times(100)) == 5)
    core.switch_to(b)
    wait_until(lambda: saved_ready(core, a) == 5)
    checked.set()
    wait_until(lambda: complete(core, b))
    assert media.calls == ['b.mkv', 'a.mkv']


def saved_path(core, video):
    return core.database.parent / 'previews' / (core.video(video).fingerprint.split(':')[-1] + '.preview.zip')


def lock_saved_file(monkeypatch, decide):
    """저장분으로 바꿔치기할 때 대상 파일을 다른 핸들이 잡고 있는 상황의 대역. decide(대상)가 참이면 접근 거부를 낸다."""
    original = Path.replace

    def replace(self, target):
        if self.suffix == '.tmp' and decide(Path(target)):
            raise PermissionError(13, 'The process cannot access the file because it is being used by another process')
        return original(self, target)
    monkeypatch.setattr(Path, 'replace', replace)


def temporary_files(core):
    return list((core.database.parent / 'previews').glob('*.tmp'))


def preparing():
    """살아 있는 장면 준비 스레드. 마지막 저장까지 끝나야 사라진다."""
    import threading
    return {thread for thread in threading.enumerate() if thread.name == 'seek-preview'}


def save_failures(caplog):
    return [record.getMessage() for record in caplog.records if '저장분을 쓰지 못함' in record.getMessage()]


def test_briefly_locked_saved_file_still_keeps_every_frame(core, media, monkeypatch):
    """대상 파일이 저장할 때마다 처음 몇 번은 접근 거부를 내다가 풀려도, 마지막 저장까지 남아 다음 재생에 모두 쓴다."""
    attempts = []

    def locked_three_times(target):
        attempts.append(target)
        if len(attempts) % 4:
            return True
        return False
    lock_saved_file(monkeypatch, locked_three_times)
    video = ids(core)['a.mkv']
    prepared(core, video)
    assert not temporary_files(core)
    reopened = AppCore(media=media, clock=lambda: NOW, database=core.database)
    reopened.switch_to(video)
    wait_until(lambda: complete(reopened, video))
    assert media.calls == ['a.mkv']


def test_long_lock_gives_up_saving_but_preparation_and_playback_finish(core, media, monkeypatch, caplog):
    import logging
    import re
    from my_video_manager import seek_preview
    monkeypatch.setattr(seek_preview, 'PREVIEW_SAVE_RETRY_DELAY', 0.001)
    lock_saved_file(monkeypatch, lambda target: True)
    caplog.set_level(logging.INFO, logger='my_video_manager.seek_preview')
    video = ids(core)['a.mkv']
    running = preparing()
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    wait_until(lambda: not preparing() - running)
    assert image(core, video, 49.9) == 'a.mkv@49.5'
    # 장면이 늘어난 묶음(20·40·60·80장, 마지막 100장)마다 한 번씩 포기하고, 같은 묶음을 거듭 쓰지 않는다.
    failures = save_failures(caplog)
    assert len(failures) == 5 and all(re.search(r'\d+번 시도', message) for message in failures), failures
    assert not temporary_files(core)
    core.end_playback()
    assert not saved_path(core, video).exists()
    assert not temporary_files(core)


def test_other_save_errors_are_not_retried(core, media, monkeypatch, caplog):
    """디스크 부족 같은 오류는 기다리지 않고 바로 포기한다. 다시 시도하면 첫 저장에서 장면 준비가 한참 멈춘다."""
    import errno
    import logging
    from my_video_manager import seek_preview
    monkeypatch.setattr(seek_preview, 'PREVIEW_SAVE_RETRY_DELAY', 30)
    original = Path.replace

    def full_disk(self, target):
        if self.suffix == '.tmp':
            raise OSError(errno.ENOSPC, 'No space left on device')
        return original(self, target)
    monkeypatch.setattr(Path, 'replace', full_disk)
    caplog.set_level(logging.INFO, logger='my_video_manager.seek_preview')
    video = ids(core)['a.mkv']
    running = preparing()
    core.switch_to(video)
    wait_until(lambda: complete(core, video))
    wait_until(lambda: not preparing() - running)
    assert len(save_failures(caplog)) == 5
    assert not temporary_files(core)
    assert not saved_path(core, video).exists()
    core.end_playback()


def test_waiting_for_a_lock_on_stop_never_holds_up_playback(core, media, monkeypatch):
    """멈출 때의 마지막 저장이 잠긴 파일을 기다리는 동안에도 다른 영상의 재생과 장면 준비는 바로 진행되고,
    잠금이 풀리면 그때까지 만든 장면이 남는다."""
    a, b = ids(core)['a.mkv'], ids(core)['b.mkv']
    original = media.capture_frames

    def thirty_then_wait(path, times, *, size, cancellation):
        if path.name != 'a.mkv':
            yield from original(path, times, size=size, cancellation=cancellation)
            return
        yield from list(original(path, list(times)[:30], size=size, cancellation=cancellation))
        cancellation.wait()
    media.capture_frames = thirty_then_wait
    target = saved_path(core, a)
    entered, release = Event(), Event()
    calls = []

    def locked_on_final_save(path):
        if path != target:
            return False
        calls.append(path)
        if len(calls) == 2:  # 첫 저장(20장)은 그대로, 마지막 저장의 첫 시도는 잠금이 풀릴 때까지 붙잡는다.
            entered.set()
            release.wait(5)
            return True
        return False
    lock_saved_file(monkeypatch, locked_on_final_save)
    running = preparing()
    try:
        core.switch_to(a)
        wait_until(lambda: sum(image(core, a, t) == f'a.mkv@{t:g}' for t in preview_times(100)) == 30
                   and saved_ready(core, a) == 20)
        core.end_playback()
        assert entered.wait(5)
        started = time.monotonic()
        core.switch_to(b)
        wait_until(lambda: complete(core, b))
        assert image(core, b, 10.2) == 'b.mkv@10.5'
        assert time.monotonic() - started < 4
    finally:
        release.set()
    wait_until(lambda: not preparing() - running)
    assert saved_ready(core, a) == 30
    assert saved_ready(core, b) == 100
    core.end_playback()


def test_older_retry_never_overwrites_a_newer_save_of_the_same_video(core, media, monkeypatch):
    """20장 저장이 잠긴 파일을 다시 시도하는 동안 재생을 끝내고 같은 영상을 다시 열어 100장을 저장하면,
    이전 준비의 재시도는 잠금이 풀려도 최신 저장분을 20장으로 되돌리지 않는다."""
    import threading
    from my_video_manager import seek_preview
    monkeypatch.setattr(seek_preview, 'PREVIEW_SAVE_ATTEMPTS', 100_000)
    monkeypatch.setattr(seek_preview, 'PREVIEW_SAVE_RETRY_DELAY', 0.005)
    a = ids(core)['a.mkv']
    original = media.capture_frames
    first = []

    def twenty_then_wait_once(path, times, *, size, cancellation):
        if first:
            yield from original(path, times, size=size, cancellation=cancellation)
            return
        first.append(threading.current_thread())
        yield from list(original(path, list(times)[:20], size=size, cancellation=cancellation))
        cancellation.wait()
    media.capture_frames = twenty_then_wait_once
    target = saved_path(core, a)
    retrying, release = Event(), Event()

    def lock_older_save(path):
        if path != target or threading.current_thread() is not first[0] or release.is_set():
            return False
        retrying.set()
        return True
    lock_saved_file(monkeypatch, lock_older_save)

    def saved_while_older_retries():
        # 이전 준비의 임시 파일이 남아 있어 saved_ready는 읽지 않으므로 저장분을 직접 읽는다.
        import json
        import zipfile
        try:
            with saved_archive(target) as archive:
                return len(json.loads(archive.read('manifest.json'))['ready'])
        except (OSError, zipfile.BadZipFile, KeyError, ValueError):
            return 0
    running = preparing()
    try:
        core.switch_to(a)
        assert retrying.wait(5)
        core.end_playback()
        core.switch_to(a)
        wait_until(lambda: complete(core, a))
        wait_until(lambda: saved_while_older_retries() == 100)
    finally:
        release.set()
    core.end_playback()
    wait_until(lambda: not preparing() - running)
    assert saved_ready(core, a) == 100
    assert not temporary_files(core)


def test_cancelled_preparation_still_checking_its_file_never_takes_over_saving(core, media, monkeypatch):
    """이전 준비가 파일 지문을 확인하는 동안 재생을 끝내고 같은 영상을 다시 열면, 새 준비가 먼저 저장을 시작해도
    뒤늦게 확인을 마친 이전 준비가 새 준비의 저장을 막지 않아 100장이 모두 저장분에 남는다."""
    import threading
    from my_video_manager import seek_preview
    a = ids(core)['a.mkv']
    fingerprint = seek_preview._fingerprint
    checking, resume, older = Event(), Event(), []

    def slow_first_check(path):
        if not older:
            older.append(threading.current_thread())
            checking.set()
            resume.wait(5)
        return fingerprint(path)
    monkeypatch.setattr(seek_preview, '_fingerprint', slow_first_check)
    original = media.capture_frames
    continued = Event()

    def twenty_then_wait(path, times, *, size, cancellation):
        times = list(times)
        yield from original(path, times[:20], size=size, cancellation=cancellation)
        continued.wait(5)
        yield from original(path, times[20:], size=size, cancellation=cancellation)
    media.capture_frames = twenty_then_wait
    running = preparing()
    try:
        core.switch_to(a)
        assert checking.wait(5)
        core.end_playback()
        core.switch_to(a)
        wait_until(lambda: saved_ready(core, a) == 20)
        resume.set()
        older[0].join(5)
        assert not older[0].is_alive()
    finally:
        resume.set()
        continued.set()
    wait_until(lambda: complete(core, a))
    core.end_playback()
    wait_until(lambda: not preparing() - running)
    assert saved_ready(core, a) == 100
    assert not temporary_files(core)

import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from threading import Event

import numpy as np
import pytest

from my_video_manager import scene_index
from my_video_manager.runtime_assets import SCENE_MODEL_FILES, SCENE_MODEL_ID, DownloadAsset
from my_video_manager.scene_index import SceneIndex, SceneIndexStatus, SceneSource, SceneStore
from test_library import NOW, Media, video_file
from test_scene_index import FakeEncoder, FakeMedia, finished, make_index, wait_until

needs_ffmpeg = pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg 없음')


class SceneMedia(Media, FakeMedia):
    def __init__(self):
        Media.__init__(self)
        FakeMedia.__init__(self, {})
        self.duration = 60


def scene_core(tmp_path, media, encoder=None):
    from my_video_manager.core import AppCore
    return AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3',
                   scene_encoder=encoder or FakeEncoder())


def settled(core):
    return wait_until(lambda: not core.scene_index_status().running)


def failures(index):
    return [(failure.video_id, failure.title) for failure in index.status().failures]


class BrokenMedia(FakeMedia):
    broken = True

    def scene_frames(self, path, **kwargs):
        if self.broken and path.name == 'broken.mp4':
            raise RuntimeError('ffmpeg failed: moov atom not found')
        return super().scene_frames(path, **kwargs)


def test_failed_videos_are_reported_and_the_rest_of_the_queue_goes_on(tmp_path):
    media = BrokenMedia({'a.mp4': [1, 1], 'broken.mp4': [2, 2]})
    index = make_index(tmp_path, media, sources={1: ('broken.mp4', 4.0), 3: ('a.mp4', 4.0)})
    index.request([1, 2, 3])
    assert finished(index)
    status = index.status()
    assert status.phase == 'idle' and not status.running
    assert failures(index) == [(1, 'broken.mp4'), (2, '')]
    assert 'moov atom not found' in status.failures[0].message and status.failures[1].message
    assert index.store().progress('v1:3:a.mp4') == (4.0, True)
    index.shutdown()


def test_failed_video_is_tried_again_on_the_next_request(tmp_path):
    media = BrokenMedia({'broken.mp4': [2, 2]})
    index = make_index(tmp_path, media, sources={1: ('broken.mp4', 4.0)})
    index.request([1])
    assert finished(index) and failures(index) == [(1, 'broken.mp4')]
    assert index.store().progress('v1:1:broken.mp4') == (0.0, False)
    media.broken = False
    index.request([1])
    assert finished(index)
    assert failures(index) == [] and index.store().progress('v1:1:broken.mp4') == (4.0, True)
    index.shutdown()


def test_model_error_and_storage_error_are_reported_per_video(tmp_path):
    class BrokenEncoder(FakeEncoder):
        def encode_images(self, pixels):
            raise RuntimeError('onnxruntime: out of memory')

    media = FakeMedia({'a.mp4': [1, 1]})
    index = make_index(tmp_path / 'model', media, encoder=BrokenEncoder(), sources={1: ('a.mp4', 4.0)})
    index.request([1])
    assert finished(index)
    assert failures(index) == [(1, 'a.mp4')] and 'out of memory' in index.status().failures[0].message
    index.shutdown()

    (tmp_path / 'disk' / 'scene_index.sqlite').mkdir(parents=True)
    index = make_index(tmp_path / 'disk', media, sources={1: ('a.mp4', 4.0)})
    index.request([1])
    assert finished(index)
    assert failures(index) == [(1, 'a.mp4')] and index.status().phase == 'idle'
    index.shutdown()


def test_video_without_any_scene_fails_instead_of_being_marked_done(tmp_path):
    media = FakeMedia({'short.mp4': []})
    index = make_index(tmp_path, media, sources={1: ('short.mp4', 0.6)})
    index.request([1])
    assert finished(index)
    assert failures(index) == [(1, 'short.mp4')]
    assert index.store().progress('v1:1:short.mp4') == (0.0, False) and index.indexed() == set()
    media.kinds['short.mp4'] = [4]
    index.request([1])
    assert finished(index)
    assert failures(index) == [] and index.store().progress('v1:1:short.mp4')[1]
    assert index.store().vectors('v1:1:short.mp4')[0].tolist() == [0.0]
    index.shutdown()


def test_store_does_not_mark_a_video_without_scenes_as_done(tmp_path):
    store = SceneStore(tmp_path / 'scenes.sqlite')
    assert store.finish('v1:x', 0.0) is False
    assert store.progress('v1:x') == (0.0, False) and store.indexed() == set()
    store.append('v1:x', [0.0], np.eye(1, 4), sampled_until=2.0)
    assert store.finish('v1:x', 2.0) is True and store.progress('v1:x') == (2.0, True)
    store.close()


def test_video_left_done_without_scenes_by_an_earlier_build_is_indexed_again(tmp_path):
    media = FakeMedia({'short.mp4': [4]})
    index = make_index(tmp_path, media, sources={1: ('short.mp4', 0.6)})
    model = index.store().model
    assert index.store().progress('v1:1:short.mp4') == (0.0, False)
    index.shutdown()
    with sqlite3.connect(tmp_path / 'scene_index.sqlite') as db:
        db.execute('INSERT INTO scene_videos (fingerprint, model, sampled_until, done) VALUES (?, ?, 0.0, 1)',
                   ('v1:1:short.mp4', model))
    db.close()
    index = make_index(tmp_path, media, sources={1: ('short.mp4', 0.6)})
    assert index.store().progress('v1:1:short.mp4') == (0.0, False) and index.indexed() == set()
    index.request([1])
    assert finished(index)
    assert index.store().vectors('v1:1:short.mp4')[0].tolist() == [0.0] and index.store().progress('v1:1:short.mp4')[1]
    index.shutdown()


@needs_ffmpeg
def test_ffmpeg_gives_the_first_frame_of_a_video_shorter_than_the_interval(tmp_path):
    from my_video_manager.adapters import scene_frames

    video = tmp_path / 'short.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=0.6',
                    '-pix_fmt', 'yuv420p', str(video)], check=True)
    frames = list(scene_frames('ffmpeg', video, start=0, interval=2.0, size=32, cancellation=Event()))
    assert [seconds for seconds, _ in frames] == [0.0] and len(frames[0][1]) == 32 * 32 * 3
    assert len(set(frames[0][1])) > 1
    assert list(scene_frames('ffmpeg', video, start=2.0, interval=2.0, size=32, cancellation=Event())) == []


@needs_ffmpeg
def test_ffmpeg_reads_scenes_from_a_path_with_korean_and_special_characters(tmp_path):
    from my_video_manager.adapters import scene_frames

    video = tmp_path / "한글 폴더 #1 100% [특수] 'x' & (y)" / '영상 — 제목 %d %s.mp4'
    video.parent.mkdir()
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=5',
                    '-pix_fmt', 'yuv420p', '-f', 'mp4', str(video)], check=True)
    frames = list(scene_frames('ffmpeg', video, start=0, interval=2.0, size=32, cancellation=Event()))
    assert [seconds for seconds, _ in frames] == [0.0, 2.0, 4.0]


@needs_ffmpeg
def test_short_video_is_indexed_with_its_first_frame_by_real_ffmpeg(tmp_path):
    from my_video_manager.adapters import FFmpegMediaReader

    video = tmp_path / '짧은 영상.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=0.6',
                    '-pix_fmt', 'yuv420p', str(video)], check=True)
    index = SceneIndex(tmp_path / 'data', FFmpegMediaReader(),
                       lambda video_id: SceneSource(video, 'v1:short', 0.6, 's'), lambda: False,
                       encoder=FakeEncoder(), ready=lambda directory: True)
    index.request([1])
    assert finished(index)
    stored = index.store().vectors('v1:short')
    assert stored is not None and stored[0].tolist() == [0.0]
    assert index.store().progress('v1:short')[1] and failures(index) == []
    index.shutdown()


def test_scene_status_line_shows_failed_videos():
    from my_video_manager.search import SceneSearch
    from my_video_manager.web_search_data import scene_status_data

    status = SceneIndexStatus(failures=(scene_index.SceneFailure(1, '첫 영상', '파일을 읽을 수 없습니다.'),
                                        scene_index.SceneFailure(2, '둘째 영상', 'ffmpeg failed')))
    found = SceneSearch(indexed=3)
    data = scene_status_data(status, found, preparing=False, error='')
    assert data['line'] == '장면 색인한 영상 3개' and not data['running']
    assert '2개' in data['failure'] and "'둘째 영상'" in data['failure'] and 'ffmpeg failed' in data['failure']
    assert scene_status_data(SceneIndexStatus(), found, preparing=False, error='')['failure'] == ''
    running = scene_status_data(SceneIndexStatus('indexing', 'x', 0.5, failures=status.failures[:1]), SceneSearch(),
                                preparing=False, error='')
    assert running['running'] and '50%' in running['line'] and "'첫 영상'" in running['failure']


def registered(tmp_path, core, media, kinds, name='a.mkv'):
    path = video_file(tmp_path / 'videos', name, name.encode())
    core.add_file(path)
    media.kinds[name] = kinds
    return path, next(video for video in core.videos() if video.title == Path(name).stem)


def test_file_replaced_at_the_same_path_before_a_rescan_is_not_indexed_as_the_old_video(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [1, 1, 5, 1])
        path.write_bytes(b'another video with the same name')
        core.request_scene_index([video.id])
        assert settled(core)
        assert core.scene_indexed_video_count() == 0 and media.seen == []
        failure, = core.scene_index_status().failures
        assert (failure.video_id, failure.title) == (video.id, video.title) and '바뀌' in failure.message
        path.write_bytes(b'a.mkv')
        core.request_scene_index([video.id])
        assert settled(core)
        assert core.scene_indexed_video_count() == 1 and core.scene_index_status().failures == ()
    finally:
        core.close()


def test_file_replaced_while_waiting_for_playback_to_end_is_not_indexed(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [1, 1, 5, 1])
        core.switch_to(video.id)
        core.request_scene_index([video.id])
        assert wait_until(lambda: core.scene_index_status().phase == 'waiting')
        path.write_bytes(b'another video with the same name')
        core.end_playback()
        assert settled(core)
        assert core.scene_indexed_video_count() == 0 and media.seen == []
        assert '바뀌' in core.scene_index_status().failures[0].message
    finally:
        core.close()


def test_scenes_read_while_the_file_was_being_replaced_are_dropped(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [1] * 16 + [5] * 4)
        media.on_frame = lambda name, seconds: path.write_bytes(b'replaced while reading') if seconds == 34.0 else None
        core.request_scene_index([video.id])
        assert settled(core)
        core.prepare_scene_search()
        assert core.scene_search('5') == () and [r.start for r in core.scene_search('1')] == [0.0, 20.0]
        assert len(media.seen) == 20 and '바뀌' in core.scene_index_status().failures[0].message
        media.seen.clear()
        media.on_frame = None
        path.write_bytes(b'a.mkv')
        core.request_scene_index([video.id])
        assert settled(core)
        assert media.seen[0] == ('a.mkv', 32.0) and [r.start for r in core.scene_search('5')] == [32.0]
    finally:
        core.close()


def keeping_size_and_time(path, change):
    before = path.stat()
    change()
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def overwrite_in_place(path, content):
    with open(path, 'r+b') as file:
        file.write(content)


def test_file_replaced_by_another_of_the_same_size_and_time_while_being_read_leaves_no_scenes(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [1, 1, 5, 1])
        other = video_file(tmp_path / 'videos', 'other.tmp', b'b.mkv')
        media.on_frame = lambda name, seconds: (
            keeping_size_and_time(path, lambda: os.replace(other, path)) if seconds == 0.0 else None)
        core.request_scene_index([video.id])
        assert settled(core)
        failure, = core.scene_index_status().failures
        assert '바뀌' in failure.message and len(media.seen) == 4
        assert core.scene_indexed_video_count() == 0
    finally:
        core.close()


def test_content_replaced_in_place_with_the_same_size_and_time_keeps_only_the_scenes_saved_before_it(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [1] * 16 + [5] * 4)
        media.on_frame = lambda name, seconds: (
            keeping_size_and_time(path, lambda: overwrite_in_place(path, b'b.mkv')) if seconds == 34.0 else None)
        core.request_scene_index([video.id])
        assert settled(core)
        failure, = core.scene_index_status().failures
        assert '바뀌' in failure.message and len(media.seen) == 20
        core.prepare_scene_search()
        assert core.scene_search('5') == () and [r.start for r in core.scene_search('1')] == [0.0, 20.0]
        media.seen.clear()
        media.on_frame = None
        path.write_bytes(b'a.mkv')
        core.request_scene_index([video.id])
        assert settled(core)
        assert media.seen[0] == ('a.mkv', 32.0) and core.scene_index_status().failures == ()
        assert [r.start for r in core.scene_search('5')] == [32.0]
    finally:
        core.close()


def test_content_replaced_in_place_after_a_resume_keeps_the_scenes_saved_before_the_resume(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [1] * 16 + [5] * 4)
        media.on_frame = lambda name, seconds: core.stop_scene_index() if seconds == 34.0 else None
        core.request_scene_index([video.id])
        assert settled(core) and core.scene_index_status().failures == ()
        media.seen.clear()
        media.on_frame = lambda name, seconds: (
            keeping_size_and_time(path, lambda: overwrite_in_place(path, b'b.mkv')) if seconds == 36.0 else None)
        core.request_scene_index([video.id])
        assert settled(core)
        assert media.seen[0] == ('a.mkv', 32.0) and '바뀌' in core.scene_index_status().failures[0].message
        core.prepare_scene_search()
        assert core.scene_search('5') == () and [r.start for r in core.scene_search('1')] == [0.0, 20.0]
        media.seen.clear()
        media.on_frame = None
        path.write_bytes(b'a.mkv')
        core.request_scene_index([video.id])
        assert settled(core)
        assert media.seen[0] == ('a.mkv', 32.0) and [r.start for r in core.scene_search('5')] == [32.0]
    finally:
        core.close()


@pytest.mark.parametrize('interruption', ['stop', 'playback', 'decoder error', 'close'])
def test_scenes_of_content_replaced_in_place_are_not_kept_when_the_run_is_interrupted_before_the_first_save(
        tmp_path, interruption):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    reached, resume = Event(), Event()
    try:
        path, video = registered(tmp_path, core, media, [5] * 30)

        def replaced_at_the_first_scene_and_held_later(name, seconds):
            if seconds == 0.0:
                keeping_size_and_time(path, lambda: overwrite_in_place(path, b'b.mkv'))
            if seconds == 10.0:
                reached.set()
                assert resume.wait(10)
                if interruption == 'decoder error':
                    raise RuntimeError('decoder failed')

        media.on_frame = replaced_at_the_first_scene_and_held_later
        core.request_scene_index([video.id])
        assert wait_until(reached.is_set)
        if interruption == 'stop':
            core.stop_scene_index()
        if interruption == 'playback':
            core.switch_to(video.id)
        resume.set()
        if interruption == 'playback':
            assert wait_until(lambda: core.scene_index_status().phase in ('waiting', 'idle'))
            core.end_playback()
        if interruption == 'close':
            core.close()
            core = scene_core(tmp_path, media)
        assert settled(core)
        assert core.scene_indexed_video_count() == 0

        media.kinds['a.mkv'], media.on_frame = [1] * 30, None
        media.seen.clear()
        path.write_bytes(b'a.mkv')
        core.request_scene_index([video.id])
        assert settled(core)
        assert media.seen[0] == ('a.mkv', 0.0) and core.scene_index_status().failures == ()
        core.prepare_scene_search()
        assert core.scene_search('5') == () and core.scene_indexed_video_count() == 1
    finally:
        resume.set()
        core.close()


def test_content_replaced_in_place_at_the_first_scene_is_refused_at_the_first_save_and_is_not_read_further(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [5] * 30)
        media.on_frame = lambda name, seconds: (
            keeping_size_and_time(path, lambda: overwrite_in_place(path, b'b.mkv')) if seconds == 0.0 else None)
        core.request_scene_index([video.id])
        assert settled(core)
        failure, = core.scene_index_status().failures
        assert '바뀌' in failure.message and core.scene_indexed_video_count() == 0
        assert ('a.mkv', 30.0) in media.seen and ('a.mkv', 32.0) not in media.seen
    finally:
        core.close()


def test_video_excluded_while_it_is_being_read_gets_no_scenes(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [1, 1, 5, 1])
        media.on_frame = lambda name, seconds: core.exclude_video(video.id) if seconds == 2.0 else None
        core.request_scene_index([video.id])
        assert settled(core)
        core.restore_video(video.id)
        assert core.scene_indexed_video_count() == 0
        assert '제외' in core.scene_index_status().failures[0].message
    finally:
        core.close()


def test_file_replaced_right_before_the_end_is_not_marked_done(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        path, video = registered(tmp_path, core, media, [1] * 16)
        frames = media.scene_frames

        def replaced_at_the_end(path_, **kwargs):
            yield from frames(path_, **kwargs)
            path.write_bytes(b'replaced after the last scene')

        media.scene_frames = replaced_at_the_end
        core.request_scene_index([video.id])
        assert settled(core)
        assert '바뀌' in core.scene_index_status().failures[0].message and len(media.seen) == 16
        media.scene_frames = frames
        media.seen.clear()
        path.write_bytes(b'a.mkv')
        core.request_scene_index([video.id])
        assert settled(core)
        assert core.scene_index_status().failures == () and media.seen == []
        assert core.scene_indexed_video_count() == 1
    finally:
        core.close()


def test_scenes_of_another_model_revision_or_preprocessing_are_dropped(tmp_path):
    changed = (DownloadAsset(SCENE_MODEL_FILES[0].name, SCENE_MODEL_FILES[0].url, '0' * 64, SCENE_MODEL_FILES[0].size),
               *SCENE_MODEL_FILES[1:])
    key = scene_index.scene_model_key()
    assert key.startswith(SCENE_MODEL_ID) and key == scene_index.scene_model_key(SCENE_MODEL_FILES)
    assert scene_index.scene_model_key(changed) != key
    assert scene_index.scene_model_key(preprocess=scene_index.SCENE_PREPROCESS_VERSION + 1) != key

    for other in (scene_index.scene_model_key(changed),
                  scene_index.scene_model_key(preprocess=scene_index.SCENE_PREPROCESS_VERSION + 1), SCENE_MODEL_ID):
        path = tmp_path / other.replace(':', '_') / 'scenes.sqlite'
        store = SceneStore(path, model=other)
        store.append('v1:x', [0.0], np.eye(1, 4), sampled_until=2.0)
        store.finish('v1:x', 2.0)
        store.close()
        store = SceneStore(path)
        assert store.model == key and store.indexed() == set() and store.vectors('v1:x') is None
        assert store.progress('v1:x') == (0.0, False)
        store.close()


def test_store_forgets_fingerprints_that_are_not_in_the_library(tmp_path):
    store = SceneStore(tmp_path / 'scenes.sqlite')
    for fingerprint in ('v1:kept', 'v1:missing-file', 'v1:gone'):
        store.append(fingerprint, [0.0], np.eye(1, 4), sampled_until=2.0)
        store.finish(fingerprint, 2.0)
    assert store.vectors('v1:gone') is not None
    assert store.prune(['v1:kept', 'v1:missing-file', 'v1:never-indexed']) == 1
    assert store.indexed() == {'v1:kept', 'v1:missing-file'} and store.vectors('v1:gone') is None
    assert store.progress('v1:gone') == (0.0, False) and store.prune(['v1:kept', 'v1:missing-file']) == 0
    store.close()


def test_core_prunes_scenes_of_videos_no_longer_in_the_library_but_keeps_missing_and_excluded(tmp_path):
    media = SceneMedia()
    core = scene_core(tmp_path, media)
    try:
        kept_path, kept = registered(tmp_path, core, media, [1, 1], 'kept.mkv')
        missing_path, missing = registered(tmp_path, core, media, [2, 2], 'missing.mkv')
        excluded_path, excluded = registered(tmp_path, core, media, [3, 3], 'excluded.mkv')
        core.request_scene_index([kept.id, missing.id, excluded.id])
        assert settled(core) and core.scene_indexed_video_count() == 3
        core.add_watched_folder(missing_path.parent)
        missing_path.unlink()
        core.scan()
        core.exclude_video(excluded.id)
        assert core.video(missing.id).missing and not core.video(kept.id).missing
        assert [video.id for video in core.excluded_videos()] == [excluded.id]
    finally:
        core.close()
    store = SceneStore(tmp_path / 'data' / 'scene_index.sqlite')
    store.append('v1:gone', [0.0], np.eye(1, 8), sampled_until=2.0)
    store.close()

    core = scene_core(tmp_path, media)
    try:
        assert core.prune_scene_index() == 1
    finally:
        core.close()
    store = SceneStore(tmp_path / 'data' / 'scene_index.sqlite')
    assert store.indexed() == {kept.fingerprint, missing.fingerprint, excluded.fingerprint}
    store.close()


def test_scenes_of_a_video_restored_from_excluded_while_pruning_are_kept(tmp_path):
    media, encoder = SceneMedia(), FakeEncoder()
    core = scene_core(tmp_path, media, encoder)
    try:
        path, video = registered(tmp_path, core, media, [1, 1])
        core.request_scene_index([video.id])
        assert wait_until(lambda: encoder.released == 1) and core.scene_indexed_video_count() == 1
        core.exclude_video(video.id)
        excluded_videos = core.excluded_videos

        def restored_between_the_two_reads():
            core.restore_video(video.id)
            return excluded_videos()

        core.excluded_videos = restored_between_the_two_reads
        pruned = core.prune_scene_index()
        core.excluded_videos = excluded_videos
        if core.excluded_videos():
            core.restore_video(video.id)
        assert pruned == 0 and core.scene_indexed_video_count() == 1
    finally:
        core.close()


def test_scenes_saved_while_the_library_is_being_read_for_pruning_are_kept(tmp_path):
    media, encoder = FakeMedia({'a.mp4': [1, 1]}), FakeEncoder()

    def known():
        index.store().append('v1:registered-meanwhile', [0.0], np.eye(1, 8), sampled_until=2.0)
        return ['v1:1:a.mp4']

    index = make_index(tmp_path, media, encoder=encoder, sources={1: ('a.mp4', 4.0)}, known=known)
    index.store().append('v1:gone', [0.0], np.eye(1, 8), sampled_until=2.0)
    index.request([1])
    # 정리는 인코더를 놓은 뒤에 이어지므로 놓은 것만 보고 읽으면 정리 전 상태를 볼 수 있다.
    assert wait_until(lambda: index.indexed() == {'v1:1:a.mp4', 'v1:registered-meanwhile'})
    index.shutdown()


def test_failure_of_a_stopped_run_does_not_come_back_after_the_video_is_requested_again(tmp_path):
    reading, fail = Event(), Event()

    class OldDecoderFails(FakeMedia):
        runs = 0

        def scene_frames(self, path, **kwargs):
            self.runs += 1
            if self.runs == 1:
                reading.set()
                assert fail.wait(5)
                raise RuntimeError('old decoder')
            yield from super().scene_frames(path, **kwargs)

    media = OldDecoderFails({'a.mp4': [1, 1]})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 4.0)})
    index.request([1])
    assert reading.wait(5)
    index.stop()
    index.request([1])
    fail.set()
    assert finished(index) and media.runs == 2
    assert index.store().progress('v1:1:a.mp4') == (4.0, True) and index.status().failures == ()
    index.shutdown()


def test_scenes_of_videos_unknown_to_the_library_are_forgotten_after_an_index_session(tmp_path):
    media = FakeMedia({'a.mp4': [1, 1]})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 4.0)},
                       known=lambda: ['v1:1:a.mp4', 'v1:missing-file'])
    for fingerprint in ('v1:gone', 'v1:missing-file'):
        index.store().append(fingerprint, [0.0], np.eye(1, 8), sampled_until=2.0)
    index.request([1])
    assert wait_until(lambda: index.indexed() == {'v1:1:a.mp4', 'v1:missing-file'})
    assert index.store().progress('v1:1:a.mp4') == (4.0, True)
    index.shutdown()

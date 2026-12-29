"""장면 검색 색인: 가짜 장면·가짜 인코더로 색인·이어 하기·재생 중 쉬기·멈춤·모델 준비·찾기를 확인한다."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from threading import Event
import time

import numpy as np
import pytest

from my_video_manager.cuda_runtime import PreparationError
from my_video_manager.runtime_assets import DownloadAsset
from my_video_manager.scene_index import (
    SCENE_FRAME_SIZE, SCENE_MIN_SCORE, SCENE_SAMPLE_SECONDS, SceneIndex, SceneSource, SceneStore, best_scenes,
    canonical_query, model_ready, prepare_model,
)

FRAME = SCENE_FRAME_SIZE * SCENE_FRAME_SIZE * 3
DIMENSION = 8


def frame(kind: int) -> bytes:
    return bytes([kind]) * FRAME


class FakeEncoder:
    """장면 화소 값(0~7)을 그 축의 단위 벡터로, 검색어 'k'를 같은 축으로 바꾼다."""

    def __init__(self):
        self.batches = []
        self.released = 0
        self.accelerations = []

    def prepare_images(self, acceleration):
        self.accelerations.append(acceleration)
        return 'gpu' if acceleration == 'auto' else 'cpu'

    def encode_images(self, pixels):
        self.batches.append(len(pixels))
        vectors = np.zeros((len(pixels), DIMENSION), dtype=np.float32)
        vectors[np.arange(len(pixels)), pixels[:, 0, 0, 0] % DIMENSION] = 1
        return vectors

    def encode_text(self, text):
        vector = np.zeros(DIMENSION, dtype=np.float32)
        vector[int(text or 0) % DIMENSION] = 1
        return vector

    def release_images(self):
        self.released += 1


class FakeMedia:
    """영상마다 정해 둔 장면 종류를 start부터 간격마다 내보낸다. 읽은 시각을 모두 적는다."""

    def __init__(self, kinds):
        self.kinds = kinds  # 경로 이름 → 장면 종류 목록(2초마다 하나)
        self.seen = []
        self.reads = []  # 읽기를 시작할 때마다 (경로 이름, GPU 디코딩을 먼저 하라고 했는지)
        self.gate = None
        self.on_frame = None

    def scene_frames(self, path, *, start, interval, size, cancellation, hardware=False):
        assert (interval, size) == (SCENE_SAMPLE_SECONDS, SCENE_FRAME_SIZE)
        self.reads.append((path.name, hardware))
        kinds = self.kinds[path.name]
        index = round(start / interval)
        while index < len(kinds):
            if cancellation.is_set():
                return
            while self.gate is not None and not self.gate.wait(0.01):
                if cancellation.is_set():
                    return
            seconds = index * interval
            self.seen.append((path.name, seconds))
            if self.on_frame:
                self.on_frame(path.name, seconds)
            yield seconds, frame(kinds[index])
            index += 1


def ready_model(directory):
    directory.mkdir(parents=True, exist_ok=True)
    return True


def make_index(tmp_path, media, *, playing=lambda: False, encoder=None, sources=None, **kwargs):
    sources = sources or {}

    def source(video_id):
        if video_id not in sources:
            raise FileNotFoundError(video_id)
        name, duration = sources[video_id]
        return SceneSource(Path(name), f'v1:{video_id}:{name}', duration, name)

    kwargs.setdefault('ready', lambda directory: True)
    return SceneIndex(tmp_path, media, source, playing, encoder=encoder or FakeEncoder(), **kwargs)


def wait_until(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def finished(index):
    return wait_until(lambda: not index.status().running)


def test_canonical_query_matches_openclip_canonicalize():
    assert canonical_query('  A_Red  Car, on the ROAD!! ') == 'a red car on the road'
    assert canonical_query('빨간 자동차?') == '빨간 자동차'


def test_best_scenes_spaces_picks_and_drops_low_scores():
    times = np.array([0, 2, 4, 30, 60, 62, 90], dtype=float)
    scores = np.array([0.30, 0.29, 0.28, 0.20, 0.25, 0.24, SCENE_MIN_SCORE - 0.01], dtype=np.float32)
    assert best_scenes(times, scores) == [(0.0, pytest.approx(0.30)), (60.0, pytest.approx(0.25)),
                                          (30.0, pytest.approx(0.20))]
    assert best_scenes(times, scores, count=1) == [(0.0, pytest.approx(0.30))]
    assert best_scenes(times[-1:], scores[-1:]) == []


def test_store_keeps_progress_and_drops_vectors_of_another_model(tmp_path):
    store = SceneStore(tmp_path / 'scenes.sqlite', model='a')
    store.append('v1:x', [0.0, 2.0], np.eye(2, 4), sampled_until=4.0)
    assert store.progress('v1:x') == (4.0, False)
    times, matrix = store.vectors('v1:x')
    assert times.tolist() == [0.0, 2.0] and matrix.dtype == np.float16 and matrix.shape == (2, 4)
    store.append('v1:x', [4.0], np.eye(1, 4), sampled_until=6.0)
    assert store.vectors('v1:x')[0].tolist() == [0.0, 2.0, 4.0]  # 새로 저장하면 메모리의 행렬도 바뀐다.
    store.finish('v1:x', 6.0)
    assert store.progress('v1:x') == (6.0, True) and store.indexed() == {'v1:x'}
    store.close()

    other = SceneStore(tmp_path / 'scenes.sqlite', model='b')
    assert other.progress('v1:x') == (0.0, False) and other.indexed() == set() and other.vectors('v1:x') is None
    other.close()


def test_vectors_read_while_a_save_lands_does_not_cache_the_older_scenes(tmp_path):
    # 검색이 장면을 읽는 사이 작업자가 새 장면을 저장하면, 읽은 옛 행렬을 캐시에 넣지 않는다.
    from threading import Thread

    store = SceneStore(tmp_path / 'scenes.sqlite')
    store.append('v1:x', [0.0], np.eye(1, 4), sampled_until=2.0)
    inner = store._connections

    class SaveDuringRead:
        armed = True

        def __call__(self):
            scope, racing = inner(), self

            class Scope:
                def __enter__(self):
                    return scope.__enter__()

                def __exit__(self, *error):
                    result = scope.__exit__(*error)
                    if racing.armed:
                        racing.armed = False
                        saver = Thread(target=lambda: (store.append('v1:x', [2.0], np.eye(1, 4), 4.0),
                                                       store.finish('v1:x', 4.0)))
                        saver.start()
                        saver.join()
                    return result
            return Scope()

    store._connections = SaveDuringRead()
    assert store.vectors('v1:x')[0].tolist() == [0.0]  # 이 읽기는 저장 전 모습이다.
    assert store.vectors('v1:x')[0].tolist() == [0.0, 2.0]
    store._connections = inner
    store.close()


def test_indexes_picked_videos_in_batches_and_finds_best_scenes(tmp_path):
    kinds = [1] * 20 + [3] + [1] * 20  # 40초 뒤에 종류 3 장면 하나
    media = FakeMedia({'a.mp4': kinds, 'b.mp4': [2, 2, 3]})
    encoder = FakeEncoder()
    index = make_index(tmp_path, media, encoder=encoder, sources={1: ('a.mp4', 82.0), 2: ('b.mp4', 6.0)})
    index.request([1, 2, 1])
    assert finished(index)
    assert index.status().phase == 'idle'
    assert len(media.seen) == 44 and encoder.batches == [1] * 44 and index.version == 6 and index.finished_count == 2
    assert wait_until(lambda: encoder.released == 1)
    store = index.store()
    assert store.progress('v1:1:a.mp4') == (82.0, True) and store.progress('v1:2:b.mp4') == (6.0, True)

    matches = index.find('3', [(1, 'v1:1:a.mp4'), (2, 'v1:2:b.mp4'), (9, 'v1:9:none')])
    assert [(m.video_id, m.seconds) for m in matches] == [(1, 40.0), (2, 4.0)]
    assert index.find('3', [(2, 'v1:2:b.mp4')])[0].video_id == 2  # 고른 영상만 찾는다.
    assert index.find('   ', [(1, 'v1:1:a.mp4')]) == ()

    media.seen.clear()
    index.request([1])  # 끝난 영상은 다시 읽지 않는다.
    assert finished(index) and media.seen == [] and index.finished_count == 2
    index.shutdown()


def test_pauses_while_playing_and_resumes_where_it_stopped(tmp_path):
    media = FakeMedia({'a.mp4': list(range(8)) * 5})  # 40장
    playing = Event()
    media.on_frame = lambda name, seconds: playing.set() if seconds == 40.0 and len(media.seen) == 21 else None
    index = make_index(tmp_path, media, playing=playing.is_set, sources={1: ('a.mp4', 80.0)})
    index.request([1])
    assert wait_until(lambda: index.status().phase == 'waiting')
    saved, done = index.store().progress('v1:1:a.mp4')
    assert not done and saved == 40.0  # 재생이 시작되기 전까지 읽은 장면은 저장한다.
    playing.clear()
    assert finished(index)
    times = [seconds for _, seconds in media.seen]
    assert times[21:] == [2.0 * i for i in range(20, 40)]  # 끊긴 곳부터 이어 읽는다.
    assert index.store().vectors('v1:1:a.mp4')[0].tolist() == [2.0 * i for i in range(40)]
    assert index.store().progress('v1:1:a.mp4') == (80.0, True)
    index.shutdown()


def test_stop_keeps_saved_scenes_and_next_request_continues(tmp_path):
    media = FakeMedia({'a.mp4': [1] * 40, 'b.mp4': [2] * 4})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 80.0), 2: ('b.mp4', 8.0)})
    media.on_frame = lambda name, seconds: index.stop() if seconds == 32.0 else None
    index.request([1, 2])
    assert finished(index)
    assert ('b.mp4', 0.0) not in media.seen  # 멈추면 줄에 남은 영상도 색인하지 않는다.
    saved, done = index.store().progress('v1:1:a.mp4')
    assert not done and saved == 32.0 and index.version > 0 and index.finished_count == 0
    media.seen.clear()
    media.on_frame = None
    index.request([1])
    assert finished(index)
    assert media.seen[0] == ('a.mp4', 32.0) and index.store().progress('v1:1:a.mp4') == (80.0, True)
    index.shutdown()


def test_picking_a_video_again_while_its_stop_is_finishing_keeps_the_request(tmp_path):
    media = FakeMedia({'a.mp4': [1] * 40})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 80.0)})

    def stop_then_pick_again(name, seconds):
        if seconds == 32.0:
            media.on_frame = None
            index.stop()
            index.request([1])  # 작업자가 아직 멈춘 실행을 정리하는 중이다.

    media.on_frame = stop_then_pick_again
    index.request([1])
    assert wait_until(lambda: index.store().progress('v1:1:a.mp4') == (80.0, True))
    index.shutdown()


def test_stop_and_playback_reach_a_read_that_is_stuck_waiting_for_the_next_scene(tmp_path):
    # 느린 네트워크 파일처럼 다음 장면이 오지 않아도 멈춤과 재생 시작이 읽기를 끊는다.
    media = FakeMedia({'a.mp4': [1] * 4})
    media.gate = Event()
    playing = Event()
    index = make_index(tmp_path, media, playing=playing.is_set, sources={1: ('a.mp4', 8.0)})
    index.request([1])
    assert wait_until(lambda: index.status().phase == 'indexing')
    playing.set()
    assert wait_until(lambda: index.status().phase == 'waiting')
    index.stop()
    assert finished(index) and media.seen == []
    index.shutdown()


def test_request_while_the_worker_is_finishing_is_not_lost(tmp_path):
    # 줄이 빈 것을 본 작업자가 이미지 모델을 내리는 사이에 들어온 요청도 색인한다.
    class SlowRelease(FakeEncoder):
        def __init__(self):
            super().__init__()
            self.releasing, self.go = Event(), Event()

        def release_images(self):
            super().release_images()
            if self.released == 1:
                self.releasing.set()
                self.go.wait(5)

    encoder = SlowRelease()
    media = FakeMedia({'a.mp4': [1] * 2, 'b.mp4': [2] * 2})
    index = make_index(tmp_path, media, encoder=encoder, sources={1: ('a.mp4', 4.0), 2: ('b.mp4', 4.0)})
    index.request([1])
    assert encoder.releasing.wait(5)
    index.request([2])
    encoder.go.set()
    assert wait_until(lambda: index.store().progress('v1:2:b.mp4') == (4.0, True))
    index.shutdown()


def test_skips_a_missing_video_and_a_failing_read_then_goes_on(tmp_path):
    class BrokenMedia(FakeMedia):
        def scene_frames(self, path, **kwargs):
            if path.name == 'broken.mp4':
                raise RuntimeError('ffmpeg failed')
            return super().scene_frames(path, **kwargs)

    media = BrokenMedia({'a.mp4': [1, 1]})
    index = make_index(tmp_path, media, sources={1: ('broken.mp4', 10.0), 3: ('a.mp4', 4.0)})
    index.request([1, 2, 3])
    assert finished(index)
    assert index.store().progress('v1:3:a.mp4') == (4.0, True) and index.status().phase == 'idle'
    index.shutdown()


def test_downloads_the_model_first_and_reports_progress(tmp_path):
    media = FakeMedia({'a.mp4': [1, 1]})
    ready = {'value': False}
    seen = []

    def prepare(directory, cancellation, progress):
        for fraction in (0.25, 0.5):
            progress(fraction)
            seen.append(index.status())
        ready['value'] = True

    index = make_index(tmp_path, media, sources={1: ('a.mp4', 4.0)}, prepare=prepare,
                       ready=lambda directory: ready['value'])
    assert not index.model_ready and index.find('1', [(1, 'v1:1:a.mp4')]) == ()
    index.request([1])
    assert finished(index)
    assert [(s.phase, s.fraction) for s in seen] == [('download', 0.25), ('download', 0.5)]
    assert index.store().progress('v1:1:a.mp4') == (4.0, True)
    index.shutdown()


def test_failed_download_shows_a_message_and_clears_the_queue(tmp_path):
    media = FakeMedia({'a.mp4': [1]})

    def prepare(directory, cancellation, progress):
        raise PreparationError('network', 'boom')

    index = make_index(tmp_path, media, sources={1: ('a.mp4', 2.0)}, prepare=prepare, ready=lambda directory: False)
    index.request([1])
    assert wait_until(lambda: index.status().phase == 'error')
    status = index.status()
    assert '인터넷 연결' in status.message and status.queued == 0 and not status.running and media.seen == []
    index.shutdown()


class FakeAdapter:
    def __init__(self, payloads, *, corrupt=None):
        self.payloads, self.corrupt = payloads, corrupt

    def require_space(self, target, size):
        pass

    def download(self, asset, target, cancellation, progress):
        data = self.payloads[asset.name]
        target.write_bytes(b'x' * len(data) if asset.name == self.corrupt else data)
        progress(type('P', (), dict(phase='download', completed=len(data), total=len(data)))())

    def verify(self, asset, target, cancellation, progress):
        if hashlib.sha256(target.read_bytes()).hexdigest() != asset.sha256:
            raise PreparationError('hash_mismatch', asset.name)


def assets_for(payloads):
    return tuple(DownloadAsset(name, f'https://example.invalid/{name}', hashlib.sha256(data).hexdigest(), len(data))
                 for name, data in payloads.items())


def test_prepare_model_moves_verified_files_in_place_at_once(tmp_path):
    payloads = {'visual.onnx': b'v' * 30, 'textual.onnx': b't' * 10}
    assets = assets_for(payloads)
    target = tmp_path / 'scene-model'
    fractions = []
    prepare_model(target, Event(), fractions.append, assets=assets, adapter=FakeAdapter(payloads))
    assert model_ready(target, assets) and fractions == [0.75, 1.0]
    assert (target / 'visual.onnx').read_bytes() == payloads['visual.onnx']
    assert json.loads((target / 'ready.json').read_text())['assets'][0]['name'] == 'visual.onnx'

    changed = assets_for({'visual.onnx': b'w' * 30, 'textual.onnx': b't' * 10})
    assert not model_ready(target, changed)  # 고정값이 바뀌면 다시 받는다.


def test_prepare_model_keeps_nothing_when_a_file_does_not_match(tmp_path):
    payloads = {'visual.onnx': b'v' * 30, 'textual.onnx': b't' * 10}
    target = tmp_path / 'scene-model'
    with pytest.raises(PreparationError) as raised:
        prepare_model(target, Event(), lambda fraction: None, assets=assets_for(payloads),
                      adapter=FakeAdapter(payloads, corrupt='textual.onnx'))
    assert raised.value.kind == 'hash_mismatch' and not target.exists()


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg 없음')
def test_ffmpeg_reads_square_rgb_scenes_every_interval_from_start(tmp_path):
    from my_video_manager.adapters import scene_frames

    video = tmp_path / 'wide.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=7',
                    '-pix_fmt', 'yuv420p', str(video)], check=True)
    frames = list(scene_frames('ffmpeg', video, start=0, interval=2.0, size=32, cancellation=Event()))
    assert [seconds for seconds, _ in frames] == [0.0, 2.0, 4.0, 6.0]
    assert all(len(pixels) == 32 * 32 * 3 for _, pixels in frames) and frames[0][1] != frames[1][1]
    later = list(scene_frames('ffmpeg', video, start=3.0, interval=2.0, size=32, cancellation=Event()))
    assert [seconds for seconds, _ in later] == [3.0, 5.0]
    assert later[0][1] != frames[1][1]

    cancellation = Event()
    reader = scene_frames('ffmpeg', video, start=0, interval=2.0, size=32, cancellation=cancellation)
    next(reader)
    cancellation.set()
    assert list(reader) == []  # 취소하면 남은 장면 없이 끝나고 실패로 보지 않는다.

    with pytest.raises(RuntimeError):
        list(scene_frames('ffmpeg', tmp_path / 'none.mp4', start=0, interval=2.0, size=32, cancellation=Event()))


def test_core_indexes_picked_video_pauses_for_playback_and_returns_scene_results(tmp_path):
    from my_video_manager.core import AppCore
    from test_library import NOW, Media, video_file

    class SceneMedia(Media, FakeMedia):
        def __init__(self):
            Media.__init__(self)
            FakeMedia.__init__(self, {})
            self.duration = 60

    media = SceneMedia()
    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3',
                   scene_encoder=FakeEncoder())
    try:
        for name in ('a.mkv', 'b.mkv'):
            core.add_file(video_file(tmp_path / 'videos', name, name.encode()))
            media.kinds[name] = [1, 1, 5, 1]
        a, b = sorted(core.videos(), key=lambda video: video.title)
        assert core.scene_model_ready and core.scene_indexed_video_count() == 0

        core.switch_to(a.id)  # 재생하는 동안에는 색인을 쉰다.
        core.request_scene_index([a.id])
        assert wait_until(lambda: core.scene_index_status().phase == 'waiting')
        assert media.seen == [] and core.scene_index_status().title == a.title
        core.end_playback()
        assert wait_until(lambda: core.scene_index_status().phase == 'idle' and core.scene_indexed_video_count() == 1)

        assert core.scene_search('5') == ()  # 검색어 모델을 열기 전에는 화면을 막지 않고 빈 결과다.
        core.prepare_scene_search()
        result, = core.scene_search('5')  # 고르지 않은 영상(b)은 찾지 않는다.
        assert (result.video_id, result.title, result.source, result.start) == (a.id, a.title, 'scene', 4.0)
        assert result.score == pytest.approx(1.0)
    finally:
        core.close()

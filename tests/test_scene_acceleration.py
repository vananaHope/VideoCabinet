"""장면 색인 가속: 설정 저장, 장치 고르기, 설정을 바꿨을 때의 적용 시점, 저장한 장면 유지, 두 장치의 벡터 일치."""
import logging
from pathlib import Path
from threading import Event

import numpy as np
import pytest

from my_video_manager.core import AppCore
from my_video_manager.scene_index import (
    SCENE_ACCELERATION_KEY, SCENE_GPU_PROVIDER, OnnxSceneEncoder, SceneGpuError, SceneIndex, SceneMatch,
    SceneModelError, SceneSource, scene_model_key,
)
from test_library import NOW, video_file
from test_scene_index import FakeEncoder, FakeMedia, finished, make_index, wait_until
from test_scene_model import check_script, colored, model_directory  # noqa: F401 - check_script는 픽스처
from test_scene_search import SceneMedia


# --- 설정 ---

def open_core(tmp_path, **kwargs):
    return AppCore(media=SceneMedia(), clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3', **kwargs)


def test_acceleration_is_auto_until_changed_and_survives_a_restart(tmp_path):
    core = open_core(tmp_path)
    assert core.scene_index_acceleration() == 'auto'
    core.set_scene_index_acceleration('cpu')
    core.close()
    core = open_core(tmp_path)
    assert core.scene_index_acceleration() == 'cpu'
    core.set_scene_index_acceleration('auto')
    assert core.scene_index_acceleration() == 'auto'
    core.close()


@pytest.mark.parametrize('value', ['gpu', '', None, True, ['cpu']])
def test_unknown_acceleration_is_refused_and_a_broken_stored_value_reads_as_auto(tmp_path, value):
    core = open_core(tmp_path)
    core.set_scene_index_acceleration('cpu')
    with pytest.raises(ValueError):
        core.set_scene_index_acceleration(value)
    assert core.scene_index_acceleration() == 'cpu'
    core.settings.set(SCENE_ACCELERATION_KEY, value)
    assert core.scene_index_acceleration() == 'auto'
    core.close()


def test_core_indexes_with_the_stored_acceleration(tmp_path):
    encoder = FakeEncoder()
    core = open_core(tmp_path, scene_encoder=encoder)
    core._media.kinds['a.mkv'] = [1, 2]
    core.add_file(video_file(tmp_path / 'videos', 'a.mkv', b'a'))
    core.set_scene_index_acceleration('cpu')
    core.request_scene_index([core.videos()[0].id])
    assert wait_until(lambda: not core.scene_index_status().running)
    assert not core.scene_index_status().failures and encoder.accelerations == ['cpu']
    core.close()


# --- 색인: 적용 시점과 장치 표시 ---

class Setting:
    def __init__(self, value='auto'):
        self.value = value

    def __call__(self):
        return self.value


def test_change_while_indexing_applies_to_the_next_video_and_the_status_names_the_device_in_use(tmp_path):
    setting, encoder = Setting(), FakeEncoder()
    media, seen = FakeMedia({'a.mp4': [1] * 4, 'b.mp4': [2] * 4}), []
    index = make_index(tmp_path, media, encoder=encoder, acceleration=setting,
                       sources={1: ('a.mp4', 8.0), 2: ('b.mp4', 8.0)})

    def on_frame(name, seconds):
        seen.append((name, index.status().phase, index.status().device))
        if (name, seconds) == ('a.mp4', 2.0):
            setting.value = 'cpu'

    media.on_frame = on_frame
    index.request([1, 2])
    assert finished(index) and not index.status().failures
    assert encoder.accelerations == ['auto', 'cpu']
    assert seen == [('a.mp4', 'indexing', 'gpu')] * 4 + [('b.mp4', 'indexing', 'cpu')] * 4
    assert index.status().device == ''
    index.shutdown()


def test_change_applies_when_a_stopped_video_is_resumed_and_keeps_the_scenes_already_saved(tmp_path):
    setting, encoder = Setting(), FakeEncoder()
    media = FakeMedia({'a.mp4': [1] * 20})
    index = make_index(tmp_path, media, encoder=encoder, acceleration=setting, sources={1: ('a.mp4', 40.0)})
    media.on_frame = lambda name, seconds: index.stop() if seconds == 34.0 else None
    index.request([1])
    assert finished(index)
    saved = index.store().progress('v1:1:a.mp4')[0]
    assert saved == 32.0
    setting.value, media.on_frame, media.seen = 'cpu', None, []
    index.request([1])
    assert finished(index) and encoder.accelerations == ['auto', 'cpu']
    assert media.seen[0] == ('a.mp4', saved)
    assert index.store().progress('v1:1:a.mp4') == (40.0, True)
    assert len(index.store().vectors('v1:1:a.mp4')[0]) == 20
    index.shutdown()


def test_change_applies_when_indexing_resumes_after_playback(tmp_path):
    setting, encoder, playing = Setting(), FakeEncoder(), Event()
    media = FakeMedia({'a.mp4': [1] * 4})
    index = make_index(tmp_path, media, encoder=encoder, acceleration=setting, playing=playing.is_set,
                       sources={1: ('a.mp4', 8.0)})
    media.on_frame = lambda name, seconds: playing.set() if seconds == 2.0 and len(encoder.accelerations) == 1 else None
    index.request([1])
    assert wait_until(lambda: index.status().phase == 'waiting')
    setting.value = 'cpu'
    playing.clear()
    assert finished(index) and encoder.accelerations == ['auto', 'cpu']
    assert index.store().progress('v1:1:a.mp4') == (8.0, True)
    index.shutdown()


class GpuFails(FakeEncoder):
    """GPU를 열지 못하거나(open), 열었지만 정한 장면 수를 처리한 뒤 실패하는(inference) 인코더."""

    def __init__(self, failure, *, scenes_before_failure=0):
        super().__init__()
        self.failure, self.scenes_left = failure, scenes_before_failure
        self.device = ''

    def prepare_images(self, acceleration):
        super().prepare_images(acceleration)
        self.device = 'gpu' if acceleration == 'auto' and self.failure != 'open' else 'cpu'
        return self.device

    def encode_images(self, pixels):
        if self.device == 'gpu':
            if not self.scenes_left:
                raise SceneGpuError('GPU device removed')
            self.scenes_left -= 1
        return super().encode_images(pixels)


def device_seen_at_each_scene(index, media):
    seen = []

    def on_frame(name, seconds):
        status = index.status()
        seen.append((name, seconds, status.device, status.gpu_failed))
    media.on_frame = on_frame
    return seen


@pytest.mark.parametrize('failure,first_scene_on_cpu', [('open', 0), ('inference', 20)])
def test_gpu_failure_continues_the_same_video_on_the_cpu_and_never_tries_the_gpu_again(tmp_path, failure, first_scene_on_cpu):
    kinds = [number % 7 for number in range(24)]
    media, encoder = FakeMedia({'a.mp4': kinds, 'b.mp4': [3]}), GpuFails(failure, scenes_before_failure=20)
    index = make_index(tmp_path, media, encoder=encoder, sources={1: ('a.mp4', 48.0), 2: ('b.mp4', 2.0)})
    seen = device_seen_at_each_scene(index, media)
    index.request([1, 2])
    assert finished(index) and index.status().failures == ()
    times, vectors = index.store().vectors('v1:1:a.mp4')
    assert list(times) == [number * 2.0 for number in range(24)], '실패한 장면도 빠지거나 겹치지 않는다'
    assert list(np.argmax(vectors, axis=1)) == kinds
    # on_frame은 장면을 건네기 전에 불리므로 실패한 장면의 다음 장면부터 CPU로 보인다.
    changed = first_scene_on_cpu + 1 if failure == 'inference' else 0
    assert [entry[2:] for entry in seen if entry[0] == 'a.mp4'] == [('gpu', False)] * changed + [('cpu', True)] * (24 - changed)
    assert [entry[2:] for entry in seen if entry[0] == 'b.mp4'] == [('cpu', True)]
    assert not index.status().gpu_failed

    index.request([1])
    assert finished(index)
    assert encoder.accelerations.count('auto') == 1, '앱을 끌 때까지 GPU를 다시 시도하지 않는다'
    index.shutdown()


def test_choosing_cpu_only_shows_no_gpu_failure_even_after_one(tmp_path):
    setting = Setting('cpu')
    media, encoder = FakeMedia({name: [1] for name in ('a.mp4', 'b.mp4', 'c.mp4', 'd.mp4')}), GpuFails('open')
    index = make_index(tmp_path, media, encoder=encoder, acceleration=setting,
                       sources={number: (name, 2.0) for number, name in enumerate(media.kinds, 1)})
    seen = device_seen_at_each_scene(index, media)
    for number, value in enumerate(('cpu', 'auto', 'cpu', 'auto'), 1):
        setting.value = value
        index.request([number])
        assert finished(index)
    assert [entry[2:] for entry in seen] == [('cpu', False), ('cpu', True), ('cpu', False), ('cpu', True)]
    assert encoder.accelerations == ['cpu', 'auto', 'cpu', 'cpu']
    index.shutdown()


def test_video_fails_when_the_cpu_cannot_index_it_either(tmp_path):
    class Broken(GpuFails):
        def encode_images(self, pixels):
            if self.device == 'cpu':
                raise SceneModelError('장면 검색 모델이 장면을 처리하지 못했습니다.')
            return super().encode_images(pixels)

    index = make_index(tmp_path, FakeMedia({'a.mp4': [1]}), encoder=Broken('inference'), sources={1: ('a.mp4', 2.0)})
    index.request([1])
    assert finished(index)
    assert [failure.message for failure in index.status().failures] == ['장면 검색 모델이 장면을 처리하지 못했습니다.']
    assert index.store().progress('v1:1:a.mp4') == (0.0, False)
    index.shutdown()


def test_progress_is_not_shown_as_paused_while_the_model_reopens_after_playback(tmp_path):
    playing, phases = Event(), []

    class Encoder(FakeEncoder):
        def prepare_images(self, acceleration):
            phases.append(index.status().phase)
            return super().prepare_images(acceleration)

    media, encoder = FakeMedia({'a.mp4': [1] * 4}), Encoder()
    index = make_index(tmp_path, media, encoder=encoder, playing=playing.is_set, sources={1: ('a.mp4', 8.0)})
    media.on_frame = lambda name, seconds: playing.set() if seconds == 2.0 and len(phases) == 1 else None
    index.request([1])
    assert wait_until(lambda: index.status().phase == 'waiting')
    playing.clear()
    assert finished(index) and phases == ['checking', 'checking']
    index.shutdown()


def test_finishing_worker_does_not_unload_the_model_a_new_request_opened(tmp_path):
    """앞 작업자가 라이브러리에 없는 장면을 지우는 동안 들어온 요청은 새 작업자가 맡는다. 그 작업자의 모델을 내리면 안 된다."""
    events, pruning, prune = [], Event(), Event()

    class Encoder(FakeEncoder):
        def prepare_images(self, acceleration):
            events.append('open')
            return super().prepare_images(acceleration)

        def encode_images(self, pixels):
            events.append('encode')
            return super().encode_images(pixels)

        def release_images(self):
            events.append('release')

    def known():
        if not pruning.is_set():
            pruning.set()
            assert prune.wait(10)
        return ['v1:1:a.mp4', 'v1:2:b.mp4']

    media = FakeMedia({'a.mp4': [1], 'b.mp4': [2, 3]})
    media.on_frame = lambda name, seconds: (prune.set(), first.join(10)) if name == 'b.mp4' and seconds == 2.0 else None
    index = make_index(tmp_path, media, encoder=Encoder(), known=known, sources={1: ('a.mp4', 2.0), 2: ('b.mp4', 4.0)})
    index.request([1])
    assert pruning.wait(10)
    first = index._worker
    index.request([2])
    assert wait_until(lambda: index.store().progress('v1:2:b.mp4')[1]) and finished(index)
    assert wait_until(lambda: events.count('release') == 2)
    assert events == ['open', 'encode', 'release', 'open', 'encode', 'encode', 'release']
    index.shutdown()


@pytest.mark.parametrize('release_error', [None, RuntimeError('device removed')])
def test_failed_video_requested_again_while_the_model_unloads_is_indexed(tmp_path, release_error):
    releasing, release = Event(), Event()

    class Encoder(FakeEncoder):
        broken = True

        def encode_images(self, pixels):
            if self.broken:
                raise SceneModelError('GPU로 색인하지 못했습니다.')
            return super().encode_images(pixels)

        def release_images(self):
            releasing.set()
            assert release.wait(10)
            if release_error:
                raise release_error

    encoder = Encoder()
    index = make_index(tmp_path, FakeMedia({'a.mp4': [1, 2]}), encoder=encoder, sources={1: ('a.mp4', 4.0)})
    index.request([1])
    assert releasing.wait(10) and index.status().failures
    encoder.broken = False
    index.request([1])
    release.set()
    assert finished(index) and index.store().progress('v1:1:a.mp4') == (4.0, True)
    assert index.status().failures == ()
    index.shutdown()


def test_failed_video_requested_again_while_failure_is_being_logged_is_indexed(tmp_path):
    import logging
    from my_video_manager import scene_index

    logging_failure, resume_logging = Event(), Event()

    class BlockingHandler(logging.Handler):
        def emit(self, record):
            if '장면 색인 실패' in record.getMessage() and not logging_failure.is_set():
                logging_failure.set()
                assert resume_logging.wait(10)

    class Encoder(FakeEncoder):
        broken = True

        def encode_images(self, pixels):
            if self.broken:
                raise SceneModelError('GPU로 색인하지 못했습니다.')
            return super().encode_images(pixels)

    handler = BlockingHandler()
    scene_index.logger.addHandler(handler)
    encoder = Encoder()
    index = make_index(tmp_path, FakeMedia({'a.mp4': [1, 2]}), encoder=encoder, sources={1: ('a.mp4', 4.0)})
    try:
        index.request([1])
        assert logging_failure.wait(10)
        assert [failure.video_id for failure in index.status().failures] == [1]
        encoder.broken = False
        index.request([1])
        resume_logging.set()
        assert finished(index)
        assert index.store().progress('v1:1:a.mp4') == (4.0, True)
        assert index.status().failures == ()
    finally:
        resume_logging.set()
        scene_index.logger.removeHandler(handler)
        index.shutdown()


def test_video_indexed_on_one_device_is_not_indexed_again_after_the_setting_changes(tmp_path):
    media = FakeMedia({'a.mp4': [1, 2, 3]})
    sources = {1: ('a.mp4', 6.0)}
    index = make_index(tmp_path, media, acceleration=lambda: 'auto', sources=sources)
    index.request([1])
    assert finished(index)
    times, vectors = index.store().vectors('v1:1:a.mp4')
    assert index.store().model == scene_model_key()
    index.shutdown()

    media.seen = []
    index = make_index(tmp_path, media, acceleration=lambda: 'cpu', sources=sources)
    index.request([1])
    assert finished(index) and media.seen == []
    again = index.store().vectors('v1:1:a.mp4')
    assert np.array_equal(again[0], times) and np.array_equal(again[1], vectors)
    index.shutdown()


# --- 실제 인코더의 장치 고르기 (onnxruntime의 세션 만들기만 가로챈다) ---

@pytest.fixture
def runtime(monkeypatch):
    """GPU가 있는 척하는 onnxruntime. 세션은 진짜 CPU 세션이고, 요청받은 장치를 기록해 그대로 돌려준다."""
    import onnxruntime
    from my_video_manager import scene_index

    class Runtime:
        opened = []
        gpu_error = None
        available = [SCENE_GPU_PROVIDER, 'CPUExecutionProvider']
        directml_ready = (True, '')

    state = Runtime()
    state.opened = []
    real = onnxruntime.InferenceSession

    def session(path, options, *, providers, **kwargs):
        names = [provider if isinstance(provider, str) else provider[0] for provider in providers]
        state.opened.append((Path(path).name, names))
        assert kwargs == {'enable_fallback': 0}, 'onnxruntime이 말없이 CPU로 바꾸면 보이는 장치가 틀린다'
        if SCENE_GPU_PROVIDER in names and state.gpu_error:
            raise state.gpu_error
        opened = real(path, options, providers=['CPUExecutionProvider'], **kwargs)
        monkeypatch.setattr(opened, 'get_providers', lambda: names, raising=False)
        return opened

    monkeypatch.setattr(onnxruntime, 'InferenceSession', session)
    monkeypatch.setattr(onnxruntime, 'get_available_providers', lambda: state.available)
    monkeypatch.setattr(scene_index, 'check_directml_dll', lambda ort=None: state.directml_ready)
    return state


GPU, CPU = [SCENE_GPU_PROVIDER, 'CPUExecutionProvider'], ['CPUExecutionProvider']


def test_auto_opens_only_the_image_model_on_the_gpu(tmp_path, runtime, monkeypatch):
    from types import SimpleNamespace

    directory = model_directory(tmp_path)
    (directory / 'textual.onnx').write_bytes((directory / 'visual.onnx').read_bytes())
    encoder = OnnxSceneEncoder(directory)
    monkeypatch.setattr(encoder, '_text_tokenizer', lambda: SimpleNamespace(encode=lambda text: SimpleNamespace(ids=[1])))
    assert encoder.prepare_images('auto') == 'gpu'
    assert encoder.encode_images(colored(2)).shape == (2, 3)
    with pytest.raises(Exception):
        encoder.encode_text('바다')  # 가짜 모델이라 추론은 실패하지만 세션은 연다.
    assert runtime.opened == [('visual.onnx', GPU), ('textual.onnx', CPU)]


def test_cpu_only_never_asks_for_the_gpu_and_a_change_reopens_the_image_model_once(tmp_path, runtime):
    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    assert encoder.prepare_images('cpu') == 'cpu' and encoder.prepare_images('cpu') == 'cpu'
    assert runtime.opened == [('visual.onnx', CPU)]
    assert encoder.prepare_images('auto') == 'gpu' and encoder.prepare_images('auto') == 'gpu'
    assert runtime.opened == [('visual.onnx', CPU), ('visual.onnx', GPU)]
    encoder.release_images()
    encoder.encode_images(colored(1))
    assert runtime.opened[2:] == [('visual.onnx', GPU)], '내린 뒤 다시 열 때도 고른 설정을 따른다'


def test_auto_opens_the_image_model_on_the_cpu_when_the_gpu_cannot_be_used(tmp_path, runtime):
    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    runtime.gpu_error = RuntimeError('No GPUs or NPUs detected.')
    assert encoder.prepare_images('auto') == 'cpu'
    assert runtime.opened == [('visual.onnx', GPU), ('visual.onnx', CPU)]
    assert encoder.encode_images(colored(1)).shape == (1, 3)

    runtime.opened, runtime.available = [], ['CPUExecutionProvider']
    assert OnnxSceneEncoder(encoder.directory).prepare_images('auto') == 'cpu'
    assert runtime.opened == [('visual.onnx', CPU)]


@pytest.mark.parametrize('broken', ['error', 'nan'])
def test_failed_inference_is_told_apart_by_device_and_never_returns_broken_vectors(tmp_path, runtime, monkeypatch, broken):
    def run(*args):
        if broken == 'error':
            raise RuntimeError('GPU device removed')
        return [np.full((1, 3), np.nan, dtype=np.float32)]

    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    for acceleration, on_gpu in (('auto', True), ('cpu', False)):
        encoder.prepare_images(acceleration)
        monkeypatch.setattr(encoder._visual, 'run', run, raising=False)
        with pytest.raises(SceneModelError) as failure:
            encoder.encode_images(colored(1))
        assert isinstance(failure.value, SceneGpuError) is on_gpu
        assert not failure.value.load, '모델 파일 손상으로 알고 다시 내려받으면 안 된다'
        assert encoder.encode_images(colored(1)).shape == (1, 3), '실패한 세션은 버리고 새로 연다'


@pytest.mark.parametrize('failure', ['open', 'inference'])
def test_real_encoder_finishes_every_video_on_the_cpu_after_one_gpu_failure(tmp_path, runtime, monkeypatch, failure):
    if failure == 'open':
        runtime.gpu_error = RuntimeError('No devices detected')
    else:
        real = OnnxSceneEncoder._visual_session

        def broken_on_gpu(encoder):
            session = real(encoder)
            if SCENE_GPU_PROVIDER in session.get_providers():
                def run(*args):
                    raise RuntimeError('GPU device removed')
                monkeypatch.setattr(session, 'run', run, raising=False)
            return session
        monkeypatch.setattr(OnnxSceneEncoder, '_visual_session', broken_on_gpu)
    media = FakeMedia({'a.mp4': [1] * 3, 'b.mp4': [2] * 3})
    index = make_index(tmp_path, media, encoder=OnnxSceneEncoder(model_directory(tmp_path)),
                       sources={1: ('a.mp4', 6.0), 2: ('b.mp4', 6.0)})
    index.request([1, 2])
    assert finished(index) and index.status().failures == ()
    assert [len(index.store().vectors(f'v1:{name}')[0]) for name in ('1:a.mp4', '2:b.mp4')] == [3, 3]
    assert runtime.opened == [('visual.onnx', GPU), ('visual.onnx', CPU)], '다음 영상에서 GPU도 CPU도 다시 열지 않는다'
    index.shutdown()


@pytest.mark.parametrize('broken', [
    np.empty((1, 0), dtype=np.float32),
    np.empty((0, 3), dtype=np.float32),
    np.ones((2, 3), dtype=np.float32),
    np.ones((1, 5), dtype=np.float32),
    np.ones((3,), dtype=np.float32),
    np.full((1, 3), np.inf, dtype=np.float32),
])
def test_bad_gpu_output_shape_or_empty_vector_falls_back_to_cpu_and_fails_when_cpu_also_breaks(
        tmp_path, runtime, monkeypatch, broken):
    directory = model_directory(tmp_path)
    encoder = OnnxSceneEncoder(directory)
    for acceleration, on_gpu in (('auto', True), ('cpu', False)):
        encoder.prepare_images(acceleration)
        monkeypatch.setattr(encoder._visual, 'run', lambda *args: [broken], raising=False)
        with pytest.raises(SceneModelError) as failure:
            encoder.encode_images(colored(1))
        assert isinstance(failure.value, SceneGpuError) is on_gpu
        assert not failure.value.load
        assert encoder.encode_images(colored(1)).shape == (1, 3)

    real = OnnxSceneEncoder._visual_session
    runtime.opened = []

    def broken_on_gpu(enc):
        session = real(enc)
        if SCENE_GPU_PROVIDER in session.get_providers():
            monkeypatch.setattr(session, 'run', lambda *args: [broken], raising=False)
        return session

    monkeypatch.setattr(OnnxSceneEncoder, '_visual_session', broken_on_gpu)
    media = FakeMedia({'a.mp4': [1, 2, 3], 'b.mp4': [4, 5]})
    index = make_index(tmp_path / 'gpu_only', media, encoder=OnnxSceneEncoder(directory),
                       sources={1: ('a.mp4', 6.0), 2: ('b.mp4', 4.0)})
    index.request([1, 2])
    assert finished(index) and index.status().failures == ()
    assert [len(index.store().vectors(f'v1:{name}')[0]) for name in ('1:a.mp4', '2:b.mp4')] == [3, 2]
    assert runtime.opened == [('visual.onnx', GPU), ('visual.onnx', CPU)]
    index.shutdown()

    calls = []

    def broken_on_both(enc):
        session = real(enc)
        device = 'gpu' if SCENE_GPU_PROVIDER in session.get_providers() else 'cpu'

        def run(*args):
            calls.append(device)
            return [broken]

        monkeypatch.setattr(session, 'run', run, raising=False)
        return session

    monkeypatch.setattr(OnnxSceneEncoder, '_visual_session', broken_on_both)
    index = make_index(tmp_path / 'both', FakeMedia({'a.mp4': [1, 2]}),
                       encoder=OnnxSceneEncoder(directory),
                       sources={1: ('a.mp4', 4.0)})
    index.request([1])
    assert finished(index)
    assert len(index.status().failures) == 1
    assert index.store().progress('v1:1:a.mp4') == (0.0, False)
    assert calls == ['gpu', 'cpu']
    index.shutdown()


@pytest.mark.parametrize('cpu_also_wrong', [False, True])
def test_gpu_vector_dimension_change_mid_video_falls_back_to_cpu_once(tmp_path, cpu_also_wrong):
    class DimensionMismatchOnGpu(FakeEncoder):
        def __init__(self):
            super().__init__()
            self.device = 'cpu'
            self.gpu_calls = 0
            self.cpu_calls = 0

        def prepare_images(self, acceleration):
            super().prepare_images(acceleration)
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            if self.device == 'gpu':
                self.gpu_calls += 1
                if self.gpu_calls == 2:
                    return np.ones((len(pixels), 5), dtype=np.float32)
            else:
                self.cpu_calls += 1
                if cpu_also_wrong:
                    return np.ones((len(pixels), 5), dtype=np.float32)
            return super().encode_images(pixels)

    encoder = DimensionMismatchOnGpu()
    media = FakeMedia({'a.mp4': [1, 2, 3], 'b.mp4': [4, 5]})
    index = make_index(tmp_path, media, encoder=encoder, sources={1: ('a.mp4', 6.0), 2: ('b.mp4', 4.0)})
    index.request([1, 2])
    assert finished(index)
    if cpu_also_wrong:
        assert [failure.video_id for failure in index.status().failures] == [1]
        assert index.store().progress('v1:1:a.mp4') == (0.0, False)
        assert encoder.cpu_calls == 3
    else:
        assert index.status().failures == ()
        assert [len(index.store().vectors(f'v1:{name}')[0]) for name in ('1:a.mp4', '2:b.mp4')] == [3, 2]
        assert encoder.accelerations == ['auto', 'cpu', 'cpu']
    index.shutdown()


def test_stop_while_waiting_on_failing_gpu_skips_cpu_fallback_and_resumes_on_cpu_from_that_scene(tmp_path):
    in_gpu, fail_gpu = Event(), Event()
    kinds = [number % 7 for number in range(20)]

    class BlockingGpuFailEncoder(FakeEncoder):
        def __init__(self):
            super().__init__()
            self.device = 'cpu'
            self.gpu_calls = 0
            self.cpu_encodes = 0

        def prepare_images(self, acceleration):
            super().prepare_images(acceleration)
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            if self.device == 'gpu':
                self.gpu_calls += 1
                if self.gpu_calls == 19:
                    in_gpu.set()
                    assert fail_gpu.wait(10)
                    raise SceneGpuError('GPU device removed')
            else:
                self.cpu_encodes += 1
            return super().encode_images(pixels)

    encoder = BlockingGpuFailEncoder()
    media = FakeMedia({'a.mp4': kinds})
    index = make_index(tmp_path, media, encoder=encoder, sources={1: ('a.mp4', 40.0)})
    try:
        index.request([1])
        assert in_gpu.wait(10)
        index.stop()
        fail_gpu.set()
        assert finished(index)
        assert encoder.accelerations == ['auto']
        assert encoder.cpu_encodes == 0
        assert index.status().failures == ()
        assert index.store().progress('v1:1:a.mp4') == (32.0, False)

        index.request([1])
        assert finished(index)
        assert index.status().failures == ()
        assert encoder.accelerations == ['auto', 'cpu']
        times, vectors = index.store().vectors('v1:1:a.mp4')
        assert times.tolist() == [2.0 * i for i in range(20)]
        assert np.argmax(vectors, axis=1).tolist() == kinds
        assert index.store().progress('v1:1:a.mp4') == (40.0, True)
    finally:
        fail_gpu.set()
        index.shutdown()


def test_shutdown_while_waiting_on_failing_gpu_skips_cpu_fallback_and_returns_promptly(tmp_path):
    from threading import Thread
    import time

    in_gpu, fail_gpu, cpu_opened, unblock_cpu = Event(), Event(), Event(), Event()

    class SlowCpuFallbackEncoder(FakeEncoder):
        def __init__(self):
            super().__init__()
            self.device = 'cpu'
            self.cpu_encodes = 0

        def prepare_images(self, acceleration):
            super().prepare_images(acceleration)
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            if self.device == 'cpu':
                cpu_opened.set()
                unblock_cpu.wait(10)
            return self.device

        def encode_images(self, pixels):
            if self.device == 'gpu':
                in_gpu.set()
                assert fail_gpu.wait(10)
                raise SceneGpuError('GPU device removed')
            self.cpu_encodes += 1
            return super().encode_images(pixels)

    encoder = SlowCpuFallbackEncoder()
    index = make_index(tmp_path, FakeMedia({'a.mp4': [1, 2]}), encoder=encoder, sources={1: ('a.mp4', 4.0)})
    try:
        index.request([1])
        assert in_gpu.wait(10)
        started = time.monotonic()
        closer = Thread(target=lambda: index.shutdown(timeout=1.5))
        closer.start()
        assert wait_until(lambda: index._closed)
        fail_gpu.set()
        closer.join(timeout=3.0)
        elapsed = time.monotonic() - started
        assert not closer.is_alive()
        assert elapsed < 1.2
        assert not cpu_opened.is_set()
        assert encoder.cpu_encodes == 0
        assert index.status().failures == ()
    finally:
        fail_gpu.set()
        unblock_cpu.set()
        index.shutdown()


def test_playback_while_waiting_on_failing_gpu_saves_prior_scenes_skips_cpu_and_resumes_from_failed_scene(tmp_path):
    in_gpu, fail_gpu, playing = Event(), Event(), Event()
    kinds = [1, 2, 3, 4, 5, 6]

    class BlockingGpuFailEncoder(FakeEncoder):
        def __init__(self):
            super().__init__()
            self.device = 'cpu'
            self.gpu_calls = 0
            self.cpu_encodes = 0

        def prepare_images(self, acceleration):
            super().prepare_images(acceleration)
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            if self.device == 'gpu':
                self.gpu_calls += 1
                if self.gpu_calls == 3:
                    in_gpu.set()
                    assert fail_gpu.wait(10)
                    raise SceneGpuError('GPU device removed')
            else:
                self.cpu_encodes += 1
            return super().encode_images(pixels)

    encoder = BlockingGpuFailEncoder()
    media = FakeMedia({'a.mp4': kinds})
    index = make_index(tmp_path, media, encoder=encoder, playing=playing.is_set, sources={1: ('a.mp4', 12.0)})
    try:
        index.request([1])
        assert in_gpu.wait(10)
        playing.set()
        fail_gpu.set()
        assert wait_until(lambda: index.status().phase == 'waiting')
        assert encoder.accelerations == ['auto']
        assert encoder.cpu_encodes == 0
        assert index.status().failures == ()
        assert index.store().progress('v1:1:a.mp4') == (4.0, False)
        assert index.store().vectors('v1:1:a.mp4')[0].tolist() == [0.0, 2.0]

        media.seen.clear()
        playing.clear()
        assert finished(index)
        assert index.status().failures == ()
        assert encoder.accelerations == ['auto', 'cpu']
        assert media.seen[0] == ('a.mp4', 4.0)
        times, vectors = index.store().vectors('v1:1:a.mp4')
        assert times.tolist() == [0.0, 2.0, 4.0, 6.0, 8.0, 10.0]
        assert np.argmax(vectors, axis=1).tolist() == kinds
        assert index.store().progress('v1:1:a.mp4') == (12.0, True)
    finally:
        fail_gpu.set()
        playing.clear()
        index.shutdown()


@pytest.mark.parametrize('interrupt', ['stop', 'shutdown', 'playback'])
def test_interruption_while_opening_cpu_fallback_model_skips_cpu_inference(tmp_path, interrupt):
    from threading import Thread

    opening_cpu, release_cpu, playing = Event(), Event(), Event()
    kinds = [1, 2, 3, 4]

    class BlockingCpuOpenEncoder(FakeEncoder):
        def __init__(self):
            super().__init__()
            self.device = 'cpu'
            self.gpu_calls = 0
            self.cpu_encodes = 0
            self.cpu_opens = 0

        def prepare_images(self, acceleration):
            super().prepare_images(acceleration)
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            if self.device == 'cpu':
                self.cpu_opens += 1
                if self.cpu_opens == 1:
                    opening_cpu.set()
                    assert release_cpu.wait(10)
            return self.device

        def encode_images(self, pixels):
            if self.device == 'gpu':
                self.gpu_calls += 1
                if self.gpu_calls == 2:
                    raise SceneGpuError('GPU device removed')
            else:
                self.cpu_encodes += 1
            return super().encode_images(pixels)

    encoder = BlockingCpuOpenEncoder()
    media = FakeMedia({'a.mp4': kinds})
    index = make_index(tmp_path, media, encoder=encoder, playing=playing.is_set, sources={1: ('a.mp4', 8.0)})
    try:
        index.request([1])
        assert opening_cpu.wait(10)
        if interrupt == 'stop':
            index.stop()
            release_cpu.set()
            assert finished(index)
            assert encoder.cpu_encodes == 0
            assert index.status().failures == ()
            assert index.store().progress('v1:1:a.mp4') == (0.0, False)
            index.request([1])
            assert finished(index)
            assert index.status().failures == ()
            assert encoder.accelerations == ['auto', 'cpu', 'cpu']
            times, vectors = index.store().vectors('v1:1:a.mp4')
            assert times.tolist() == [0.0, 2.0, 4.0, 6.0]
            assert np.argmax(vectors, axis=1).tolist() == kinds
        elif interrupt == 'shutdown':
            closer = Thread(target=lambda: index.shutdown(timeout=1.5))
            closer.start()
            assert wait_until(lambda: index._closed)
            release_cpu.set()
            closer.join(timeout=3.0)
            assert not closer.is_alive()
            assert encoder.cpu_encodes == 0
            assert index.status().failures == ()
        else:
            playing.set()
            release_cpu.set()
            assert wait_until(lambda: index.status().phase == 'waiting')
            assert encoder.cpu_encodes == 0
            assert index.status().failures == ()
            assert index.store().progress('v1:1:a.mp4') == (2.0, False)
            assert index.store().vectors('v1:1:a.mp4')[0].tolist() == [0.0]
            media.seen.clear()
            playing.clear()
            assert finished(index)
            assert index.status().failures == ()
            assert media.seen[0] == ('a.mp4', 2.0)
            times, vectors = index.store().vectors('v1:1:a.mp4')
            assert times.tolist() == [0.0, 2.0, 4.0, 6.0]
            assert np.argmax(vectors, axis=1).tolist() == kinds
    finally:
        release_cpu.set()
        playing.clear()
        index.shutdown()


def test_damaged_image_model_is_still_reported_as_a_load_error_with_a_gpu(tmp_path, runtime):
    directory = model_directory(tmp_path)
    (directory / 'visual.onnx').write_bytes(b'damaged')
    with pytest.raises(SceneModelError) as raised:
        OnnxSceneEncoder(directory).prepare_images('auto')
    assert raised.value.load


def _setup_directml_boundary(monkeypatch, tmp_path, *, windll, bundled_name=None, platform='win32',
                             available=(SCENE_GPU_PROVIDER, 'CPUExecutionProvider'),
                             system_dll_present=True):
    import ctypes
    import sys
    from types import SimpleNamespace
    import onnxruntime

    ort_root = tmp_path / 'fake_ort'
    capi = ort_root / 'capi'
    capi.mkdir(parents=True, exist_ok=True)
    ort_init = ort_root / '__init__.py'
    ort_init.write_text('', encoding='utf-8')
    bundled_path = None
    if bundled_name is not None:
        bundled_path = capi / bundled_name
        bundled_path.write_bytes(b'')

    sys32 = (tmp_path / 'fake_system32').resolve()
    sys32.mkdir(parents=True, exist_ok=True)
    if system_dll_present:
        (sys32 / 'DirectML.dll').write_bytes(b'')

    def fake_get_system_directory(buf, size):
        text = str(sys32)
        if buf is None or size == 0:
            return len(text) + 1
        buf.value = text
        return len(text)

    fake_kernel32 = SimpleNamespace(GetSystemDirectoryW=fake_get_system_directory)

    def dispatch_windll(name, *args, **kwargs):
        if Path(str(name)).name.lower() in ('kernel32', 'kernel32.dll'):
            return fake_kernel32
        return windll(name, *args, **kwargs)

    opened = []
    real_session = onnxruntime.InferenceSession

    def fake_session(path, options, *, providers, **kwargs):
        names = [provider if isinstance(provider, str) else provider[0] for provider in providers]
        opened.append((Path(path).name, names))
        assert kwargs == {'enable_fallback': 0}
        session = real_session(path, options, providers=['CPUExecutionProvider'], **kwargs)
        monkeypatch.setattr(session, 'get_providers', lambda: names, raising=False)
        return session

    monkeypatch.setattr(sys, 'platform', platform)
    if windll is None:
        monkeypatch.delattr(ctypes, 'WinDLL', raising=False)
    else:
        monkeypatch.setattr(ctypes, 'WinDLL', dispatch_windll, raising=False)
    monkeypatch.setattr(onnxruntime, '__file__', str(ort_init))
    monkeypatch.setattr(onnxruntime, 'InferenceSession', fake_session)
    monkeypatch.setattr(onnxruntime, 'get_available_providers', lambda: list(available))
    return opened, bundled_path, sys32


def test_missing_directml_dll_falls_back_to_cpu_without_opening_gpu_session(tmp_path, monkeypatch, caplog):
    import logging

    def missing_dll(name, **kwargs):
        raise FileNotFoundError(f'Could not find module {name!r}')

    opened, _, _ = _setup_directml_boundary(monkeypatch, tmp_path / 'ort', windll=missing_dll)
    directory = model_directory(tmp_path)
    caplog.set_level(logging.WARNING, logger='my_video_manager.scene_index')

    encoder = OnnxSceneEncoder(directory)
    assert encoder.prepare_images('auto') == 'cpu'
    assert opened == [('visual.onnx', CPU)]
    assert any('DirectML.dll' in record.getMessage() and 'CPU' in record.getMessage() for record in caplog.records)

    opened.clear()
    media = FakeMedia({'a.mp4': [1, 2, 3], 'b.mp4': [4, 5]})
    index = make_index(tmp_path / 'index', media, encoder=OnnxSceneEncoder(directory),
                       sources={1: ('a.mp4', 6.0), 2: ('b.mp4', 4.0)})
    seen = device_seen_at_each_scene(index, media)
    index.request([1, 2])
    assert finished(index) and index.status().failures == ()
    assert [len(index.store().vectors(f'v1:{name}')[0]) for name in ('1:a.mp4', '2:b.mp4')] == [3, 2]
    assert [entry[2:] for entry in seen] == [('cpu', True)] * 5
    assert opened == [('visual.onnx', CPU)]
    index.shutdown()


def test_directml_dll_without_dml_create_device1_falls_back_to_cpu_without_opening_gpu_session(
        tmp_path, monkeypatch, caplog):
    import logging
    from types import SimpleNamespace

    opened, _, _ = _setup_directml_boundary(
        monkeypatch, tmp_path / 'ort', windll=lambda name, **kwargs: SimpleNamespace(),
    )
    caplog.set_level(logging.WARNING, logger='my_video_manager.scene_index')

    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    assert encoder.prepare_images('auto') == 'cpu'
    assert opened == [('visual.onnx', CPU)]
    assert any(
        'DirectML.dll' in record.getMessage() and 'DMLCreateDevice1' in record.getMessage()
        for record in caplog.records
    )


def test_wrapped_directml_load_error_reports_original_cause(tmp_path, monkeypatch, caplog):
    import logging
    from my_video_manager.scene_index import check_directml_dll

    def wrapped_error(name, **kwargs):
        cause = OSError('[WinError 193] %1은 올바른 Win32 응용 프로그램이 아닙니다.')
        raise OSError(f'Failed to load dynlib/dll {name!r}. Most likely not found when frozen.') from cause

    opened, _, _ = _setup_directml_boundary(monkeypatch, tmp_path / 'ort', windll=wrapped_error)
    caplog.set_level(logging.WARNING, logger='my_video_manager.scene_index')

    ready, reason = check_directml_dll()
    assert ready is False
    assert '[WinError 193]' in reason
    assert 'Failed to load dynlib/dll' not in reason

    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    assert encoder.prepare_images('auto') == 'cpu'
    assert opened == [('visual.onnx', CPU)]
    assert any('[WinError 193]' in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize('bundled_name', [None, 'DirectML.dll', 'directml.dll'])
def test_directml_dll_check_uses_system32_or_bundled_capi_path(tmp_path, monkeypatch, bundled_name):
    from types import SimpleNamespace
    from my_video_manager.scene_index import check_directml_dll

    calls = []

    def fake_windll(name, **kwargs):
        calls.append((name, kwargs))
        return SimpleNamespace(DMLCreateDevice1=object())

    opened, bundled_path, sys32 = _setup_directml_boundary(
        monkeypatch, tmp_path / 'ort', windll=fake_windll, bundled_name=bundled_name,
    )
    expected_path = bundled_path.resolve() if bundled_path else sys32 / 'DirectML.dll'
    expected = [(str(expected_path), {})]

    assert check_directml_dll() == (True, '')
    assert calls == expected

    calls.clear()
    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    assert encoder.prepare_images('auto') == 'gpu'
    assert calls == expected
    assert opened == [('visual.onnx', GPU)]


def test_missing_system_directml_dll_never_loads_install_root_decoy(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from my_video_manager.scene_index import check_directml_dll

    meipass = tmp_path / 'meipass'
    meipass.mkdir()
    decoy = meipass / 'DirectML.dll'
    decoy.write_bytes(b'decoy')
    loaded = []

    def pyinstaller_like_windll(name, **kwargs):
        resolved = Path(name)
        if not resolved.is_file():
            fallback = meipass / resolved.name
            if fallback.is_file():
                resolved = fallback
        loaded.append(str(resolved))
        return SimpleNamespace(DMLCreateDevice1=object())

    opened, _, _ = _setup_directml_boundary(
        monkeypatch, tmp_path / 'ort', windll=pyinstaller_like_windll, system_dll_present=False,
    )
    ready, reason = check_directml_dll()
    assert ready is False and reason
    assert loaded == []
    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    assert encoder.prepare_images('auto') == 'cpu'
    assert opened == [('visual.onnx', CPU)]


def test_cpu_acceleration_and_text_encoder_never_probe_directml_dll(tmp_path, monkeypatch):
    from types import SimpleNamespace

    def forbid_windll(*args, **kwargs):
        pytest.fail(f'DirectML.dll을 확인하면 안 된다: {args}, {kwargs}')

    opened, _, _ = _setup_directml_boundary(monkeypatch, tmp_path / 'ort', windll=forbid_windll)
    directory = model_directory(tmp_path)
    (directory / 'textual.onnx').write_bytes((directory / 'visual.onnx').read_bytes())
    encoder = OnnxSceneEncoder(directory)
    monkeypatch.setattr(encoder, '_text_tokenizer', lambda: SimpleNamespace(encode=lambda text: SimpleNamespace(ids=[1])))

    assert encoder.prepare_images('cpu') == 'cpu'
    with pytest.raises(Exception):
        encoder.encode_text('바다')
    assert opened == [('visual.onnx', CPU), ('textual.onnx', CPU)]


def test_non_windows_directml_check_returns_false_and_falls_back_to_cpu(tmp_path, monkeypatch):
    from my_video_manager.scene_index import check_directml_dll

    opened, _, _ = _setup_directml_boundary(monkeypatch, tmp_path / 'ort', windll=None, platform='linux')
    ready, reason = check_directml_dll()
    assert ready is False and reason
    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    assert encoder.prepare_images('auto') == 'cpu'
    assert opened == [('visual.onnx', CPU)]


def test_vectors_from_the_real_gpu_match_the_cpu(tmp_path):
    """DirectML을 쓸 수 있는 Windows PC에서만 돈다. 실제 모델의 비교는 scripts/check_scene_model.py --compare-gpu."""
    directory = model_directory(tmp_path)
    gpu, cpu = OnnxSceneEncoder(directory), OnnxSceneEncoder(directory)
    if gpu.prepare_images('auto') != 'gpu':
        pytest.skip('DirectML을 쓸 수 있는 GPU가 없다')
    assert cpu.prepare_images('cpu') == 'cpu'
    pixels = colored(16)
    assert np.sum(gpu.encode_images(pixels) * cpu.encode_images(pixels), axis=1).min() >= 0.995


# --- 실제 모델로 두 장치를 견주는 검사 스크립트 ---

class Frames:
    def __init__(self, on_gpu=12):
        self.on_gpu = on_gpu

    def scene_frames(self, path, *, hardware, **kwargs):
        return enumerate(image.tobytes() for image in colored(self.on_gpu if hardware else 12))


class FallsBack(Frames):
    def scene_frames(self, path, *, hardware, **kwargs):
        if hardware:
            logging.getLogger('my_video_manager.adapters').warning('CPU로 다시 읽습니다: %s', 'device removed')
        return super().scene_frames(path, hardware=hardware, **kwargs)


def device_encoder(directory, *, gpu_vectors=lambda vectors: vectors, gpu_device='gpu'):
    class Encoder:
        def __init__(self, directory):
            self.device = 'cpu'

        def prepare_images(self, acceleration):
            self.device = gpu_device if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            angles = np.linspace(0, 1.5, len(pixels), dtype=np.float32)
            vectors = np.stack([np.cos(angles), np.sin(angles)], axis=1)
            return gpu_vectors(vectors) if self.device == 'gpu' else vectors

        def encode_text(self, text):
            return np.array([1, 0], dtype=np.float32)
    return Encoder


def test_gpu_comparison_passes_close_vectors_and_fails_far_vectors_or_a_missing_gpu(tmp_path, check_script, monkeypatch):
    def compare(media=Frames(), **kwargs):
        return check_script.compare_gpu(tmp_path, media, [Path('a.mp4')], encoder=device_encoder(tmp_path, **kwargs))

    result, problems = compare()
    assert problems == [] and result['videos'][0]['scenes'] == 12 and result['videos'][0]['min_cosine'] >= 0.9999
    _, problems = compare(gpu_vectors=lambda vectors: vectors[::-1])
    assert any('코사인 유사도' in problem for problem in problems) and any('1위' in problem for problem in problems)
    _, problems = compare(gpu_vectors=lambda vectors: vectors * np.nan)
    assert any('코사인 유사도' in problem for problem in problems)
    _, problems = compare(gpu_device='cpu')
    assert any('GPU(DirectML)' in problem for problem in problems)
    _, problems = compare(media=Frames(on_gpu=11))
    assert len(problems) == 1 and '시각이 다릅니다' in problems[0]
    result, problems = compare(media=FallsBack())
    assert len(problems) == 1 and 'GPU(D3D11VA)' in problems[0]
    assert 'device removed' in result['videos'][0]['decode_fallback']
    monkeypatch.setattr(check_script, 'gpu_decodes', lambda media, path: False)
    _, problems = compare()
    assert len(problems) == 1 and 'GPU(D3D11VA)' in problems[0]


def test_gpu_ranking_may_differ_only_between_scenes_with_the_same_score(check_script):
    cpu = {1: (np.array([0.0, 20.0, 40.0, 60.0]), np.array([0.30, 0.2001, 0.2, 0.1], dtype=np.float32))}

    def matches(*seconds_list):
        return tuple(SceneMatch(1, seconds, 0.2, 'a.mp4') for seconds in seconds_list)

    assert check_script.rank_problem(cpu, matches(0.0, 40.0, 20.0), names={1: 'a.mp4'}) is None
    assert '2위' in check_script.rank_problem(cpu, matches(0.0, 60.0, 20.0), names={1: 'a.mp4'})
    for high, low in ((0.300, 0.296), (0.3000, 0.2992)):
        non_tie = {1: (np.array([0.0, 20.0]), np.array([high, low], dtype=np.float32))}
        assert '1위' in check_script.rank_problem(non_tie, matches(20.0, 0.0), names={1: 'a.mp4'})
        assert '2위' in check_script.rank_problem(non_tie, matches(0.0), names={1: 'a.mp4'})


# --- 같은 ONNX Runtime을 쓰는 받아쓰기의 음성 구간 찾기 ---

def spoken(seconds, rate=16000):
    """사람 목소리와 닮은 합성음: 흔들리는 기본음의 배음을 모음 네 개의 포먼트로 번갈아 거른다."""
    t = np.arange(int(rate * seconds)) / rate
    pitch = 120 + 20 * np.sin(2 * np.pi * 3 * t)
    phase = 2 * np.pi * np.cumsum(pitch) / rate
    formants = np.array([[700, 1200, 2500], [300, 2300, 3000], [500, 900, 2400], [400, 2000, 2600]])[(t * 5).astype(int) % 4]
    sound = sum(sum(1 / (1 + ((h * pitch - formants[:, k]) / (90 + 40 * k)) ** 2) for k in range(3)) * np.sin(h * phase)
                for h in range(1, 33)) * (0.5 + 0.5 * np.sin(2 * np.pi * 5 * t - 1.5))
    return (sound / np.abs(sound).max() * 0.5).astype(np.float32)


EXPECTED_SPEECH_PROBABILITIES = [0.5243, 0.8492, 0.9409, 0.9663, 0.9851, 0.979, 0.989, 0.987, 0.1692]


def test_silero_vad_still_finds_speech_with_the_installed_onnxruntime():
    from faster_whisper.vad import VadOptions, get_speech_timestamps, get_vad_model
    from my_video_manager.transcription import VAD_PARAMETERS

    silence = np.zeros(16000, dtype=np.float32)
    audio = np.concatenate([silence, spoken(2.0), silence])
    assert get_vad_model().session.get_providers() == ['CPUExecutionProvider']
    segment, = get_speech_timestamps(audio, VadOptions(**VAD_PARAMETERS))
    assert 0.4 <= segment['start'] / 16000 <= 1.3 and 2.8 <= segment['end'] / 16000 <= 4.0
    assert get_speech_timestamps(silence, VadOptions(**VAD_PARAMETERS)) == []
    # onnxruntime 1.23.2 CPU 빌드(Linux)로 잰 확률. 런타임을 바꿔도 같은 모델은 같은 값을 내야 한다.
    probabilities = get_vad_model()(np.pad(audio, (0, -len(audio) % 512))).ravel()
    assert np.allclose(probabilities[32:100:8], EXPECTED_SPEECH_PROBABILITIES, atol=0.01)

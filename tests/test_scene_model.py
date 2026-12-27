from functools import partial
import json
import math
from pathlib import Path
import shutil
import sys
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from my_video_manager import scene_index
from my_video_manager.cuda_runtime import PreparationError
from my_video_manager.scene_index import (
    SCENE_FRAME_SIZE, SCENE_MIN_SCORE, SCENE_RESULT_LIMIT, SCENE_RESULTS_PER_VIDEO, SCENE_SAMPLE_SECONDS,
    OnnxSceneEncoder, SceneGpuError, SceneIndex, SceneMatch, SceneModelError, SceneSource, SceneStore, SceneVideo,
    model_ready, prepare_model,
)
from scene_models import image_model
from test_scene_index import FakeAdapter, FakeEncoder, FakeMedia, assets_for, finished, make_index, wait_until


def colored(count):
    pixels = np.zeros((count, SCENE_FRAME_SIZE, SCENE_FRAME_SIZE, 3), dtype=np.uint8)
    for index in range(count):
        pixels[index] = (10 * index, 255 - 10 * index, 60)
    return pixels


def model_directory(tmp_path, **kwargs):
    directory = tmp_path / 'model'
    directory.mkdir()
    (directory / 'visual.onnx').write_bytes(image_model(**kwargs))
    return directory


def test_fixed_batch_image_model_encodes_many_frames_one_at_a_time(tmp_path):
    encoder = OnnxSceneEncoder(model_directory(tmp_path))
    pixels = colored(16)
    vectors = encoder.encode_images(pixels)
    assert vectors.shape == (16, 3) and vectors.dtype == np.float32
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0)
    for index in (0, 7, 15):
        assert np.allclose(vectors[index], encoder.encode_images(pixels[index:index + 1])[0])
    assert not np.allclose(vectors[0], vectors[15])


def test_index_saves_every_scene_of_a_video_longer_than_one_batch_with_the_fixed_batch_model(tmp_path):
    directory = model_directory(tmp_path)
    media = FakeMedia({'a.mp4': list(range(20))})
    index = SceneIndex(tmp_path, media, lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 40.0, 'a'), lambda: False,
                       encoder=OnnxSceneEncoder(directory), ready=lambda directory: True)
    index.request([1])
    assert finished(index)
    times, matrix = index.store().vectors('v1:a')
    assert times.tolist() == [2.0 * i for i in range(20)] and matrix.shape == (20, 3)
    assert index.store().progress('v1:a') == (40.0, True)
    index.shutdown()


def test_image_model_that_returns_another_number_of_rows_is_rejected(tmp_path):
    encoder = OnnxSceneEncoder(model_directory(tmp_path, rows=2))
    with pytest.raises(RuntimeError, match='출력'):
        encoder.encode_images(colored(1))


def test_index_does_not_save_vectors_that_do_not_match_the_frames(tmp_path):
    class ExtraRow(FakeEncoder):
        def encode_images(self, pixels):
            return np.ones((len(pixels) + 1, 8), dtype=np.float32)

    media = FakeMedia({'a.mp4': [1, 1, 1]})
    index = make_index(tmp_path, media, encoder=ExtraRow(), sources={1: ('a.mp4', 6.0)})
    index.request([1])
    assert finished(index)
    assert index.store().vectors('v1:1:a.mp4') is None and index.store().progress('v1:1:a.mp4') == (0.0, False)
    index.shutdown()


@pytest.mark.parametrize('content', ['[]', '"ready"', '3', 'null', '{"assets": 1}', '{'])
def test_model_ready_is_false_for_a_ready_file_of_another_shape(tmp_path, content):
    payloads = {'visual.onnx': b'v' * 30}
    assets = assets_for(payloads)
    (tmp_path / 'visual.onnx').write_bytes(payloads['visual.onnx'])
    (tmp_path / 'ready.json').write_text(content, encoding='utf-8')
    assert model_ready(tmp_path, assets) is False


def test_unreadable_scene_record_is_not_ready(tmp_path, deeply_nested_json):
    (tmp_path / 'ready.json').write_text(deeply_nested_json)
    assert not model_ready(tmp_path)


def test_model_ready_is_false_when_a_file_cannot_be_read(tmp_path, monkeypatch):
    payloads = {'visual.onnx': b'v' * 30}
    assets = assets_for(payloads)
    prepare_model(tmp_path / 'model', Event(), lambda fraction: None, assets=assets, adapter=FakeAdapter(payloads))
    assert model_ready(tmp_path / 'model', assets)
    (tmp_path / 'model' / 'visual.onnx').unlink()
    monkeypatch.setattr(Path, 'is_file', lambda self: True)
    assert model_ready(tmp_path / 'model', assets) is False


def real_model_index(tmp_path, media, payloads, adapter, fingerprint='v1:a', **kwargs):
    assets = assets_for(payloads)
    return SceneIndex(tmp_path, media, lambda video_id: SceneSource(Path('a.mp4'), fingerprint, 6.0, 'a'),
                      lambda: False, prepare=partial(prepare_model, assets=assets, adapter=adapter),
                      ready=partial(model_ready, assets=assets),
                      damaged=partial(scene_index.discard_damaged_model, assets=assets), **kwargs)


class CountingAdapter(FakeAdapter):
    def __init__(self, payloads):
        super().__init__(payloads)
        self.downloads = []

    def download(self, asset, target, cancellation, progress):
        self.downloads.append(asset.name)
        super().download(asset, target, cancellation, progress)


def test_damaged_image_model_is_noticed_on_load_and_downloaded_again(tmp_path):
    payloads = {'visual.onnx': image_model()}
    adapter = CountingAdapter(payloads)
    index = real_model_index(tmp_path, FakeMedia({'a.mp4': [1, 2, 3]}), payloads, adapter)
    index.request([1])
    assert finished(index) and index.store().progress('v1:a') == (6.0, True)
    index.shutdown()

    (index.model_directory / 'visual.onnx').write_bytes(b'x' * len(payloads['visual.onnx']))
    again = real_model_index(tmp_path, FakeMedia({'a.mp4': [1, 2, 3]}), payloads, adapter, fingerprint='v1:b')
    assert again.model_ready
    again.request([1])
    assert finished(again)
    assert not again.model_ready and again.store().progress('v1:b') == (0.0, False)
    assert adapter.downloads == ['visual.onnx']
    again.request([1])
    assert finished(again)
    assert adapter.downloads == ['visual.onnx'] * 2 and again.store().progress('v1:b') == (6.0, True)
    again.shutdown()


def test_damaged_text_model_is_reported_and_marked_for_download(tmp_path):
    payloads = {'visual.onnx': image_model(), 'textual.onnx': b'not a model', 'tokenizer.json': b'{}'}
    adapter = CountingAdapter(payloads)
    index = real_model_index(tmp_path, FakeMedia({}), payloads, adapter)
    prepare_model(index.model_directory, Event(), lambda fraction: None, assets=assets_for(payloads), adapter=adapter)
    (index.model_directory / 'textual.onnx').write_bytes(b'damaged....')
    assert index.model_ready
    with pytest.raises(RuntimeError):
        index.prepare_query()
    assert not index.model_ready and not index.query_ready
    index.shutdown()


def test_search_that_found_the_text_model_damaged_says_the_model_is_not_ready(tmp_path):
    payloads = {'visual.onnx': image_model(), 'textual.onnx': b'not a model', 'tokenizer.json': b'{}'}
    adapter = CountingAdapter(payloads)
    index = real_model_index(tmp_path, FakeMedia({}), payloads, adapter, library=lambda: [SceneVideo(1, 'v1:a')])
    prepare_model(index.model_directory, Event(), lambda fraction: None, assets=assets_for(payloads), adapter=adapter)
    (index.model_directory / 'textual.onnx').write_bytes(b'damaged....')
    index.store().append('v1:a', [0.0], np.eye(1, 4), sampled_until=2.0)
    index.search('바다')
    assert wait_until(lambda: index.search_state().query == '바다' and not index.search_state().searching)
    state = index.search_state()
    assert '손상' in state.error and not index.model_ready
    assert state.model_ready is False
    index.shutdown()


@pytest.fixture
def check_script(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    import check_scene_model
    monkeypatch.setattr(check_scene_model, 'gpu_decodes', lambda media, path: True)
    return check_scene_model


class NoNetwork(FakeAdapter):
    def __init__(self):
        super().__init__({})

    def download(self, asset, target, cancellation, progress):
        raise PreparationError('network', asset.name)


def someone_elses_partial_folder(parent):
    neighbour = parent / 'test.partial' / 'unrelated.txt'
    neighbour.parent.mkdir(parents=True)
    neighbour.write_text('남의 파일', encoding='utf-8')
    return neighbour


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg 없음')
def test_check_script_that_cannot_download_leaves_the_neighbouring_partial_folder_alone(
        tmp_path, monkeypatch, capsys, check_script):
    neighbour = someone_elses_partial_folder(tmp_path / 'models')
    monkeypatch.setattr(scene_index, 'RuntimeDownloadAdapter', NoNetwork)
    monkeypatch.setattr(sys, 'argv', ['check_scene_model.py', '--model-directory', str(tmp_path / 'models' / 'test')])
    assert check_script.main() == 1
    assert neighbour.read_text(encoding='utf-8') == '남의 파일'
    assert [path.name for path in (tmp_path / 'models').iterdir()] == ['test.partial']
    result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert not result['ok'] and any('인터넷' in problem for problem in result['problems'])


def test_check_script_downloads_inside_a_folder_of_its_own_and_moves_only_the_finished_model(tmp_path, check_script):
    payloads = {'visual.onnx': b'v' * 30, 'textual.onnx': b't' * 10}
    assets = assets_for(payloads)
    neighbour = someone_elses_partial_folder(tmp_path)
    target = tmp_path / 'test'
    target.mkdir()
    check_script.download_model(target, Event(), lambda fraction: None,
                                prepare=partial(prepare_model, assets=assets, adapter=FakeAdapter(payloads)))
    assert model_ready(target, assets) and neighbour.read_text(encoding='utf-8') == '남의 파일'
    assert sorted(path.name for path in tmp_path.iterdir()) == ['test', 'test.partial']


def test_check_script_moves_the_model_into_an_empty_folder_that_was_already_there_and_the_ready_mark_last(
        tmp_path, monkeypatch, check_script):
    payloads = {'visual.onnx': b'v' * 30, 'textual.onnx': b't' * 10}
    assets = assets_for(payloads)
    target = tmp_path / 'test'
    target.mkdir()
    folder = target.stat().st_ino
    arrived, rename = [], Path.rename

    def recorded(self, destination):
        if Path(destination).parent == target:
            arrived.append(Path(destination).name)
        return rename(self, destination)

    monkeypatch.setattr(Path, 'rename', recorded)
    check_script.download_model(target, Event(), lambda fraction: None,
                                prepare=partial(prepare_model, assets=assets, adapter=FakeAdapter(payloads)))
    assert model_ready(target, assets) and target.stat().st_ino == folder
    assert sorted(arrived[:-1]) == ['textual.onnx', 'visual.onnx'] and arrived[-1] == 'ready.json'
    assert [path.name for path in tmp_path.iterdir()] == ['test']


def test_check_script_that_cannot_finish_moving_takes_back_only_the_files_it_moved(tmp_path, check_script):
    payloads = {'visual.onnx': b'v' * 30, 'textual.onnx': b't' * 10}
    assets = assets_for(payloads)
    target = tmp_path / 'test'
    target.mkdir()
    folder = target.stat().st_ino

    def prepare_while_someone_else_writes_into_the_folder(directory, cancellation, progress):
        prepare_model(directory, cancellation, progress, assets=assets, adapter=FakeAdapter(payloads))
        (target / 'visual.onnx').write_text('남의 파일', encoding='utf-8')

    with pytest.raises(PreparationError) as raised:
        check_script.download_model(target, Event(), lambda fraction: None,
                                    prepare=prepare_while_someone_else_writes_into_the_folder)
    assert raised.value.kind == 'storage' and target.stat().st_ino == folder
    assert [path.name for path in target.iterdir()] == ['visual.onnx']
    assert (target / 'visual.onnx').read_text(encoding='utf-8') == '남의 파일'
    assert [path.name for path in tmp_path.iterdir()] == ['test']


def test_check_script_that_cannot_take_back_one_moved_file_takes_back_the_rest_and_names_the_one_left(
        tmp_path, monkeypatch, caplog, check_script):
    payloads = {'visual.onnx': b'v' * 30, 'textual.onnx': b't' * 10, 'tokenizer.json': b'k' * 5}
    assets = assets_for(payloads)
    target = tmp_path / 'test'
    target.mkdir()
    unlink = Path.unlink

    def held_open_by_someone_else(self, missing_ok=False):
        if self == target / 'tokenizer.json':
            raise PermissionError(13, '다른 프로세스가 쓰고 있습니다', str(self))
        return unlink(self, missing_ok=missing_ok)

    def prepare_while_someone_else_writes_into_the_folder(directory, cancellation, progress):
        prepare_model(directory, cancellation, progress, assets=assets, adapter=FakeAdapter(payloads))
        (target / 'visual.onnx').write_text('남의 파일', encoding='utf-8')

    with monkeypatch.context() as held, pytest.raises(PreparationError) as raised:
        held.setattr(Path, 'unlink', held_open_by_someone_else)
        check_script.download_model(target, Event(), lambda fraction: None,
                                    prepare=prepare_while_someone_else_writes_into_the_folder)
    assert sorted(path.name for path in target.iterdir()) == ['tokenizer.json', 'visual.onnx'], \
        '거두지 못한 파일 하나 때문에 거둘 수 있던 파일까지 남았다'
    assert (target / 'visual.onnx').read_text(encoding='utf-8') == '남의 파일'
    assert raised.value.kind == 'storage' and isinstance(raised.value.__cause__, FileExistsError)
    assert str(target / 'tokenizer.json') in caplog.text and 'textual.onnx' not in caplog.text
    assert [path.name for path in tmp_path.iterdir()] == ['test']


def test_check_script_fails_a_query_whose_search_result_is_empty_or_starts_outside_the_expected_span(check_script):
    query = check_script.Query('en', 'a solid red screen', 'colors.mp4', 0.0, 18.0)

    def match(title, seconds):
        return SceneMatch(1, seconds, 0.2, title)

    assert check_script.search_problem(query, ())
    assert check_script.search_problem(query, (match('colors.mp4', 20.0), match('colors.mp4', 4.0)))
    assert check_script.search_problem(query, (match('pattern.mp4', 4.0),))
    assert check_script.search_problem(query, (match('colors.mp4', 4.0), match('pattern.mp4', 30.0))) is None


def test_intact_model_that_cannot_be_loaded_is_not_downloaded_again(tmp_path):
    payloads = {'visual.onnx': b'never a model, but the published bytes'}
    adapter = CountingAdapter(payloads)
    index = real_model_index(tmp_path, FakeMedia({'a.mp4': [1]}), payloads, adapter)
    index.request([1])
    assert finished(index)
    assert index.model_ready and adapter.downloads == ['visual.onnx']
    assert index.store().progress('v1:a') == (0.0, False)
    index.shutdown()


def test_worker_that_fails_outside_a_video_does_not_block_later_requests(tmp_path):
    attempts = []
    ready = {'value': False}

    def prepare(directory, cancellation, progress):
        attempts.append(True)
        if len(attempts) == 1:
            raise OSError('boom')
        ready['value'] = True

    media = FakeMedia({'a.mp4': [1, 1]})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 4.0)}, prepare=prepare,
                       ready=lambda directory: ready['value'])
    index.request([1])
    assert finished(index)
    status = index.status()
    assert status.phase == 'error' and 'boom' in status.message and status.queued == 0
    index.request([1])
    assert finished(index) and index.store().progress('v1:1:a.mp4') == (4.0, True)
    index.shutdown()


def test_ready_check_that_fails_does_not_leave_the_worker_stuck(tmp_path):
    calls = []

    def ready(directory):
        calls.append(True)
        if len(calls) == 1:
            raise PermissionError('denied')
        return True

    media = FakeMedia({'a.mp4': [1, 1]})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 4.0)}, ready=ready)
    index.request([1])
    assert finished(index) and index.status().phase == 'error'
    index.request([1])
    assert finished(index) and index.store().progress('v1:1:a.mp4') == (4.0, True)
    index.shutdown()


def test_ready_json_lists_the_pinned_files(tmp_path):
    payloads = {'visual.onnx': b'v' * 30}
    assets = assets_for(payloads)
    prepare_model(tmp_path / 'model', Event(), lambda fraction: None, assets=assets, adapter=FakeAdapter(payloads))
    ready = json.loads((tmp_path / 'model' / 'ready.json').read_text(encoding='utf-8'))
    assert ready == {'assets': [{'name': 'visual.onnx', 'sha256': assets[0].sha256, 'size': 30}]}


def blocked_download(kind):
    entered, release, calls, ready = Event(), Event(), [], {'value': False}

    def prepare(directory, cancellation, progress):
        calls.append(True)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
            raise PreparationError(kind, 'late')
        ready['value'] = True

    return prepare, (lambda directory: ready['value']), entered, release, calls


@pytest.mark.parametrize('kind', ['cancelled', 'network', 'hash_mismatch'])
def test_request_made_right_after_stopping_the_download_is_kept(tmp_path, kind):
    prepare, ready, entered, release, calls = blocked_download(kind)
    media = FakeMedia({'a.mp4': [1, 1], 'b.mp4': [2, 2]})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 4.0), 2: ('b.mp4', 4.0)}, prepare=prepare, ready=ready)
    index.request([1, 2])
    assert entered.wait(5)
    index.stop()
    index.request([2])
    assert index.status().queued == 1 and index.status().running
    release.set()
    assert finished(index)
    status = index.status()
    assert (status.phase, status.message, len(calls)) == ('idle', '', 2)
    assert index.store().progress('v1:2:b.mp4') == (4.0, True)
    assert index.store().progress('v1:1:a.mp4') == (0.0, False)
    index.shutdown()


def test_stopped_download_without_a_new_request_ends_idle(tmp_path):
    prepare, ready, entered, release, calls = blocked_download('cancelled')
    media = FakeMedia({'a.mp4': [1, 1]})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 4.0)}, prepare=prepare, ready=ready)
    index.request([1])
    assert entered.wait(5)
    index.stop()
    release.set()
    assert finished(index)
    assert index.status().phase == 'idle' and len(calls) == 1 and media.seen == []
    index.shutdown()


def test_failed_download_clears_only_the_requests_that_were_waiting_for_it(tmp_path):
    prepare, ready, entered, release, calls = blocked_download('network')
    media = FakeMedia({'a.mp4': [1, 1], 'b.mp4': [2, 2]})
    index = make_index(tmp_path, media, sources={1: ('a.mp4', 4.0), 2: ('b.mp4', 4.0)}, prepare=prepare, ready=ready)
    index.request([1, 2])
    assert entered.wait(5)
    release.set()
    assert finished(index)
    status = index.status()
    assert status.phase == 'error' and '인터넷 연결' in status.message and status.queued == 0 and media.seen == []
    index.request([2])
    assert finished(index) and index.status().phase == 'idle'
    assert index.store().progress('v1:2:b.mp4') == (4.0, True)
    index.shutdown()


class HalfDownload(FakeAdapter):
    def __init__(self, payloads, error):
        super().__init__(payloads)
        self.error = error

    def download(self, asset, target, cancellation, progress):
        if asset.name == 'textual.onnx':
            target.write_bytes(self.payloads[asset.name][:3])
            raise self.error
        super().download(asset, target, cancellation, progress)


@pytest.mark.parametrize('error', [PreparationError('cancelled'), PreparationError('network', 'cut'),
                                   PreparationError('disk_full', 'full'), OSError('disk gone')])
def test_prepare_model_leaves_no_partial_files_after_a_failure_or_a_stop(tmp_path, error):
    payloads = {'visual.onnx': b'v' * 30, 'textual.onnx': b't' * 10}
    target = tmp_path / 'runtime' / 'scene-model'
    with pytest.raises(PreparationError) as raised:
        prepare_model(target, Event(), lambda fraction: None, assets=assets_for(payloads),
                      adapter=HalfDownload(payloads, error))
    assert raised.value.kind == (error.kind if isinstance(error, PreparationError) else 'storage')
    assert list((tmp_path / 'runtime').iterdir()) == []


def test_prepare_model_leaves_no_partial_files_when_the_hash_does_not_match(tmp_path):
    payloads = {'visual.onnx': b'v' * 30, 'textual.onnx': b't' * 10}
    target = tmp_path / 'runtime' / 'scene-model'
    with pytest.raises(PreparationError):
        prepare_model(target, Event(), lambda fraction: None, assets=assets_for(payloads),
                      adapter=FakeAdapter(payloads, corrupt='textual.onnx'))
    assert list((tmp_path / 'runtime').iterdir()) == []


def test_prepare_model_never_cleans_another_runtime(tmp_path, make_directory_link):
    other = tmp_path / 'external'
    stage = other / 'scene-model.partial'
    stage.mkdir(parents=True)
    note = stage / 'other.txt'
    note.write_bytes(b'keep')
    make_directory_link(tmp_path / 'runtime', other)
    target = tmp_path / 'runtime' / 'scene-model'
    payloads = {'visual.onnx': b'v' * 30}
    with pytest.raises(PreparationError) as error:
        prepare_model(target, Event(), lambda fraction: None, assets=assets_for(payloads),
                      adapter=FakeAdapter(payloads))
    assert error.value.kind == 'storage'
    assert note.read_bytes() == b'keep' and not target.exists()


@pytest.mark.parametrize('parent', ['runtime', 'runtime/scene-model'])
def test_damaged_model_does_not_drop_an_external_marker(tmp_path, make_directory_link, parent):
    other, link = tmp_path / 'elsewhere', tmp_path / parent
    other.mkdir()
    link.parent.mkdir(parents=True, exist_ok=True)
    make_directory_link(link, other)
    directory = tmp_path / 'runtime' / 'scene-model'
    directory.mkdir(exist_ok=True)
    marker = directory / 'ready.json'
    marker.write_bytes(b'keep')
    payloads = {'visual.onnx': b'v' * 30}
    assert not scene_index.discard_damaged_model(directory, assets_for(payloads), adapter=FakeAdapter(payloads))
    assert marker.read_bytes() == b'keep'


def test_prepare_model_replaces_leftovers_of_an_interrupted_download(tmp_path):
    payloads = {'visual.onnx': b'v' * 30}
    assets = assets_for(payloads)
    target = tmp_path / 'runtime' / 'scene-model'
    stage = target.with_name('scene-model.partial')
    stage.mkdir(parents=True)
    (stage / 'visual.onnx.part').write_bytes(b'old half')
    prepare_model(target, Event(), lambda fraction: None, assets=assets, adapter=FakeAdapter(payloads))
    assert model_ready(target, assets) and [path.name for path in (tmp_path / 'runtime').iterdir()] == ['scene-model']


def _compare_gpu_with_scores(tmp_path, check_script, specs):
    ordered = list(specs.items())
    by_name = {name: (video_index, scenes) for video_index, (name, scenes) in enumerate(ordered)}
    frame_size = SCENE_FRAME_SIZE * SCENE_FRAME_SIZE * 3

    class ScoredMedia:
        def scene_frames(self, path, *, start, interval, size, cancellation, hardware=False):
            video_index, scenes = by_name[path.name]
            for scene_index, (seconds, _, _) in enumerate(scenes):
                if seconds < start:
                    continue
                header = bytes([video_index >> 8, video_index & 0xFF, scene_index >> 8, scene_index & 0xFF])
                yield seconds, header + b'\x00' * (frame_size - 4)

    class ScoredEncoder:
        def __init__(self, directory):
            self.device = 'cpu'

        def prepare_images(self, acceleration):
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            rows = []
            for image in pixels:
                video_index = (int(image[0, 0, 0]) << 8) | int(image[0, 0, 1])
                scene_index = (int(image[0, 0, 2]) << 8) | int(image[0, 1, 0])
                _, cpu_score, gpu_score = ordered[video_index][1][scene_index]
                score = gpu_score if self.device == 'gpu' else cpu_score
                rows.append((score, math.sqrt(max(0.0, 1.0 - score * score))))
            return np.asarray(rows, dtype=np.float32)

        def encode_text(self, text):
            return np.array([1.0, 0.0], dtype=np.float32)

        def release_images(self):
            pass

    paths = [tmp_path / name for name in specs]
    return check_script.compare_gpu(tmp_path, ScoredMedia(), paths, encoder=ScoredEncoder)


def _non_cosine_problems(problems):
    return [problem for problem in problems if '코사인 유사도' not in problem]


def test_compare_gpu_rejects_non_tie_rank_swap_within_and_across_videos(tmp_path, check_script):
    for high, low in ((0.300, 0.296), (0.3000, 0.2992)):
        _, same_video = _compare_gpu_with_scores(tmp_path, check_script, {
            'a.mp4': [(0.0, high, low), (20.0, low, high)],
        })
        assert _non_cosine_problems(same_video) and not any('코사인 유사도' in p for p in same_video)

        _, across_videos = _compare_gpu_with_scores(tmp_path, check_script, {
            'a.mp4': [(0.0, high, low)],
            'b.mp4': [(0.0, low, high)],
        })
        assert _non_cosine_problems(across_videos) and not any('코사인 유사도' in p for p in across_videos)


def test_compare_gpu_allows_true_tie_and_valid_spacing_cascade_but_rejects_skipping_better_candidate(
        tmp_path, check_script):
    result, same_video_tie = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.1000, 0.0999), (2.0, 0.0999, 0.1000), (20.0, 0.0900, 0.0900), (22.0, 0.0900, 0.0900)],
    })
    assert same_video_tie == [] and result['score_tie'] == 0.0002

    _, across_video_tie = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.1000, 0.0999)],
        'b.mp4': [(0.0, 0.0999, 0.1000)],
    })
    assert across_video_tie == []

    _, valid_cascade = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.1000, 0.0999), (2.0, 0.0999, 0.1000), (20.0, 0.0950, 0.0950), (22.0, 0.0900, 0.0900)],
    })
    assert valid_cascade == []

    _, invalid_cascade = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [
            (0.0, 0.1000, 0.0999),
            (2.0, 0.0999, 0.1000),
            (20.0, 0.0950, 0.0950),
            (22.0, 0.0900, 0.0940),
            (42.0, 0.0940, 0.0900),
        ],
    })
    assert _non_cosine_problems(invalid_cascade) and not any('코사인 유사도' in p for p in invalid_cascade)


def test_compare_gpu_checks_min_score_boundary_and_result_count_differences(tmp_path, check_script):
    _, cpu_only_near_boundary = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.30, 0.30), (20.0, SCENE_MIN_SCORE + 0.00005, SCENE_MIN_SCORE - 0.00005)],
    })
    assert cpu_only_near_boundary == []

    _, gpu_only_near_boundary = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.30, 0.30), (20.0, SCENE_MIN_SCORE - 0.00005, SCENE_MIN_SCORE + 0.00005)],
    })
    assert gpu_only_near_boundary == []

    _, cpu_only_far = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.30, 0.30), (20.0, SCENE_MIN_SCORE + 0.004, SCENE_MIN_SCORE - 0.004)],
    })
    assert _non_cosine_problems(cpu_only_far) and not any('코사인 유사도' in p for p in cpu_only_far)

    _, gpu_only_far = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.30, 0.30), (20.0, SCENE_MIN_SCORE - 0.004, SCENE_MIN_SCORE + 0.004)],
    })
    assert _non_cosine_problems(gpu_only_far) and not any('코사인 유사도' in p for p in gpu_only_far)

    _, single_cpu_only = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, SCENE_MIN_SCORE + 0.004, SCENE_MIN_SCORE - 0.004)],
    })
    assert _non_cosine_problems(single_cpu_only) and not any('코사인 유사도' in p for p in single_cpu_only)

    _, single_gpu_only = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, SCENE_MIN_SCORE - 0.004, SCENE_MIN_SCORE + 0.004)],
    })
    assert _non_cosine_problems(single_gpu_only) and not any('코사인 유사도' in p for p in single_gpu_only)


def test_compare_gpu_follows_real_search_spacing_per_video_limit_combined_limit_and_store(
        tmp_path, monkeypatch, check_script):
    _, spacing_ignored = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.40, 0.40), (2.0, 0.25, 0.20), (4.0, 0.20, 0.25)],
    })
    assert spacing_ignored == []

    _, per_video_limit_ignored = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [
            (0.0, 0.50, 0.50),
            (20.0, 0.45, 0.45),
            (40.0, 0.40, 0.40),
            (60.0, 0.25, 0.20),
            (80.0, 0.20, 0.25),
        ],
    })
    assert SCENE_RESULTS_PER_VIDEO == 3 and per_video_limit_ignored == []

    top_29 = {f'v{i:02d}.mp4': [(0.0, 0.50 - 0.005 * i, 0.50 - 0.005 * i)] for i in range(1, SCENE_RESULT_LIMIT)}
    _, rank_30_swapped = _compare_gpu_with_scores(tmp_path, check_script, {
        **top_29,
        'v30.mp4': [(0.0, 0.25, 0.20)],
        'v31.mp4': [(0.0, 0.20, 0.25)],
    })
    assert _non_cosine_problems(rank_30_swapped) and not any('코사인 유사도' in p for p in rank_30_swapped)

    top_30 = {f'v{i:02d}.mp4': [(0.0, 0.50 - 0.005 * i, 0.50 - 0.005 * i)] for i in range(1, SCENE_RESULT_LIMIT + 1)}
    _, rank_31_32_swapped = _compare_gpu_with_scores(tmp_path, check_script, {
        **top_30,
        'v31.mp4': [(0.0, 0.25, 0.20)],
        'v32.mp4': [(0.0, 0.20, 0.25)],
    })
    assert rank_31_32_swapped == []

    appended_stores, stored_dtypes, find_calls = set(), set(), []
    real_append, real_find = SceneStore.append, SceneIndex.find

    def tracked_append(self, fingerprint, times, vectors, sampled_until):
        real_append(self, fingerprint, times, vectors, sampled_until)
        appended_stores.add(self._path)
        stored = self.vectors(fingerprint)
        assert stored is not None
        stored_dtypes.add(stored[1].dtype)

    def tracked_find(self, query, videos):
        find_calls.append((self._store_path, query))
        return real_find(self, query, videos)

    monkeypatch.setattr(SceneStore, 'append', tracked_append)
    monkeypatch.setattr(SceneIndex, 'find', tracked_find)
    _, problems = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.30, 0.30)],
        'b.mp4': [(0.0, 0.20, 0.20)],
    })
    assert problems == []
    assert len(appended_stores) == 2 and stored_dtypes == {np.dtype(np.float16)}
    assert len({path for path, _ in find_calls}) == 2
    assert len(find_calls) >= 2 * len(check_script.QUERIES)

class FakeCheckMedia:
    ffmpeg = 'ffmpeg'

    def __init__(self):
        self.kinds = {
            'colors.mp4': [1] * 10 + [2] * 10,
            'pattern.mp4': [3] * 18,
        }

    def read(self, path):
        return SimpleNamespace(duration=len(self.kinds[path.name]) * SCENE_SAMPLE_SECONDS)

    def scene_frames(self, path, *, start, interval, size, cancellation, hardware=False):
        kinds = self.kinds[path.name]
        frame_bytes = size * size * 3
        index = round(start / interval)
        while index < len(kinds):
            if cancellation.is_set():
                return
            yield index * interval, bytes([kinds[index]]) * frame_bytes
            index += 1


def _fake_check_vectors(pixels):
    vectors = np.zeros((len(pixels), 3), dtype=np.float32)
    for row, image in enumerate(pixels):
        kind = int(image[0, 0, 0])
        vectors[row, (kind - 1) % 3] = 1.0
    return vectors


def _fake_check_text(text):
    if '빨간' in text or 'red' in text:
        return np.array([1.0, 0.0, 0.0], dtype=np.float32)
    return np.array([0.0, 1.0, 0.0], dtype=np.float32)


def _patch_check_environment(monkeypatch, check_script, encoder_cls):
    real_compare_gpu = check_script.compare_gpu
    monkeypatch.setattr(check_script, 'model_ready', lambda directory: True)
    monkeypatch.setattr(check_script, 'model_input', lambda directory, name: {
        'name': 'input', 'type': 'tensor(float)', 'shape': [1, 3, SCENE_FRAME_SIZE, SCENE_FRAME_SIZE], 'output_shape': [1, 3],
    })
    monkeypatch.setattr(check_script, 'make_video', lambda ffmpeg, path, inputs: path.write_bytes(b'fake'))
    monkeypatch.setattr(check_script, 'FFmpegMediaReader', FakeCheckMedia)
    monkeypatch.setattr(check_script, 'OnnxSceneEncoder', encoder_cls)
    monkeypatch.setattr(
        check_script, 'compare_gpu',
        lambda directory, media, paths, **kwargs: real_compare_gpu(
            directory, media, paths, encoder=kwargs.get('encoder', encoder_cls),
        ),
    )


def test_check_does_not_reopen_model_or_report_gpu_when_gpu_indexing_failed(tmp_path, monkeypatch, check_script):
    events = []

    class FailingGpuEncoder:
        def __init__(self, directory):
            pass

        def prepare_images(self, acceleration):
            events.append(('prepare', acceleration))
            return 'gpu' if acceleration == 'auto' else 'cpu'

        def encode_images(self, pixels):
            events.append(('encode', len(pixels)))
            raise SceneModelError('GPU로 색인하지 못했습니다.')

        def encode_text(self, text):
            return _fake_check_text(text)

        def release_images(self):
            events.append(('release', None))

    _patch_check_environment(monkeypatch, check_script, FailingGpuEncoder)
    result = check_script.check(tmp_path / 'model', tmp_path / 'data')

    assert not result['ok']
    assert result['device'] != 'gpu'
    assert result.get('devices') == []
    prepare_calls = [event for event in events if event[0] == 'prepare']
    assert len(prepare_calls) == len(check_script.VIDEOS), '결과를 적으려고 prepare_images를 다시 부르면 안 된다'


def test_check_records_device_transition_and_fails_compare_gpu_when_indexing_fell_back_to_cpu(
        tmp_path, monkeypatch, check_script):
    def run_check(data_name, *, compare, indexing_devices):
        instances = []

        class SwitchingEncoder:
            def __init__(self, directory):
                self.index = len(instances)
                self.prepare_calls = 0
                instances.append(self)

            def prepare_images(self, acceleration):
                self.prepare_calls += 1
                if acceleration == 'cpu':
                    return 'cpu'
                if self.index == 0 and self.prepare_calls <= len(indexing_devices):
                    return indexing_devices[self.prepare_calls - 1]
                return 'gpu'

            def encode_images(self, pixels):
                return _fake_check_vectors(pixels)

            def encode_text(self, text):
                return _fake_check_text(text)

            def release_images(self):
                pass

        _patch_check_environment(monkeypatch, check_script, SwitchingEncoder)
        result = check_script.check(tmp_path / 'model', tmp_path / data_name, compare=compare)
        return result, instances[0].prepare_calls

    plain, plain_prepares = run_check('data_plain', compare=None, indexing_devices=['gpu', 'cpu'])
    assert plain['ok']
    assert plain['device'] == 'gpu->cpu' and plain.get('devices') == ['gpu', 'cpu']
    assert plain_prepares == len(check_script.VIDEOS)

    compared_switch, compared_prepares = run_check('data_switch', compare=[], indexing_devices=['gpu', 'cpu'])
    assert compared_switch['device'] == 'gpu->cpu' and compared_switch.get('devices') == ['gpu', 'cpu']
    assert compared_prepares == len(check_script.VIDEOS)
    assert compared_switch['gpu_cpu']['skipped'] is True
    assert not compared_switch['ok'] and any('GPU' in problem for problem in compared_switch['problems'])

    compared_cpu, _ = run_check('data_cpu', compare=[], indexing_devices=['cpu', 'cpu'])
    assert compared_cpu['device'] == 'cpu' and compared_cpu.get('devices') == ['cpu']
    assert compared_cpu['gpu_cpu']['skipped'] is True
    assert not compared_cpu['ok'] and any('GPU' in problem for problem in compared_cpu['problems'])


def test_check_releases_indexing_image_session_before_compare_gpu_opens_one(tmp_path, monkeypatch, check_script):
    state = {'active_gpu': 0, 'max_gpu': 0, 'instances': []}

    class SessionTrackingEncoder:
        def __init__(self, directory):
            self.gpu_open = False
            self.prepare_calls = 0
            self.release_calls = 0
            state['instances'].append(self)

        def prepare_images(self, acceleration):
            self.prepare_calls += 1
            device = 'gpu' if acceleration == 'auto' else 'cpu'
            if device == 'gpu' and not self.gpu_open:
                self.gpu_open = True
                state['active_gpu'] += 1
                state['max_gpu'] = max(state['max_gpu'], state['active_gpu'])
            elif device != 'gpu' and self.gpu_open:
                self.gpu_open = False
                state['active_gpu'] -= 1
            return device

        def encode_images(self, pixels):
            return _fake_check_vectors(pixels)

        def encode_text(self, text):
            return _fake_check_text(text)

        def release_images(self):
            self.release_calls += 1
            if self.gpu_open:
                self.gpu_open = False
                state['active_gpu'] -= 1

    _patch_check_environment(monkeypatch, check_script, SessionTrackingEncoder)
    result = check_script.check(tmp_path / 'model', tmp_path / 'data', compare=[])

    assert result['ok']
    assert state['max_gpu'] <= 1, f'동시에 열린 GPU 이미지 세션이 {state["max_gpu"]}개였다'
    assert state['active_gpu'] == 0, '검사가 끝난 뒤에도 GPU 이미지 세션이 남아 있다'
    assert state['instances'][0].prepare_calls == len(check_script.VIDEOS)
    assert state['instances'][0].release_calls >= 1
    assert result['device'] == 'gpu' and result.get('devices') == ['gpu']


def test_compare_gpu_records_same_ranking_flag_and_flags_rule_vs_product_mismatch(
        tmp_path, monkeypatch, check_script):
    exact_result, exact_problems = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.30, 0.30), (20.0, 0.20, 0.20)],
    })
    assert exact_problems == []
    assert exact_result['queries'] and all(entry['same_ranking'] is True for entry in exact_result['queries'])

    tie_result, tie_problems = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.1000, 0.0999), (2.0, 0.0999, 0.1000)],
    })
    assert tie_problems == []
    assert tie_result['queries'] and all(entry['same_ranking'] is False for entry in tie_result['queries'])

    monkeypatch.setattr(
        SceneIndex, 'find',
        lambda self, query, videos: (SceneMatch(1, 0.0, 0.30), SceneMatch(1, 2.0, 0.25)),
    )
    _, mismatch_problems = _compare_gpu_with_scores(tmp_path, check_script, {
        'a.mp4': [(0.0, 0.30, 0.30), (2.0, 0.25, 0.25)],
    })
    assert any('검사 규칙이 제품의 검색과 어긋남' in problem for problem in mismatch_problems)


def test_main_skips_compare_gpu_and_prints_json_when_gpu_always_fails(tmp_path, monkeypatch, capsys, check_script):
    instances = []

    class AlwaysFailingGpuEncoder:
        def __init__(self, directory):
            self.index = len(instances)
            self.device = 'cpu'
            instances.append(self)

        def prepare_images(self, acceleration):
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            if self.device == 'gpu':
                raise SceneModelError('GPU 추론 실패')
            return _fake_check_vectors(pixels)

        def encode_text(self, text):
            return _fake_check_text(text)

        def release_images(self):
            pass

    model_dir = tmp_path / 'model'
    model_dir.mkdir()
    _patch_check_environment(monkeypatch, check_script, AlwaysFailingGpuEncoder)
    monkeypatch.setattr(sys, 'argv', ['check_scene_model.py', '--model-directory', str(model_dir), '--compare-gpu'])

    assert check_script.main() == 1
    output = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert not output['ok']
    assert output['device'] == '' and output['devices'] == []
    assert output['gpu_cpu']['skipped'] is True
    assert len(instances) == 1
    assert any('GPU로 끝까지 돌지 않았습니다' in problem for problem in output['problems'])


def test_main_records_compare_gpu_inference_error_as_problem_and_prints_json(tmp_path, monkeypatch, capsys, check_script):
    instances = []

    class CompareFailingGpuEncoder:
        def __init__(self, directory):
            self.index = len(instances)
            self.device = 'cpu'
            instances.append(self)

        def prepare_images(self, acceleration):
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            if self.index > 0 and self.device == 'gpu':
                raise SceneModelError('비교 GPU 장치 제거됨')
            return _fake_check_vectors(pixels)

        def encode_text(self, text):
            return _fake_check_text(text)

        def release_images(self):
            pass

    model_dir = tmp_path / 'model'
    model_dir.mkdir()
    _patch_check_environment(monkeypatch, check_script, CompareFailingGpuEncoder)
    monkeypatch.setattr(sys, 'argv', ['check_scene_model.py', '--model-directory', str(model_dir), '--compare-gpu'])

    assert check_script.main() == 1
    output = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert not output['ok']
    assert output['device'] == 'gpu' and output['devices'] == ['gpu']
    assert output['gpu_cpu'].get('skipped') is not True
    assert any('비교 GPU 장치 제거됨' in problem for problem in output['problems'])


def test_check_skips_compare_gpu_when_indexing_times_out_keeping_at_most_one_gpu_session(
        tmp_path, monkeypatch, check_script):
    entered, unblock = Event(), Event()
    state = {'active_gpu': 0, 'max_gpu': 0, 'instances': []}

    class SlowGpuEncoder:
        def __init__(self, directory):
            self.gpu_open = False
            state['instances'].append(self)

        def prepare_images(self, acceleration):
            device = 'gpu' if acceleration == 'auto' else 'cpu'
            if device == 'gpu' and not self.gpu_open:
                self.gpu_open = True
                state['active_gpu'] += 1
                state['max_gpu'] = max(state['max_gpu'], state['active_gpu'])
            return device

        def encode_images(self, pixels):
            entered.set()
            unblock.wait(10)
            return _fake_check_vectors(pixels)

        def encode_text(self, text):
            return _fake_check_text(text)

        def release_images(self):
            if self.gpu_open:
                self.gpu_open = False
                state['active_gpu'] -= 1

    real_shutdown = SceneIndex.shutdown

    def unblocking_shutdown(self, *args, **kwargs):
        unblock.set()
        return real_shutdown(self, *args, **kwargs)

    _patch_check_environment(monkeypatch, check_script, SlowGpuEncoder)
    monkeypatch.setattr(check_script, 'INDEX_TIMEOUT', 0.05)
    monkeypatch.setattr(SceneIndex, 'shutdown', unblocking_shutdown)
    try:
        result = check_script.check(tmp_path / 'model', tmp_path / 'data', compare=[])
    finally:
        unblock.set()

    assert entered.is_set()
    assert not result['ok']
    assert any('끝나지 않았습니다' in problem for problem in result['problems'])
    assert result['gpu_cpu']['skipped'] is True
    assert len(state['instances']) == 1
    assert state['max_gpu'] <= 1
    assert state['active_gpu'] == 0


def test_compare_gpu_stops_remaining_videos_and_ranking_after_inference_failure(tmp_path, check_script):
    frame_size = SCENE_FRAME_SIZE * SCENE_FRAME_SIZE * 3
    encoded_videos = []

    class ThreeVideoMedia:
        def scene_frames(self, path, *, start, interval, size, cancellation, hardware=False):
            video_id = {'a.mp4': 1, 'b.mp4': 2, 'c.mp4': 3}[path.name]
            yield 0.0, bytes([video_id]) * frame_size

    class FailThenReopenAsCpuEncoder:
        def __init__(self, directory):
            self.device = None
            self.gpu_available = True
            self.failed_once = False

        def prepare_images(self, acceleration):
            if acceleration == 'auto' and self.gpu_available:
                self.device = 'gpu'
            else:
                self.device = 'cpu'
            return self.device

        def encode_images(self, pixels):
            video_id = int(pixels[0, 0, 0, 0])
            if self.device is None:
                self.prepare_images('auto')
            encoded_videos.append((self.device, video_id))
            if self.device == 'gpu' and video_id == 2 and not self.failed_once:
                self.failed_once = True
                self.gpu_available = False
                self.device = None
                raise SceneModelError('GPU device removed')
            return np.array([[1.0, 0.0]], dtype=np.float32)

        def encode_text(self, text):
            return np.array([1.0, 0.0], dtype=np.float32)

        def release_images(self):
            self.device = None

    paths = [tmp_path / 'a.mp4', tmp_path / 'b.mp4', tmp_path / 'c.mp4']
    result, problems = check_script.compare_gpu(tmp_path, ThreeVideoMedia(), paths, encoder=FailThenReopenAsCpuEncoder)

    assert any('b.mp4' in problem and 'GPU device removed' in problem for problem in problems)
    assert [video['name'] for video in result['videos']] == ['a.mp4']
    assert result['queries'] == []
    assert all(video_id != 3 for _, video_id in encoded_videos)


@pytest.mark.parametrize('scenes_before_failure,expected_device,expected_devices', [
    (0, 'cpu', ['cpu']),
    (5, 'gpu->cpu', ['gpu', 'cpu']),
])
def test_check_reports_real_gpu_to_cpu_fallback_and_fails_compare_gpu(
        tmp_path, monkeypatch, check_script, scenes_before_failure, expected_device, expected_devices):
    def run_check(data_name, *, compare):
        instances = []

        class RealFallbackEncoder:
            def __init__(self, directory):
                self.index = len(instances)
                self.device = 'cpu'
                self.left = scenes_before_failure
                self.accelerations = []
                instances.append(self)

            def prepare_images(self, acceleration):
                self.accelerations.append(acceleration)
                self.device = 'gpu' if acceleration == 'auto' else 'cpu'
                return self.device

            def encode_images(self, pixels):
                if self.index == 0 and self.device == 'gpu':
                    if self.left == 0:
                        raise SceneGpuError('GPU device removed')
                    self.left -= 1
                return _fake_check_vectors(pixels)

            def encode_text(self, text):
                return _fake_check_text(text)

            def release_images(self):
                pass

        _patch_check_environment(monkeypatch, check_script, RealFallbackEncoder)
        result = check_script.check(tmp_path / 'model', tmp_path / data_name, compare=compare)
        return result, instances[0]

    plain, plain_encoder = run_check('plain', compare=None)
    assert plain['ok']
    assert plain['device'] == expected_device and plain['devices'] == expected_devices
    assert plain_encoder.accelerations == ['auto', 'cpu', 'cpu']

    compared, compared_encoder = run_check('compared', compare=[])
    assert not compared['ok']
    assert compared['device'] == expected_device and compared['devices'] == expected_devices
    assert compared['gpu_cpu']['skipped'] is True
    assert compared_encoder.accelerations == ['auto', 'cpu', 'cpu']
    assert any('GPU' in problem for problem in compared['problems'])


@pytest.mark.parametrize('scenes_before_failure,expected_device,expected_devices', [
    (0, 'cpu', ['cpu']),
    (5, 'gpu->cpu', ['gpu', 'cpu']),
])
def test_main_with_real_gpu_fallback_skips_compare_gpu_and_prints_json_when_compare_gpu_also_fails(
        tmp_path, monkeypatch, capsys, check_script, scenes_before_failure, expected_device, expected_devices):
    instances = []

    class PersistentGpuFailureEncoder:
        def __init__(self, directory):
            self.index = len(instances)
            self.device = 'cpu'
            self.left = scenes_before_failure
            instances.append(self)

        def prepare_images(self, acceleration):
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            if self.device == 'gpu':
                if self.index > 0 or self.left == 0:
                    raise SceneGpuError('GPU device removed')
                self.left -= 1
            return _fake_check_vectors(pixels)

        def encode_text(self, text):
            return _fake_check_text(text)

        def release_images(self):
            pass

    model_dir = tmp_path / 'model'
    model_dir.mkdir()
    _patch_check_environment(monkeypatch, check_script, PersistentGpuFailureEncoder)
    monkeypatch.setattr(sys, 'argv', ['check_scene_model.py', '--model-directory', str(model_dir), '--compare-gpu'])

    assert check_script.main() == 1
    output = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert not output['ok']
    assert output['device'] == expected_device and output['devices'] == expected_devices
    assert output['gpu_cpu']['skipped'] is True
    assert len(instances) == 1
    assert any('GPU로 끝까지 돌지 않았습니다' in problem for problem in output['problems'])


def test_main_records_compare_gpu_scene_gpu_error_as_problem_and_prints_json(
        tmp_path, monkeypatch, capsys, check_script):
    instances = []

    class CompareSceneGpuErrorEncoder:
        def __init__(self, directory):
            self.index = len(instances)
            self.device = 'cpu'
            instances.append(self)

        def prepare_images(self, acceleration):
            self.device = 'gpu' if acceleration == 'auto' else 'cpu'
            return self.device

        def encode_images(self, pixels):
            if self.index > 0 and self.device == 'gpu':
                raise SceneGpuError('GPU device removed during compare')
            return _fake_check_vectors(pixels)

        def encode_text(self, text):
            return _fake_check_text(text)

        def release_images(self):
            pass

    model_dir = tmp_path / 'model'
    model_dir.mkdir()
    _patch_check_environment(monkeypatch, check_script, CompareSceneGpuErrorEncoder)
    monkeypatch.setattr(sys, 'argv', ['check_scene_model.py', '--model-directory', str(model_dir), '--compare-gpu'])

    assert check_script.main() == 1
    output = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert not output['ok']
    assert output['device'] == 'gpu' and output['devices'] == ['gpu']
    assert output['gpu_cpu'].get('skipped') is not True
    assert any('GPU device removed during compare' in problem for problem in output['problems'])

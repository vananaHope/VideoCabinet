import sys
from threading import Event, Thread, current_thread, enumerate as threads, main_thread
import time

import numpy as np
import pytest

from my_video_manager.scene_index import SCENE_RESULT_LIMIT, SceneStore
from test_library import NOW, Media, video_file
from test_scene_index import DIMENSION, FakeEncoder, FakeMedia, finished, make_index, wait_until


class RecordingEncoder(FakeEncoder):
    def __init__(self):
        super().__init__()
        self.texts, self.threads = [], set()
        self.entered, self.release = {}, {}

    def hold(self, text):
        self.entered[text], self.release[text] = Event(), Event()

    def encode_text(self, text):
        self.texts.append(text)
        self.threads.add(current_thread())
        if text in self.release:
            self.entered[text].set()
            assert self.release[text].wait(10)
        return super().encode_text(text)


class ReadyGate:
    def __init__(self):
        self.calls, self.held_call = 0, None
        self.entered, self.release = Event(), Event()

    def hold_the_call_this_many_calls_from_now(self, count):
        self.held_call = self.calls + count

    def __call__(self, directory):
        self.calls += 1
        if self.calls == self.held_call:
            self.entered.set()
            assert self.release.wait(10)
        return True


class LibraryGate:
    def __init__(self):
        self.reads = 0
        self.entered, self.release = Event(), Event()
        self.release.set()

    def hold(self):
        self.entered.clear()
        self.release.clear()

    def __call__(self):
        self.reads += 1
        self.entered.set()
        assert self.release.wait(10)


def search_worker_stands_in(function, earlier):
    frames = sys._current_frames()
    return any(thread.name == 'scene-search' and thread not in earlier and thread.ident in frames
               and frames[thread.ident].f_code.co_name == function for thread in threads())


def searched(index, query):
    return wait_until(lambda: index.search_state().query == query and not index.search_state().searching)


def indexed_library(tmp_path, kinds, *, encoder=None, request=None, library_read=lambda: None, **kwargs):
    from my_video_manager.scene_index import SceneVideo

    names = {video_id: f'{video_id}.mp4' for video_id in range(1, len(kinds) + 1)}
    media = FakeMedia({names[video_id]: list(scenes) for video_id, scenes in enumerate(kinds, 1)})
    sources = {video_id: (names[video_id], 2.0 * len(kinds[video_id - 1])) for video_id in names}
    library_threads = set()

    def library():
        library_threads.add(current_thread())
        library_read()
        return [SceneVideo(video_id, f'v1:{video_id}:{names[video_id]}', f'제목 {video_id}', video_id == 2)
                for video_id in names]

    index = make_index(tmp_path, media, encoder=encoder or RecordingEncoder(), sources=sources, library=library, **kwargs)
    index.request(list(names) if request is None else request)
    assert finished(index)
    return index, media, library_threads


def test_search_finds_scenes_in_the_background_with_titles_and_counts(tmp_path):
    index, media, library_threads = indexed_library(tmp_path, [[1, 1, 5, 1], [5, 2], [3]])
    before = index.search_state()
    assert (before.query, before.matches, before.searching, before.model_ready) == ('', (), False, None)
    index.search('5')
    assert searched(index, '5')
    state = index.search_state()
    assert [(m.video_id, m.seconds, m.title, m.missing) for m in state.matches] == [
        (1, 4.0, '제목 1', False), (2, 0.0, '제목 2', True)]
    assert (state.indexed, state.model_ready, state.error, state.truncated) == (3, True, '', False)
    assert library_threads and main_thread() not in library_threads | index.encoder().threads
    index.search('   ')
    assert searched(index, '   ') and index.search_state().matches == () and index.search_state().indexed == 3
    index.shutdown()


def test_only_the_latest_query_is_searched_and_a_late_result_of_an_older_query_is_dropped(tmp_path):
    encoder = RecordingEncoder()
    index, media, library_threads = indexed_library(tmp_path, [[1, 1, 5, 1], [5, 2]], encoder=encoder)
    index.search('1')
    assert searched(index, '1')
    first = index.search_state()
    encoder.hold('5')
    encoder.hold('2')
    started = time.monotonic()
    index.search('5')
    assert time.monotonic() - started < 1
    assert encoder.entered['5'].wait(5) and index.search_state().searching
    index.search('3')
    index.search('2')
    encoder.release['5'].set()
    assert encoder.entered['2'].wait(5)
    state = index.search_state()
    assert (state.query, state.matches, state.searching) == ('1', first.matches, True)
    encoder.release['2'].set()
    assert searched(index, '2')
    assert [(m.video_id, m.seconds) for m in index.search_state().matches] == [(2, 2.0)]
    assert [text for text in encoder.texts if text] == ['1', '5', '2']
    assert main_thread() not in encoder.threads
    index.shutdown()


def test_query_replaced_while_the_library_is_being_read_does_not_open_the_model_or_get_encoded(tmp_path):
    encoder, gate = RecordingEncoder(), LibraryGate()
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder, library_read=gate)
    gate.hold()
    index.search('1')
    assert gate.entered.wait(5)
    index.search('5')
    assert encoder.texts == []
    gate.release.set()
    assert searched(index, '5')
    assert [m.seconds for m in index.search_state().matches] == [2.0] and encoder.texts == ['', '5']
    index.shutdown()


def test_query_replaced_while_another_search_holds_the_scoring_lock_is_not_encoded(tmp_path):
    encoder, gate, earlier = RecordingEncoder(), LibraryGate(), set(threads())
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder, library_read=gate)
    index.search('3')
    assert searched(index, '3')
    encoder.hold('2')
    finding = Thread(target=index.find, args=('2', [(1, 'v1:1:1.mp4')]), daemon=True)
    finding.start()
    assert encoder.entered['2'].wait(5)
    gate.hold()
    index.search('1')
    assert gate.entered.wait(5)
    gate.release.set()
    assert wait_until(lambda: search_worker_stands_in('_score', earlier)), "'1'이 점수 잠금까지 오지 않았다"
    index.search('5')
    encoder.release['2'].set()
    finding.join(5)
    assert searched(index, '5')
    assert [text for text in encoder.texts if text] == ['3', '2', '5']
    index.shutdown()


@pytest.mark.parametrize('replaced_by', ['empty query', 'shutdown'])
def test_query_replaced_while_the_model_files_are_checked_before_opening_does_not_open_the_text_model(
        tmp_path, replaced_by):
    from test_scene_shutdown import only_earlier_scene_workers_left

    encoder, ready, earlier = RecordingEncoder(), ReadyGate(), set(threads())
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder, ready=ready)
    the_check_right_before_opening = 2
    ready.hold_the_call_this_many_calls_from_now(the_check_right_before_opening)
    index.search('1')
    try:
        assert ready.entered.wait(5) and index.search_state().opening
        if replaced_by == 'empty query':
            index.search('')
        else:
            index.shutdown(0.05)
    finally:
        ready.release.set()
    if replaced_by == 'empty query':
        assert searched(index, '') and not index.search_state().opening
        assert encoder.texts == []
        index.search('5')
        assert searched(index, '5') and encoder.texts == ['', '5']
        index.shutdown()
    assert only_earlier_scene_workers_left(earlier)
    assert [text for text in encoder.texts if text != '5'] == ([] if replaced_by == 'shutdown' else [''])


def test_refresh_reads_the_library_after_the_request_and_joins_only_a_search_that_has_not_started(tmp_path):
    encoder, gate = RecordingEncoder(), LibraryGate()
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder, library_read=gate)
    gate.hold()
    index.search('5')
    assert gate.entered.wait(5)
    index.search('5')
    assert gate.reads == 1
    index.search('5', refresh=True)
    index.search('5', refresh=True)
    gate.release.set()
    assert wait_until(lambda: gate.reads == 2) and searched(index, '5')
    assert [m.seconds for m in index.search_state().matches] == [2.0] and encoder.texts.count('5') == 1

    index.search('5')
    assert not index.search_state().searching and gate.reads == 2
    index.search('5', refresh=True)
    assert wait_until(lambda: gate.reads == 3) and searched(index, '5')
    index.shutdown()


def test_refresh_tries_again_after_a_failure(tmp_path):
    failing = [True]

    def library_read():
        if failing[0]:
            raise RuntimeError('library is busy')

    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], library_read=library_read)
    index.search('5')
    assert searched(index, '5') and 'library is busy' in index.search_state().error
    failing[0] = False
    index.search('5', refresh=True)
    assert wait_until(lambda: not index.search_state().searching and not index.search_state().error)
    assert [m.seconds for m in index.search_state().matches] == [2.0]
    index.shutdown()


@pytest.mark.parametrize('answered', ['before the model was ready', 'late, after the model became ready'])
def test_empty_answer_made_without_the_model_is_not_reused_once_the_model_is_ready(tmp_path, answered):
    ready, gate = [True], LibraryGate()

    def prepare(directory, cancellation, progress):
        ready[0] = True

    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], library_read=gate, prepare=prepare,
                                                    ready=lambda directory: ready[0])
    ready[0], scenes_saved = False, index.version
    if answered == 'before the model was ready':
        index.search('5')
        assert searched(index, '5')
        assert (index.search_state().model_ready, index.search_state().matches) == (False, ())
    else:
        gate.hold()
        index.search('5')
        assert gate.entered.wait(5)

    index.request([1])
    assert finished(index) and ready[0] and index.version == scenes_saved
    gate.release.set()
    assert searched(index, '5') and wait_until(lambda: index.search_state().model_ready is True)

    index.search('5')
    assert wait_until(lambda: [m.seconds for m in index.search_state().matches] == [2.0])
    index.shutdown()


def test_refresh_finds_scenes_after_the_model_files_came_back_outside_the_app(tmp_path):
    ready = [True]
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], ready=lambda directory: ready[0])
    ready[0] = False
    index.search('5')
    assert searched(index, '5') and index.search_state().matches == ()
    ready[0] = True
    index.search('5', refresh=True)
    assert wait_until(lambda: [m.seconds for m in index.search_state().matches] == [2.0])
    assert index.search_state().model_ready is True
    index.shutdown()


def test_search_does_not_wait_for_the_image_model_being_opened_and_opens_the_text_model_only_while_the_query_is_wanted(
        tmp_path):
    from pathlib import Path
    from types import SimpleNamespace

    from my_video_manager.scene_index import OnnxSceneEncoder, SceneIndex, SceneSource, SceneVideo
    from test_scene_model import model_directory

    class TextSession:
        def get_inputs(self):
            return [SimpleNamespace(name='text', type='tensor(int32)')]

        def run(self, outputs, feed):
            return [np.ones((1, 3), dtype=np.float32)]

    class ImageModelHeldWhileOpening(OnnxSceneEncoder):
        def __init__(self, directory):
            super().__init__(directory)
            self.opened, self.opening_the_image_model, self.resume = [], Event(), Event()

        def _session(self, name, **options):
            self.opened.append(name)
            if name != 'visual.onnx':
                return TextSession()
            self.opening_the_image_model.set()
            assert self.resume.wait(10)
            return super()._session(name, **options)

        def _text_tokenizer(self):
            self.opened.append('tokenizer.json')
            return SimpleNamespace(encode=lambda text: SimpleNamespace(ids=[len(text)]))

    encoder = ImageModelHeldWhileOpening(model_directory(tmp_path))
    index = SceneIndex(tmp_path, FakeMedia({'a.mp4': [1, 1]}),
                       lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a'), lambda: False, encoder=encoder,
                       ready=lambda directory: True, library=lambda: [SceneVideo(1, 'v1:a'), SceneVideo(2, 'v1:b')])
    index.store().append('v1:b', [0.0], np.eye(1, 3), sampled_until=2.0)
    index.request([1])
    try:
        assert encoder.opening_the_image_model.wait(5)
        index.search('5')
        assert searched(index, '5'), '이미지 모델을 여는 동안 검색어 모델 열기가 그 잠금을 기다렸다'
        assert [m.video_id for m in index.search_state().matches] == [2]
        index.search('')
    finally:
        encoder.resume.set()
    assert finished(index) and searched(index, '')
    assert encoder.opened == ['visual.onnx', 'tokenizer.json', 'textual.onnx']
    index.shutdown()


def test_asking_again_for_the_query_being_searched_does_not_restart_it(tmp_path):
    encoder = RecordingEncoder()
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder)
    encoder.hold('5')
    index.search('5')
    assert encoder.entered['5'].wait(5)
    for _ in range(3):
        index.search('5')
    encoder.release['5'].set()
    assert searched(index, '5')
    assert [m.seconds for m in index.search_state().matches] == [2.0] and encoder.texts.count('5') == 1
    index.search('5')
    assert not index.search_state().searching and encoder.texts.count('5') == 1
    index.shutdown()


def test_search_again_after_new_scenes_reads_only_the_changed_video(tmp_path):
    encoder = RecordingEncoder()
    index, media, library_threads = indexed_library(tmp_path, [[1, 5], [5, 2], [3, 3]], encoder=encoder, request=[1, 3])
    index.search('5')
    assert searched(index, '5')
    assert (index.search_state().rescored_videos, index.search_state().indexed) == (2, 2)
    index.search('5')
    assert not index.search_state().searching

    index.request([2])
    assert finished(index)
    index.search('5')
    assert wait_until(lambda: index.search_state().indexed == 3 and not index.search_state().searching)
    state = index.search_state()
    assert state.rescored_videos == 1 and [(m.video_id, m.seconds) for m in state.matches] == [(1, 2.0), (2, 0.0)]
    assert encoder.texts.count('5') == 1
    index.search('3')
    assert searched(index, '3') and index.search_state().rescored_videos == 3
    index.shutdown()


def test_results_are_capped_and_say_so(tmp_path):
    kinds = [[5] * 31 for _ in range(12)]
    index, media, library_threads = indexed_library(tmp_path, kinds)
    index.search('5')
    assert searched(index, '5')
    state = index.search_state()
    assert len(state.matches) == SCENE_RESULT_LIMIT and state.truncated
    index.search('2')
    assert searched(index, '2') and not index.search_state().truncated
    index.shutdown()


def test_broken_store_gives_an_error_state_with_safe_defaults_instead_of_raising(tmp_path):
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]])
    index.shutdown()
    (tmp_path / 'scene_index.sqlite').write_bytes(b'this is not a database' * 100)
    from my_video_manager.scene_index import SceneVideo
    index = make_index(tmp_path, media, encoder=RecordingEncoder(), sources={},
                       library=lambda: [SceneVideo(1, 'v1:1:1.mp4', '제목 1')])
    index.search('5')
    assert searched(index, '5')
    state = index.search_state()
    assert state.error and (state.matches, state.indexed, state.truncated) == ((), 0, False)
    index.search('5')
    assert not index.search_state().searching
    index.shutdown()


def test_failed_text_model_is_reported_and_tried_again_on_refresh(tmp_path):
    class Failing(RecordingEncoder):
        broken = True

        def encode_text(self, text):
            if self.broken:
                raise RuntimeError('text model failed')
            return super().encode_text(text)

    encoder = Failing()
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder)
    index.search('5')
    assert searched(index, '5')
    state = index.search_state()
    assert 'text model failed' in state.error and state.matches == () and state.indexed == 1
    encoder.broken = False
    index.search('5')
    assert not index.search_state().searching and index.search_state().error
    index.search('5', refresh=True)
    assert wait_until(lambda: not index.search_state().searching and not index.search_state().error)
    assert [m.seconds for m in index.search_state().matches] == [2.0]
    index.shutdown()


def test_vector_cache_is_bounded_and_evicts_the_least_recently_used(tmp_path):
    row = DIMENSION * 2 + 8
    store = SceneStore(tmp_path / 'scenes.sqlite', cache_bytes=row * 10 * 3)
    for number in range(8):
        store.append(f'v1:{number}', [2.0 * i for i in range(10)], np.eye(10, DIMENSION) * (number + 1), 20.0)
    assert store.cached_bytes == 0
    for number in range(8):
        times, matrix = store.vectors(f'v1:{number}')
        assert matrix.shape == (10, DIMENSION) and matrix[0, 0] == number + 1
        assert store.cached_bytes <= row * 10 * 3
    assert store.cached_bytes == row * 10 * 3
    five = store.vectors('v1:5')
    zero = store.vectors('v1:0')
    assert store.vectors('v1:5') is five and store.vectors('v1:0') is zero and store.cached_bytes == row * 10 * 3
    assert store.vectors('v1:6')[1][0, 0] == 7
    big = SceneStore(tmp_path / 'big.sqlite', cache_bytes=row * 5)
    big.append('v1:x', [2.0 * i for i in range(10)], np.eye(10, DIMENSION), 20.0)
    assert big.vectors('v1:x')[1].shape == (10, DIMENSION) and big.cached_bytes == 0
    store.close()
    big.close()


def test_shutdown_does_not_wait_forever_for_a_search_stuck_in_the_text_model(tmp_path):
    from test_scene_shutdown import only_earlier_scene_workers_left, shutdown_keeps_the_deadline

    encoder, earlier = RecordingEncoder(), set(threads())
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder)
    encoder.hold('5')
    index.search('5')
    assert encoder.entered['5'].wait(5)
    try:
        assert shutdown_keeps_the_deadline(index)
        database = tmp_path / 'scene_index.sqlite'
        database.replace(tmp_path / 'moved.sqlite')
        calls = len(library_threads), len(encoder.texts)
    finally:
        encoder.release['5'].set()
    assert only_earlier_scene_workers_left(earlier)
    assert not database.exists() and calls == (len(library_threads), len(encoder.texts))
    assert index.search_state().query == ''
    index.search('1')
    assert not index.search_state().searching


class SceneMedia(Media, FakeMedia):
    def __init__(self):
        Media.__init__(self)
        FakeMedia.__init__(self, {})
        self.duration = 60


def test_core_scene_search_state_has_results_for_the_library_and_skips_excluded_videos(tmp_path):
    from my_video_manager.core import AppCore

    media, encoder = SceneMedia(), RecordingEncoder()
    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3', scene_encoder=encoder)
    try:
        for name in ('a.mkv', 'b.mkv', 'c.mkv'):
            core.add_file(video_file(tmp_path / 'videos', name, name.encode()))
            media.kinds[name] = [1, 1, 5, 1]
        a, b, c = sorted(core.videos(), key=lambda video: video.title)
        state = core.scene_search_state()
        assert (state.query, state.results, state.indexed, state.model_ready, state.searching) == ('', (), 0, None, False)
        core.request_scene_index([a.id, b.id])
        assert wait_until(lambda: not core.scene_index_status().running)
        core.exclude_video(b.id)
        encoder.hold('5')
        core.request_scene_search('5')
        assert encoder.entered['5'].wait(5) and core.scene_search_state().searching
        encoder.release['5'].set()
        assert wait_until(lambda: not core.scene_search_state().searching)
        state = core.scene_search_state()
        result, = state.results
        assert (result.video_id, result.title, result.source, result.start, result.missing) == (a.id, a.title, 'scene', 4.0, False)
        assert result.score == pytest.approx(1.0)
        assert (state.query, state.indexed, state.model_ready, state.error, state.truncated) == ('5', 1, True, '', False)
        assert main_thread() not in encoder.threads
    finally:
        core.close()
    core.request_scene_search('1')
    assert not core.scene_search_state().searching

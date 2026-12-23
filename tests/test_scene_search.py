"""장면 찾기: 가장 새 검색어만 뒤 작업자에서 찾고, 바뀐 영상만 다시 읽고, 벡터 캐시에 상한을 둔다."""
from threading import Event, Thread, current_thread, enumerate as threads, main_thread
import time

import numpy as np
import pytest

from my_video_manager.scene_index import SCENE_RESULT_LIMIT, SceneStore
from test_library import NOW, Media, video_file
from test_scene_index import DIMENSION, FakeEncoder, FakeMedia, finished, make_index, wait_until


class RecordingEncoder(FakeEncoder):
    """검색어마다 부른 스레드를 적고, hold에 든 검색어는 놓아줄 때까지 붙잡는다."""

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


def searched(index, query):
    return wait_until(lambda: index.search_state().query == query and not index.search_state().searching)


def indexed_library(tmp_path, kinds, *, encoder=None, request=None, **kwargs):
    """영상 ID 1..n을 kinds대로 색인해 둔(request를 주면 그 영상만) SceneIndex와, 찾을 때 부른 스레드 기록."""
    from my_video_manager.scene_index import SceneVideo

    names = {video_id: f'{video_id}.mp4' for video_id in range(1, len(kinds) + 1)}
    media = FakeMedia({names[video_id]: list(scenes) for video_id, scenes in enumerate(kinds, 1)})
    sources = {video_id: (names[video_id], 2.0 * len(kinds[video_id - 1])) for video_id in names}
    library_threads = set()

    def library():
        library_threads.add(current_thread())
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
    index.search('   ')  # 빈 검색어는 찾지 않고 상태만 새로 고친다.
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
    assert time.monotonic() - started < 1  # 부른 쪽은 기다리지 않는다.
    assert encoder.entered['5'].wait(5) and index.search_state().searching
    index.search('3')  # 처리 중인 '5'보다 새 질의 둘. 가운데 것은 찾지 않는다.
    index.search('2')
    encoder.release['5'].set()
    assert encoder.entered['2'].wait(5)
    # '5'의 결과는 늦게 왔다. 화면에 보이는 것은 아직 이전 결과이고, 찾는 중이다.
    state = index.search_state()
    assert (state.query, state.matches, state.searching) == ('1', first.matches, True)
    encoder.release['2'].set()
    assert searched(index, '2')
    assert [(m.video_id, m.seconds) for m in index.search_state().matches] == [(2, 2.0)]
    assert [text for text in encoder.texts if text] == ['1', '5', '2']
    assert main_thread() not in encoder.threads
    index.shutdown()


def test_asking_again_for_the_query_being_searched_does_not_restart_it(tmp_path):
    encoder = RecordingEncoder()
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder)
    encoder.hold('5')
    index.search('5')
    assert encoder.entered['5'].wait(5)
    for _ in range(3):  # 화면이 1초마다 같은 검색어를 다시 확인해도 결과를 버리고 다시 찾지 않는다.
        index.search('5')
    encoder.release['5'].set()
    assert searched(index, '5')
    assert [m.seconds for m in index.search_state().matches] == [2.0] and encoder.texts.count('5') == 1
    index.search('5')  # 색인이 그대로면 다시 찾지 않는다.
    assert not index.search_state().searching and encoder.texts.count('5') == 1
    index.shutdown()


def test_search_again_after_new_scenes_reads_only_the_changed_video(tmp_path):
    encoder = RecordingEncoder()
    index, media, library_threads = indexed_library(tmp_path, [[1, 5], [5, 2], [3, 3]], encoder=encoder, request=[1, 3])
    index.search('5')
    assert searched(index, '5')
    assert (index.search_state().scanned, index.search_state().indexed) == (2, 2)
    index.search('5')
    assert not index.search_state().searching  # 그대로면 다시 찾지 않는다.

    index.request([2])  # 새 장면이 저장된다. 같은 검색어를 다시 찾으면 그 영상만 읽는다.
    assert finished(index)
    index.search('5')
    assert wait_until(lambda: index.search_state().indexed == 3 and not index.search_state().searching)
    state = index.search_state()
    assert state.scanned == 1 and [(m.video_id, m.seconds) for m in state.matches] == [(1, 2.0), (2, 0.0)]
    assert encoder.texts.count('5') == 1  # 검색어는 바뀔 때만 다시 벡터로 바꾼다.
    index.search('3')
    assert searched(index, '3') and index.search_state().scanned == 3
    index.shutdown()


def test_results_are_capped_and_say_so(tmp_path):
    kinds = [[5] * 31 for _ in range(12)]  # 영상마다 20초 간격으로 3개씩 = 36개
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
    index.search('5')  # 같은 오류를 1초마다 되풀이하지 않는다.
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
    assert not index.search_state().searching and index.search_state().error  # 그대로 둔다.
    index.search('5', refresh=True)  # 화면에 다시 들어오면 다시 시도한다.
    assert wait_until(lambda: not index.search_state().searching and not index.search_state().error)
    assert [m.seconds for m in index.search_state().matches] == [2.0]
    index.shutdown()


def test_vector_cache_is_bounded_and_evicts_the_least_recently_used(tmp_path):
    row = DIMENSION * 2 + 8  # 장면 하나: float16 벡터 + float64 시각
    store = SceneStore(tmp_path / 'scenes.sqlite', cache_bytes=row * 10 * 3)
    for number in range(8):
        store.append(f'v1:{number}', [2.0 * i for i in range(10)], np.eye(10, DIMENSION) * (number + 1), 20.0)
    assert store.cached_bytes == 0
    for number in range(8):
        times, matrix = store.vectors(f'v1:{number}')
        assert matrix.shape == (10, DIMENSION) and matrix[0, 0] == number + 1
        assert store.cached_bytes <= row * 10 * 3
    assert store.cached_bytes == row * 10 * 3
    # 메모리에 5·6·7이 있다. 5를 다시 읽은 뒤 0을 읽으면 가장 오래 안 읽은 6이 밀려나고 5는 남는다.
    five = store.vectors('v1:5')
    zero = store.vectors('v1:0')
    assert store.vectors('v1:5') is five and store.vectors('v1:0') is zero and store.cached_bytes == row * 10 * 3
    assert store.vectors('v1:6')[1][0, 0] == 7  # 밀려난 것은 다시 읽는다.
    big = SceneStore(tmp_path / 'big.sqlite', cache_bytes=row * 5)
    big.append('v1:x', [2.0 * i for i in range(10)], np.eye(10, DIMENSION), 20.0)
    assert big.vectors('v1:x')[1].shape == (10, DIMENSION) and big.cached_bytes == 0  # 상한보다 큰 영상은 두지 않는다.
    store.close()
    big.close()


def test_shutdown_does_not_wait_forever_for_a_search_stuck_in_the_text_model(tmp_path):
    from test_scene_shutdown import workers_ended

    encoder, earlier = RecordingEncoder(), set(threads())
    index, media, library_threads = indexed_library(tmp_path, [[1, 5]], encoder=encoder)
    encoder.hold('5')
    index.search('5')
    assert encoder.entered['5'].wait(5)
    closing = Thread(target=index.shutdown, daemon=True)
    closing.start()
    closing.join(10)
    try:
        assert not closing.is_alive()
        database = tmp_path / 'scene_index.sqlite'
        database.replace(tmp_path / 'moved.sqlite')
        calls = len(library_threads), len(encoder.texts)
    finally:
        encoder.release['5'].set()
    assert workers_ended(earlier)
    assert not database.exists() and calls == (len(library_threads), len(encoder.texts))
    assert index.search_state().query == ''  # 닫은 뒤에 온 결과는 내놓지 않는다.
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
    core.request_scene_search('1')  # 닫은 뒤의 요청은 무시한다.
    assert not core.scene_search_state().searching

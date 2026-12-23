"""검색 화면의 장면 결과: 화면 스레드 밖에서 찾고, 장면 쪽 실패를 가두고, 바뀐 목록으로 온 선택·재생을 거부한다.

브리지 슬롯과 발행 payload, 실제 웹 셸(offscreen)의 화면으로 확인한다.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from threading import main_thread

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from qt_wait import wait_for
from test_library import NOW, video_file
from test_library_return_ui import Player
from test_scene_index import DIMENSION, wait_until
from test_scene_search import RecordingEncoder, SceneMedia
from test_web_library_page import window_factory
from test_web_search_pending import (BUSY, OPTIONS, PAGE_TEXT, PENDING, click, frames_since, hold, js, open_window,
                                     page_of, press, read, release, type_query)
from my_video_manager.core import AppCore
from my_video_manager.scene_index import SCENE_INDEX_FILE, SCENE_RESULT_LIMIT, SceneIndexStatus
from my_video_manager.search import SEARCH_LIMIT, SceneSearch, SearchResponse, SearchResult

FOCUSED = 'document.activeElement.id'


class Encoder(RecordingEncoder):
    """검색어 'k'는 종류 k인 장면과 꼭 닮고 종류 k+1인 장면과 반쯤 닮는다."""

    def encode_text(self, text):
        vector = super().encode_text(text)
        vector[(int(text or 0) + 1) % DIMENSION] = 0.5
        return vector


@pytest.fixture
def media():
    return SceneMedia()


@pytest.fixture
def encoder():
    return Encoder()


@pytest.fixture
def core(tmp_path, media, encoder):
    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3', scene_encoder=encoder)
    yield core
    for event in encoder.release.values():
        event.set()
    core.close()


def add(core, media, tmp_path, name, kinds):
    """2초마다 kinds의 장면이 나오는 영상을 라이브러리에 넣는다."""
    media.kinds[name] = list(kinds)
    core.add_file(video_file(tmp_path / 'videos', name, name.encode()))
    return next(video for video in core.videos() if video.locations[0].path.name == name)


def index(core, *videos):
    core.request_scene_index([video.id for video in videos])
    assert wait_until(lambda: not core.scene_index_status().running)
    assert not core.scene_index_status().failures


def state(value):
    data = json.loads(value)
    data.pop('generation')
    return data


def snapshot(page):
    return state(page.bridge.snapshot())


def scene_rows(data):
    return [(result['videoId'], result['start']) for result in data['results'] if result['group'] == 'scene']


def search_page(window):
    return window.web_host.controllers['search']


def published(page):
    changes = []
    page.bridge.changed.connect(lambda value: changes.append(state(value)))
    return changes


# --- M4: 화면 스레드 밖에서 가장 새 검색어만 ---


def test_find_answers_at_once_and_scene_results_are_pushed_from_the_worker(window_factory, core, media, encoder, tmp_path):
    sea = add(core, media, tmp_path, '바다 5.mkv', [1, 1, 5, 1])
    hill = add(core, media, tmp_path, '언덕.mkv', [5, 2])
    index(core, sea, hill)
    core.prepare_search()
    texts = len(core.search('5').results)
    assert texts
    window = window_factory()
    window.show_search()
    page = search_page(window)
    changes = published(page)
    encoder.hold('5')

    assert json.loads(page.bridge.find('5')) == {'ok': True}
    # 검색어 모델에 걸려 있어도 글자 결과는 바로 온다. 장면은 기다리는 중이라고 알린다.
    data = snapshot(page)
    assert [result['group'] for result in data['results']] == ['text'] * texts and data['state'] == 'results'
    assert data['scenes']['preparing'] and changes[-1] == data
    # 검색어 모델을 처음 여는 동안에는 오래 걸리는 까닭을 장면 줄에 적는다.
    assert encoder.entered['5'].wait(5)
    wait_for(lambda: changes[-1]['scenes']['line'] == '장면 검색 준비 중… 처음 한 번 몇 초 걸립니다.')
    assert changes[-1]['scenes']['preparing'] and changes[-1]['results'] == data['results']
    assert changes[-1]['resultsToken'] == data['resultsToken']

    encoder.release['5'].set()
    wait_for(lambda: scene_rows(changes[-1]))
    data = changes[-1]
    assert [result['group'] for result in data['results']] == ['text'] * texts + ['scene'] * 2
    assert sorted(scene_rows(data)) == sorted([(sea.id, 4.0), (hill.id, 0.0)])
    assert not data['scenes']['preparing'] and data['scenes']['indexed'] == 2
    assert main_thread() not in encoder.threads
    assert snapshot(page) == data


def test_late_scene_answer_of_an_older_query_is_not_shown_under_the_new_query(window_factory, core, media, encoder, tmp_path):
    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    hill = add(core, media, tmp_path, '언덕.mkv', [3, 2])
    index(core, sea, hill)
    core.prepare_search()
    window = window_factory()
    window.show_search()
    page = search_page(window)
    changes = published(page)
    allowed = {'1': {(sea.id, 0.0), (hill.id, 2.0)}, '5': {(sea.id, 4.0)}, '3': {(hill.id, 0.0)}}

    page.bridge.find('1')
    wait_for(lambda: set(scene_rows(changes[-1])) == allowed['1'])
    encoder.hold('5')
    page.bridge.find('5')
    assert encoder.entered['5'].wait(5)
    data = snapshot(page)
    # 앞 검색어의 장면을 새 검색어 아래에 두지 않는다. 검색어 모델은 이미 열려 있어 준비 안내는 없다.
    assert (data['query'], scene_rows(data), data['scenes']['preparing']) == ('5', [], True)
    assert data['scenes']['line'] == '장면 색인한 영상 2개'

    page.bridge.find('3')
    encoder.release['5'].set()
    wait_for(lambda: scene_rows(changes[-1]) == [(hill.id, 0.0)])
    assert changes[-1]['query'] == '3' and not changes[-1]['scenes']['preparing']
    wait_until(lambda: not core.scene_search_state().searching)
    page.poll_scenes()
    assert scene_rows(snapshot(page)) == [(hill.id, 0.0)]
    for change in changes:
        assert set(scene_rows(change)) <= allowed.get(change['query'], set()), change['query']
    assert main_thread() not in encoder.threads


# --- M2: 장면 상태 조회의 실패를 가둔다 ---


def test_broken_scene_database_does_not_break_find_snapshot_or_poll(window_factory, core, media, tmp_path):
    add(core, media, tmp_path, '바다.mkv', [1, 5])
    core.prepare_search()
    (tmp_path / 'data' / SCENE_INDEX_FILE).write_bytes(b'this is not a database' * 100)
    window = window_factory()
    window.show_search()
    page = search_page(window)
    changes = published(page)

    assert json.loads(page.bridge.find('바다')) == {'ok': True}
    wait_for(lambda: '장면 색인을 읽지 못했습니다' in snapshot(page)['scenes']['line'])
    page.poll_scenes()
    data = snapshot(page)
    assert data['state'] == 'results' and [result['group'] for result in data['results']] == ['text'] * len(data['results'])
    line = data['scenes'].pop('line')
    assert line.startswith('장면 색인을 읽지 못했습니다: ')
    assert data['scenes'] == {'failure': '', 'running': False, 'indexed': 0, 'preparing': False, 'truncated': False,
                              'limit': SCENE_RESULT_LIMIT}
    assert changes[-1]['results'] == data['results'] and changes[-1]['scenes']['line'] == line


@pytest.mark.parametrize('broken', ['request_scene_search', 'scene_search_state', 'scene_index_status'])
def test_scene_state_that_cannot_be_read_leaves_text_search_working(window_factory, core, media, tmp_path, monkeypatch, broken):
    add(core, media, tmp_path, '바다.mkv', [1, 5])
    core.prepare_search()
    window = window_factory()
    window.show_search()
    page = search_page(window)

    def fail(*args, **kwargs):
        raise RuntimeError('장면 저장소 고장')

    monkeypatch.setattr(core, broken, fail)
    assert json.loads(page.bridge.find('바다')) == {'ok': True}
    page.poll_scenes()
    data = snapshot(page)
    assert data['state'] == 'results' and data['results'] and data['error'] == ''
    assert data['scenes'] == {'line': '장면 상태를 읽지 못했습니다: 장면 저장소 고장', 'failure': '', 'running': False,
                              'indexed': 0, 'preparing': False, 'truncated': False, 'limit': SCENE_RESULT_LIMIT}
    assert json.loads(page.bridge.stopScenes()) == {'ok': True}


# --- M5: 바뀐 목록으로 온 선택·재생 ---


def test_play_and_select_for_a_list_that_changed_are_refused_but_progress_alone_changes_nothing(
        window_factory, core, media, encoder, tmp_path, monkeypatch):
    near = add(core, media, tmp_path, '가.mkv', [1, 1, 6, 1])
    exact = add(core, media, tmp_path, '나.mkv', [5, 1])
    index(core, near)
    core.prepare_search()
    window = window_factory()
    window.player_factory = Player
    window.show_search()
    page = search_page(window)
    changes = published(page)
    page.bridge.find('5')
    wait_for(lambda: scene_rows(changes[-1]) == [(near.id, 4.0)])
    old = snapshot(page)
    token, key = old['resultsToken'], old['results'][0]['key']
    assert key and old['selectedIndex'] == 0

    # 색인 진행률만 바뀐 메시지는 목록이 그대로라 토큰을 바꾸지 않는다. 그 뒤의 클릭은 그대로 받는다.
    sent = len(changes)
    with monkeypatch.context() as patch:
        for fraction in (0.1, 0.2):
            patch.setattr(core, 'scene_index_status', lambda fraction=fraction: SceneIndexStatus('indexing', '나', fraction, 0))
            page.poll_scenes()
    assert ['10%' in change['scenes']['line'] or '20%' in change['scenes']['line'] for change in changes[sent:]] == [True, True]
    assert all((change['resultsToken'], change['results']) == (token, old['results']) for change in changes[sent:])
    assert json.loads(page.bridge.select(0, token, key)) == {'ok': True}

    # 새 장면이 저장돼 더 닮은 장면이 앞에 선다. 옛 목록의 0번을 누른 요청이 그 뒤에 닿는다.
    index(core, exact)
    page.poll_scenes()
    wait_for(lambda: scene_rows(changes[-1]) == [(exact.id, 0.0), (near.id, 4.0)])
    fresh = snapshot(page)
    assert fresh['resultsToken'] != token and fresh['selectedIndex'] == 1
    assert json.loads(page.bridge.play(0, token, key)) == {'error': '검색 결과가 바뀌었습니다. 다시 선택해 주세요.'}
    assert json.loads(page.bridge.select(0, token, key)) == {'stale': True}
    QApplication.processEvents()
    assert core.playback.session is None and snapshot(page)['selectedIndex'] == 1
    # 토큰이 맞아도 그 자리의 결과가 아니면 받지 않는다.
    assert 'error' in json.loads(page.bridge.play(0, fresh['resultsToken'], key))
    assert 'error' in json.loads(page.bridge.select(2, fresh['resultsToken'], key))
    QApplication.processEvents()
    assert core.playback.session is None

    assert json.loads(page.bridge.play(1, fresh['resultsToken'], fresh['results'][1]['key'])) == {'ok': True}
    QApplication.processEvents()
    assert core.playback.session.video_id == near.id and core.playback.position == 2.0


def test_click_on_a_list_that_changed_underneath_shows_a_notice_and_plays_nothing(open_window, core, media, encoder, tmp_path):
    near = add(core, media, tmp_path, '가.mkv', [1, 1, 6, 1])
    exact = add(core, media, tmp_path, '나.mkv', [5, 1])
    index(core, near)
    window = open_window(None)
    type_query(window, '5')
    wait_for(lambda: js(window, OPTIONS) == 1 and js(window, BUSY) == 'false')

    # 새 장면이 저장돼 뒤쪽 목록은 바뀌었지만 그 소식이 화면에 닿기 전이다.
    hold(window)
    index(core, exact)
    wait_for(lambda: len(page_of(window).results) == 2)
    assert js(window, OPTIONS) == 1
    click(window, '#search-result-0')
    wait_for(lambda: '검색 결과가 바뀌었습니다. 다시 선택해 주세요.' in js(window, PAGE_TEXT))
    assert window.pages.currentWidget() is window.web_host and core.playback.session is None

    js(window, 'window.__searchHold = false')
    release(window, '5')
    wait_for(lambda: js(window, OPTIONS) == 2)
    click(window, '#search-result-1')
    wait_for(lambda: window.pages.currentWidget() is window.playback_page)
    assert core.playback.session.video_id == near.id and core.playback.position == 2.0


# --- m3: 장면만 일치할 때 ---


def test_scene_only_match_waits_for_scenes_instead_of_saying_no_results_and_then_takes_focus(
        open_window, core, media, encoder, tmp_path):
    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    index(core, sea)
    window = open_window(None)
    encoder.hold('5')
    typed = read(window, 'performance.now()')
    type_query(window, '5')
    press(window, Qt.Key.Key_Return)  # 디바운스 전 Enter: 곧바로 찾고, 결과가 오면 목록으로 간다.
    assert encoder.entered['5'].wait(5)
    wait_for(lambda: js(window, PENDING) == '장면 찾는 중…')
    # 글자로는 찾지 못했지만 장면을 아직 찾는 중이다. "없음"이라 하지 않고 기다림 표시만 두며 바쁨을 알린다.
    text = js(window, PAGE_TEXT)
    assert '검색 결과가 없습니다' not in text and '검색 결과 0개' not in text
    assert js(window, BUSY) == 'true' and js(window, OPTIONS) == 0 and js(window, FOCUSED) == 'search-query'

    encoder.release['5'].set()
    wait_for(lambda: js(window, OPTIONS) == 1 and js(window, BUSY) == 'false')
    wait_for(lambda: js(window, FOCUSED) == 'search-results')
    assert '검색 결과 1개 (장면 1개)' in js(window, PAGE_TEXT)
    frames = frames_since(window, typed)
    assert frames and all('검색 결과가 없습니다' not in frame['text'] for frame in frames)

    # 장면까지 찾고도 없으면 그때 "없음"이라 하고 초점은 검색 칸에 둔다.
    type_query(window, '7')
    press(window, Qt.Key.Key_Return)
    wait_for(lambda: '검색 결과가 없습니다' in js(window, PAGE_TEXT) and js(window, BUSY) == 'false')
    assert js(window, FOCUSED) == 'search-query'


# --- m4: 글자와 장면의 상한 ---


def test_text_and_scene_limits_are_announced_separately_with_the_numbers_of_the_core(
        open_window, core, media, encoder, tmp_path, monkeypatch):
    videos = [add(core, media, tmp_path, f'영상 {name}.mkv', [5] * 31) for name in '가나다라마바사아자차카타']
    index(core, *videos)  # 영상마다 20초 간격으로 3개씩 = 36개
    window = open_window(None)
    page = page_of(window)
    scene_notice = f'장면은 가장 닮은 {SCENE_RESULT_LIMIT}개까지 표시합니다.'
    text_notice = f'글자 결과는 최대 {SEARCH_LIMIT}개까지 표시합니다.'

    type_query(window, '5')
    wait_for(lambda: js(window, OPTIONS) == SCENE_RESULT_LIMIT and js(window, BUSY) == 'false')
    data = snapshot(page)
    assert (data['limit'], data['truncated']) == (SEARCH_LIMIT, False)
    assert (data['scenes']['limit'], data['scenes']['truncated']) == (SCENE_RESULT_LIMIT, True)
    text = js(window, PAGE_TEXT)
    assert scene_notice in text and text_notice not in text
    assert f'검색 결과 {SCENE_RESULT_LIMIT}개 (장면 {SCENE_RESULT_LIMIT}개)' in text

    monkeypatch.setattr(core, 'search', lambda query: SearchResponse(tuple(
        SearchResult(videos[0].id, '영상', 'note', f'메모 {number}', number, False) for number in range(SEARCH_LIMIT)), True))
    type_query(window, '05')
    wait_for(lambda: js(window, OPTIONS) == SEARCH_LIMIT + SCENE_RESULT_LIMIT and js(window, BUSY) == 'false')
    text = js(window, PAGE_TEXT)
    assert scene_notice in text and text_notice in text
    assert f'검색 결과 {SEARCH_LIMIT + SCENE_RESULT_LIMIT}개 (장면 {SCENE_RESULT_LIMIT}개)' in text

    type_query(window, '2')
    wait_for(lambda: js(window, OPTIONS) == SEARCH_LIMIT and js(window, BUSY) == 'false')
    text = js(window, PAGE_TEXT)
    assert scene_notice not in text and text_notice in text


# --- 색인 확인 창: 모델을 받았는지를 화면 스레드에서 파일로 확인하지 않는다 ---


@pytest.mark.parametrize('known,download', [(None, True), (False, True), (True, False)])
def test_scene_index_dialog_uses_the_model_state_the_worker_already_read(window_factory, core, media, tmp_path, monkeypatch,
                                                                         known, download):
    from test_web_dialogs import act, state as dialog_state, within

    video = add(core, media, tmp_path, '바다.mkv', [1, 5])
    window = window_factory()
    requested = []

    def read_file(self):
        raise AssertionError('화면 스레드에서 모델 파일을 읽었다')

    monkeypatch.setattr(type(core), 'scene_model_ready', property(read_file))
    monkeypatch.setattr(core, 'scene_search_state', lambda: SceneSearch(model_ready=known))
    monkeypatch.setattr(core, 'request_scene_index', lambda video_ids: requested.append(tuple(video_ids)))
    window.library_page.bridge.select(video.id)
    dialogs = window.web_host.dialogs

    def check():
        data = dialog_state(dialogs)
        assert data['kind'] == 'scene-index' and video.title in data['confirmation']
        assert ('1.5 GB' in data['confirmation']) is download
        assert ('아직 받지 않았다면' in data['confirmation']) is (known is None)
        act(dialogs, 'confirm')

    within(window.library_page.library_controls.index_scenes, dialogs, check)
    assert requested == [(video.id,)]


# --- M7: 검색어 모델에 걸린 채 끝내기 ---

CHILD = r'''
import json, os, sys, threading, time
from pathlib import Path
from threading import Event

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, sys.argv[1])
data = Path(sys.argv[2])

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication

from my_video_manager.core import AppCore
from my_video_manager.ui import MainWindow
from qt_wait import wait_for
from test_library import NOW, video_file
from test_scene_index import FakeEncoder, wait_until
from test_scene_search import SceneMedia

entered, never = Event(), Event()


class Encoder(FakeEncoder):
    def encode_text(self, text):
        # 검색어 모델을 여는 일이 돌아오지 않는다.
        entered.set()
        never.wait()


app = QApplication([])
media = SceneMedia()
media.kinds['a.mkv'] = [5] * 4
core = AppCore(media=media, clock=lambda: NOW, database=data / 'library.sqlite3', scene_encoder=Encoder())
core.add_file(video_file(data / 'videos', 'a.mkv', b'a.mkv'))
video, = core.videos()
core.request_scene_index([video.id])
assert wait_until(lambda: not core.scene_index_status().running)
core.prepare_search()
window = MainWindow(core)
window.show()
window.show_search()
window.web_host.controllers['search'].bridge.find('5')
wait_for(entered.is_set)
window.tray.quit()
window.deleteLater()
app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
started = time.monotonic()
core.close()
waiting = sorted(thread.name for thread in threading.enumerate()
                 if thread is not threading.main_thread() and thread.is_alive() and not thread.daemon)
print(json.dumps({'close': time.monotonic() - started, 'waiting': waiting}), flush=True)
'''


def test_process_exits_while_the_search_page_waits_for_a_text_model_that_never_opens(tmp_path):
    script = tmp_path / 'child.py'
    script.write_text(CHILD, encoding='utf-8')
    started = time.monotonic()
    try:
        done = subprocess.run([sys.executable, str(script), str(Path(__file__).parent), str(tmp_path / 'data')],
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=90)
    except subprocess.TimeoutExpired as error:
        pytest.fail(f'프로세스가 90초 안에 끝나지 않았다: {error.stdout!r} {str(error.stderr)[-2000:]!r}')
    assert done.returncode == 0, done.stderr[-4000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    # 인터프리터는 끝날 때 daemon이 아닌 스레드를 기다린다. 걸린 작업을 그런 스레드에 두지 않는다.
    assert result['waiting'] == [] and result['close'] < 10
    assert time.monotonic() - started < 90

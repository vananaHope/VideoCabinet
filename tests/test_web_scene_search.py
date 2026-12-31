import json
import os
import subprocess
import sys
import time
from pathlib import Path
from threading import Event, current_thread, main_thread

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from qt_wait import wait_for
from test_library import NOW, video_file
from test_library_return_ui import Player
from test_scene_index import DIMENSION, wait_until
from test_scene_search import RecordingEncoder, SceneMedia
from test_scene_shutdown import SLOW_MACHINE_SLACK_SECONDS
from test_web_library_page import window_factory  # noqa: F401
from test_web_search_pending import (BUSY, OPTIONS, PAGE_TEXT, PENDING, click, frames_since, hold, js, open_window,  # noqa: F401
                                     page_of, press, read, type_query)
from my_video_manager.core import AppCore
from my_video_manager.scene_index import (SCENE_INDEX_FILE, SCENE_RESULT_LIMIT, SCENE_SHUTDOWN_WAIT_SECONDS,
                                          SceneIndexStatus)
from my_video_manager.search import SEARCH_LIMIT, SceneSearch, SearchResponse, SearchResult

FOCUSED = 'document.activeElement.id'


class Encoder(RecordingEncoder):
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
    data = snapshot(page)
    assert [result['group'] for result in data['results']] == ['text'] * texts and data['state'] == 'results'
    assert data['scenes']['preparing'] and changes[-1] == data
    assert encoder.entered['5'].wait(5)
    wait_for(lambda: changes[-1]['scenes']['line'] == '장면 검색 준비 중… 처음 한 번 몇 초 걸립니다.')
    assert changes[-1]['scenes']['preparing'] and changes[-1]['results'] == data['results']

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


def test_search_does_not_announce_a_scene_wait_when_no_video_is_indexed(window_factory, core, media, tmp_path):
    add(core, media, tmp_path, '바다.mkv', [1, 5])
    core.prepare_search()
    window = window_factory()
    window.show_search()
    page = search_page(window)
    wait_for(lambda: snapshot(page)['scenes']['indexed'] == 0 and core.scene_search_state().model_ready is True
             and not core.scene_search_state().searching)
    page.poll_scenes()
    changes = published(page)
    page.bridge.find('바다')
    assert wait_until(lambda: core.scene_search_state().query == '바다' and not core.scene_search_state().searching)
    page.poll_scenes()
    assert changes and all(change['results'] and not change['scenes']['preparing'] for change in changes)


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
    assert data['scenes'] == {'device': '', 'deviceNotice': '', 'failure': '', 'running': False, 'indexed': 0, 'preparing': False, 'truncated': False,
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
    assert data['scenes'] == {'line': '장면 상태를 읽지 못했습니다: 장면 저장소 고장', 'device': '', 'deviceNotice': '', 'failure': '', 'running': False,
                              'indexed': 0, 'preparing': False, 'truncated': False, 'limit': SCENE_RESULT_LIMIT}
    assert json.loads(page.bridge.stopScenes()) == {'ok': True}


def test_scenes_that_arrive_later_join_the_end_and_the_listed_results_stay_playable(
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
    key = old['results'][0]['key']
    assert key and old['selectedIndex'] == 0

    sent = len(changes)
    with monkeypatch.context() as patch:
        for fraction in (0.1, 0.2):
            patch.setattr(core, 'scene_index_status', lambda fraction=fraction: SceneIndexStatus('indexing', '나', fraction, 0))
            page.poll_scenes()
    assert ['10%' in change['scenes']['line'] or '20%' in change['scenes']['line'] for change in changes[sent:]] == [True, True]
    assert all(change['results'] == old['results'] for change in changes[sent:])

    index(core, exact)
    page.poll_scenes()
    wait_for(lambda: scene_rows(changes[-1]) == [(near.id, 4.0), (exact.id, 0.0)])
    fresh = snapshot(page)
    assert (fresh['results'][0], fresh['selectedIndex']) == (old['results'][0], 0)
    assert json.loads(page.bridge.select(fresh['results'][1]['key'])) == {'ok': True}
    assert snapshot(page)['selectedIndex'] == 1

    assert 'error' in json.loads(page.bridge.play('없는 결과'))
    assert 'error' in json.loads(page.bridge.select('없는 결과'))
    QApplication.processEvents()
    assert core.playback.session is None and snapshot(page)['selectedIndex'] == 1

    assert json.loads(page.bridge.play(key)) == {'ok': True}
    QApplication.processEvents()
    assert core.playback.session.video_id == near.id and core.playback.position == 2.0


def test_a_listed_scene_pushed_out_of_the_best_scenes_stays_listed_and_playable(
        window_factory, core, media, encoder, tmp_path):
    first = add(core, media, tmp_path, '가.mkv', [1, 1, 6, 1])
    index(core, first)
    core.prepare_search()
    window = window_factory()
    window.player_factory = Player
    window.show_search()
    page = search_page(window)
    changes = published(page)
    page.bridge.find('5')
    wait_for(lambda: scene_rows(changes[-1]) == [(first.id, 4.0)])
    key = changes[-1]['results'][0]['key']

    better = [add(core, media, tmp_path, f'나 {name}.mkv', [5] * 31) for name in '가나다라마바사아자차카타']
    index(core, *better)
    page.poll_scenes()
    wait_for(lambda: len(scene_rows(changes[-1])) == SCENE_RESULT_LIMIT + 1)
    assert first.id not in {result.video_id for result in core.scene_search_state().results}
    assert scene_rows(changes[-1])[0] == (first.id, 4.0) and changes[-1]['selectedIndex'] == 0
    assert json.loads(page.bridge.play(key)) == {'ok': True}
    QApplication.processEvents()
    assert core.playback.session.video_id == first.id


def test_a_new_query_starts_over_in_the_order_of_its_own_answer(window_factory, core, media, encoder, tmp_path):
    near = add(core, media, tmp_path, '가.mkv', [1, 1, 6, 1])
    exact = add(core, media, tmp_path, '나.mkv', [5, 1])
    index(core, near)
    core.prepare_search()
    window = window_factory()
    window.show_search()
    page = search_page(window)
    changes = published(page)
    page.bridge.find('5')
    wait_for(lambda: scene_rows(changes[-1]) == [(near.id, 4.0)])
    index(core, exact)
    page.poll_scenes()
    wait_for(lambda: scene_rows(changes[-1]) == [(near.id, 4.0), (exact.id, 0.0)])
    page.bridge.select(changes[-1]['results'][1]['key'])

    page.bridge.find('5 ')
    wait_for(lambda: scene_rows(changes[-1]) == [(exact.id, 0.0), (near.id, 4.0)])
    assert changes[-1]['selectedIndex'] == 0


def test_progress_line_shows_the_device_and_the_gpu_failure_notice_only_while_it_applies(open_window, core, monkeypatch):
    window = open_window()
    page = search_page(window)
    notice = 'GPU를 쓸 수 없어 CPU로 진행 중'
    line = "[...document.querySelectorAll('main[aria-label=\"검색\"] p[role=status]')].find(e => e.textContent.startsWith('장면 색인 중'))?.parentElement.textContent ?? ''"
    for status, device, noticed in ((SceneIndexStatus('indexing', '나', 0.1, device='gpu'), 'GPU', False),
                                    (SceneIndexStatus('indexing', '나', 0.2, device='cpu', gpu_failed=True), 'CPU', True),
                                    (SceneIndexStatus('indexing', '나', 0.3, device='cpu'), 'CPU', False)):
        monkeypatch.setattr(core, 'scene_index_status', lambda status=status: status)
        page.poll_scenes()
        wait_for(lambda: f'{status.fraction:.0%}' in js(window, line))
        text = js(window, line)
        assert (notice in text) is noticed and device in text.replace(notice, '')


def test_click_on_a_list_that_grew_underneath_plays_the_result_that_was_on_screen(
        open_window, core, media, encoder, tmp_path):
    near = add(core, media, tmp_path, '가.mkv', [1, 1, 6, 1])
    exact = add(core, media, tmp_path, '나.mkv', [5, 1])
    index(core, near)
    window = open_window(None)
    type_query(window, '5')
    wait_for(lambda: js(window, OPTIONS) == 1 and js(window, BUSY) == 'false')

    hold(window)
    index(core, exact)
    wait_for(lambda: len(page_of(window).results) == 2)
    assert js(window, OPTIONS) == 1
    click(window, '#search-result-0')
    wait_for(lambda: window.pages.currentWidget() is window.playback_page)
    assert core.playback.session.video_id == near.id and core.playback.position == 2.0


def test_scene_only_match_waits_for_scenes_instead_of_saying_no_results_and_then_takes_focus(
        open_window, core, media, encoder, tmp_path):
    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    index(core, sea)
    window = open_window(None)
    encoder.hold('5')
    typed = read(window, 'performance.now()')
    type_query(window, '5')
    press(window, Qt.Key.Key_Return)
    assert encoder.entered['5'].wait(5)
    wait_for(lambda: js(window, PENDING) == '장면 찾는 중…')
    text = js(window, PAGE_TEXT)
    assert '검색 결과가 없습니다' not in text and '검색 결과 0개' not in text
    assert js(window, BUSY) == 'true' and js(window, OPTIONS) == 0 and js(window, FOCUSED) == 'search-query'

    encoder.release['5'].set()
    wait_for(lambda: js(window, OPTIONS) == 1 and js(window, BUSY) == 'false')
    wait_for(lambda: js(window, FOCUSED) == 'search-results')
    assert '검색 결과 1개 (장면 1개)' in js(window, PAGE_TEXT)
    frames = frames_since(window, typed)
    assert frames and all('검색 결과가 없습니다' not in frame['text'] for frame in frames)

    type_query(window, '7')
    press(window, Qt.Key.Key_Return)
    wait_for(lambda: '검색 결과가 없습니다' in js(window, PAGE_TEXT) and js(window, BUSY) == 'false')
    assert js(window, FOCUSED) == 'search-query'


@pytest.mark.parametrize('key', [Qt.Key.Key_Return, Qt.Key.Key_Down])
def test_enter_or_down_pressed_while_scenes_are_still_being_searched_moves_focus_when_they_arrive(
        open_window, core, media, encoder, tmp_path, key):
    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    index(core, sea)
    window = open_window(None)
    encoder.hold('5')
    type_query(window, '5')
    wait_for(lambda: encoder.entered['5'].is_set())
    wait_for(lambda: js(window, PENDING) == '장면 찾는 중…')
    requests = read(window, 'window.__searchLog.sent.length')
    press(window, key)
    assert js(window, FOCUSED) == 'search-query' and js(window, OPTIONS) == 0

    encoder.release['5'].set()
    wait_for(lambda: js(window, OPTIONS) == 1 and js(window, BUSY) == 'false')
    wait_for(lambda: js(window, FOCUSED) == 'search-results')
    assert read(window, 'window.__searchLog.sent.length') == requests


def plain_title(result):
    return ''.join(part['text'] for part in result['title'])


class SceneLibraryReads:
    def __init__(self, core):
        self.core, self.videos = core, core.videos
        self.count, self.reading, self.go = 0, Event(), Event()
        self.go.set()
        core.videos = self.read

    def hold(self):
        self.go.clear()

    def read(self):
        if current_thread().name == 'scene-search':
            self.count += 1
            self.reading.set()
            assert self.go.wait(10)
        return self.videos()

    def restore(self):
        self.go.set()
        self.core.videos = self.videos


def scenes_settled(core):
    return wait_until(lambda: core.scene_search_state().model_ready is not None and not core.scene_search_state().searching)


def test_title_and_missing_file_of_a_listed_scene_that_changed_are_sent_again_under_the_same_key(
        window_factory, core, media, encoder, tmp_path):
    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    index(core, sea)
    core.prepare_search()
    core.add_watched_folder(tmp_path / 'videos')
    window = window_factory()
    window.show_search()
    page = search_page(window)
    changes = published(page)
    page.bridge.find('5')
    wait_for(lambda: scene_rows(changes[-1]) == [(sea.id, 4.0)])
    key = changes[-1]['results'][0]['key']
    assert plain_title(changes[-1]['results'][0]) == '바다' and not changes[-1]['results'][0]['missing']

    core.rename_video(sea.id, '파도')
    page.deactivated()
    page.activated()
    wait_for(lambda: plain_title(changes[-1]['results'][0]) == '파도')
    assert changes[-1]['results'][0]['key'] == key

    sea.locations[0].path.unlink()
    core.scan()
    assert core.video(sea.id).missing
    page.deactivated()
    page.activated()
    wait_for(lambda: changes[-1]['results'][0]['missing'])
    assert scene_rows(changes[-1]) == [(sea.id, 4.0)]
    assert json.loads(page.bridge.select(key)) == {'ok': True}


def test_finding_the_same_query_again_with_the_same_results_keeps_their_keys(window_factory, core, media, encoder, tmp_path):
    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    index(core, sea)
    core.prepare_search()
    window = window_factory()
    window.show_search()
    page = search_page(window)
    changes = published(page)
    page.bridge.find('5')
    wait_for(lambda: scene_rows(changes[-1]) == [(sea.id, 4.0)])
    old = snapshot(page)

    page.bridge.find('5')
    wait_for(lambda: not core.scene_search_state().searching)
    page.poll_scenes()
    again = snapshot(page)
    assert again['results'] == old['results']
    assert all(change['results'] == old['results'] for change in changes if scene_rows(change))
    assert json.loads(page.bridge.select(old['results'][0]['key'])) == {'ok': True}


def test_scene_whose_file_vanished_is_shown_as_missing_after_playing_it_failed_and_the_search_tab_is_shown_again(
        window_factory, core, media, encoder, tmp_path, monkeypatch):
    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    index(core, sea)
    core.prepare_search()
    failures = []
    monkeypatch.setattr(QMessageBox, 'critical', lambda *args: failures.append(args[2]))
    window = window_factory()
    window.player_factory = Player
    window.show_search()
    page = search_page(window)
    changes = published(page)
    page.bridge.find('5')
    wait_for(lambda: scene_rows(changes[-1]) == [(sea.id, 4.0)])
    data = snapshot(page)
    key = data['results'][0]['key']
    assert not data['results'][0]['missing']

    sea.locations[0].path.unlink()
    shell_change = window.web_host.change
    assert json.loads(page.bridge.play(key)) == {'ok': True}
    wait_for(lambda: failures)
    assert core.video(sea.id).missing and core.playback.session is None
    assert window.web_host.change == shell_change

    reads = SceneLibraryReads(core)
    try:
        window.web_host.show_page('library')
        window.show_search()
        wait_for(lambda: changes[-1]['results'] and changes[-1]['results'][0]['missing'])
        assert scenes_settled(core) and reads.count == 1
    finally:
        reads.restore()
    assert window.web_host.change == shell_change
    assert (changes[-1]['results'][0]['key'], scene_rows(changes[-1])) == (key, [(sea.id, 4.0)])


@pytest.mark.parametrize('second_request', ['while the first is running', 'after the first has finished'])
def test_opening_the_search_page_reads_the_library_for_scenes_once_and_not_before_it_is_opened(
        window_factory, core, media, encoder, tmp_path, monkeypatch, second_request):
    from my_video_manager.web_search_page import WebSearchPage

    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    index(core, sea)
    core.prepare_search()
    frontend_ready, hidden_page_ready = WebSearchPage.frontend_ready, Event()
    monkeypatch.setattr(WebSearchPage, 'frontend_ready', lambda page: (frontend_ready(page), hidden_page_ready.set()))
    reads = SceneLibraryReads(core)
    try:
        window = window_factory()
        wait_for(hidden_page_ready.is_set)
        assert not core.scene_search_state().searching and reads.count == 0

        page = search_page(window)
        refresh = page.refresh
        if second_request == 'while the first is running':
            reads.hold()
        else:
            page.refresh = lambda: scenes_settled(core) and refresh()
        window.show_search()
        reads.go.set()
        wait_for(lambda: core.scene_search_state().indexed == 1 and not core.scene_search_state().searching)
        assert reads.count == 1
    finally:
        reads.restore()


@pytest.mark.parametrize('first_read', ['still running', 'already finished'])
def test_returning_from_playback_reads_the_library_for_scenes_once_and_shows_what_changed(
        window_factory, core, media, encoder, tmp_path, first_read):
    sea = add(core, media, tmp_path, '바다.mkv', [1, 1, 5, 1])
    index(core, sea)
    core.prepare_search()
    window = window_factory()
    window.player_factory = Player
    window.show_search()
    page = search_page(window)
    changes = published(page)
    page.bridge.find('5')
    wait_for(lambda: scene_rows(changes[-1]) == [(sea.id, 4.0)])
    data = snapshot(page)
    assert json.loads(page.bridge.play(data['results'][0]['key'])) == {'ok': True}
    QApplication.processEvents()
    assert core.playback.session is not None and scenes_settled(core)
    core.rename_video(sea.id, '파도')

    reads, refresh = SceneLibraryReads(core), page.refresh
    try:
        if first_read == 'still running':
            reads.hold()
        else:
            page.refresh = lambda: scenes_settled(core) and refresh()
        window.back_to_list()
        reads.go.set()
        wait_for(lambda: not window.web_host.return_pending)
        wait_for(lambda: plain_title(changes[-1]['results'][0]) == '파도')
        assert scenes_settled(core) and reads.count == 1
    finally:
        page.refresh = refresh
        reads.restore()


def test_text_and_scene_limits_are_announced_separately_with_the_numbers_of_the_core(
        open_window, core, media, encoder, tmp_path, monkeypatch):
    videos = [add(core, media, tmp_path, f'영상 {name}.mkv', [5] * 31) for name in '가나다라마바사아자차카타']
    index(core, *videos)
    window = open_window(None)
    page = page_of(window)
    scene_notice = f'장면은 한 번에 가장 닮은 {SCENE_RESULT_LIMIT}개까지 찾습니다.'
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
        SearchResult(videos[0].id, '영상', 'note', f'메모 {number}', number) for number in range(SEARCH_LIMIT)), True))
    type_query(window, '05')
    wait_for(lambda: js(window, OPTIONS) == SEARCH_LIMIT + SCENE_RESULT_LIMIT and js(window, BUSY) == 'false')
    text = js(window, PAGE_TEXT)
    assert scene_notice in text and text_notice in text
    assert f'검색 결과 {SEARCH_LIMIT + SCENE_RESULT_LIMIT}개 (장면 {SCENE_RESULT_LIMIT}개)' in text

    type_query(window, '2')
    wait_for(lambda: js(window, OPTIONS) == SEARCH_LIMIT and js(window, BUSY) == 'false')
    text = js(window, PAGE_TEXT)
    assert scene_notice not in text and text_notice in text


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
exit_waits_for = sorted(thread.name for thread in threading.enumerate()
                        if thread is not threading.main_thread() and thread.is_alive() and not thread.daemon)
print(json.dumps({'close': time.monotonic() - started, 'exit_waits_for': exit_waits_for}), flush=True)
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
    assert result['exit_waits_for'] == [] and result['close'] < SCENE_SHUTDOWN_WAIT_SECONDS + SLOW_MACHINE_SLACK_SECONDS
    assert time.monotonic() - started < 90

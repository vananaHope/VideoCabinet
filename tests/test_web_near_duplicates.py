import json
import sqlite3
import threading
from pathlib import Path
from time import monotonic

import pytest
from PySide6.QtCore import QThreadPool

from qt_wait import wait_for
from test_library import video_file
from test_near_duplicates import EXACTLY_94, FRONT, Shelf
from test_web_library_page import window_factory  # noqa: F401
from my_video_manager.database import busy_timeout
from my_video_manager.duplicates import CleanupRequest
from my_video_manager.media import MediaCodecs, MediaInfo


@pytest.fixture
def shelf(tmp_path):
    shelf = Shelf(tmp_path)
    shelf.add('고화질', FRONT, size=900, pixels=(1920, 1080), copies=2)
    shelf.add('저화질', EXACTLY_94, size=400, pixels=(1280, 720))
    shelf.add('색인 안 함', None)
    return shelf


@pytest.fixture
def core(shelf):
    yield shelf.core
    shelf.core.close()


@pytest.fixture
def window(window_factory):  # noqa: F811
    window = window_factory()
    window.navigate_web_tab('folders')
    return window


@pytest.fixture
def bridge(window):
    return window.web_host.channel.registeredObjects()['folders']


@pytest.fixture
def results(bridge):
    results = []
    bridge.foldersNearDuplicatesFound.connect(lambda text: results.append(json.loads(text)))
    return results


@pytest.fixture
def calls(core, monkeypatch):
    calls, original = [], core.near_duplicates
    monkeypatch.setattr(core, 'near_duplicates', lambda **options: calls.append(threading.get_ident()) or original(**options))
    return calls


def ok(reply):
    return json.loads(reply) == {'ok': True}


def ask(bridge):
    assert ok(bridge.findNearDuplicates(json.loads(bridge.snapshot())['libraryChange']))


def find(bridge, results):
    before = len(results)
    ask(bridge)
    wait_for(lambda: len(results) > before)
    return results[-1]


def titles(result):
    return [[video['title'] for video in group['videos']] for group in result['found']['groups']]


def dismissal(ids, apart=None):
    return json.dumps(dict(videoIds=ids, apart=apart))


class Gate:
    def __init__(self, core, monkeypatch):
        self.entered, self.cancelled, self.release = threading.Event(), threading.Event(), threading.Event()
        original = core.near_duplicates

        def held(*, cancelled):
            monkeypatch.setattr(core, 'near_duplicates', original)
            result = original()
            self.entered.set()
            deadline = monotonic() + 30
            while not self.release.wait(0.01) and monotonic() < deadline:
                if cancelled():
                    self.cancelled.set()
                    break
            return result
        monkeypatch.setattr(core, 'near_duplicates', held)


def test_the_section_is_searched_in_the_background_only_when_asked(bridge, results, calls):
    json.loads(bridge.snapshot()), json.loads(bridge.duplicates())
    assert calls == []
    search = find(bridge, results)
    result = search['found']
    assert len(calls) == 1 and calls[0] != threading.get_ident()
    assert (result['compared'], result['unindexed'], search['error'], result['dismissals']) == (2, 1, '', [])
    group, = result['groups']
    first, second = group['videos']
    assert group['suggested'] == first['videoId']
    assert (first['title'], first['width'], first['height'], first['size'], first['bitrate'], first['format']) == (
        '고화질', 1920, 1080, 900, 72.0, 'Matroska')
    assert len(first['locations']) == 2 and [row['size'] for row in second['locations']] == [400]
    assert first['thumbnail'].startswith('mvm-thumb://video/')


def test_asking_again_for_the_same_library_does_not_start_over(bridge, core, results, monkeypatch):
    gate = Gate(core, monkeypatch)
    ask(bridge)
    assert gate.entered.wait(30)
    calls, original = [], core.near_duplicates
    monkeypatch.setattr(core, 'near_duplicates', lambda **options: calls.append(1) or original(**options))
    ask(bridge)
    gate.release.set()
    wait_for(lambda: len(results) == 1)
    assert calls == [] and not gate.cancelled.is_set()


@pytest.mark.parametrize('leave', ['section', 'tab', 'quit'])
def test_leaving_cancels_the_search_and_drops_its_result(bridge, window, core, results, monkeypatch, leave):
    gate = Gate(core, monkeypatch)
    ask(bridge)
    assert gate.entered.wait(30)
    started = monotonic()
    if leave == 'section':
        bridge.stopNearDuplicates()
    elif leave == 'tab':
        window.navigate_web_tab('library')
    else:
        window.wait_for_database_workers()
        assert monotonic() - started < 5
    assert gate.cancelled.wait(30)
    window.wait_for_database_workers()
    wait_for(lambda: window.web_host.isVisible())
    assert results == []


def test_a_search_cut_by_leaving_the_tab_resumes_once(bridge, window, core, results, monkeypatch):
    gate = Gate(core, monkeypatch)
    ask(bridge)
    assert gate.entered.wait(30)
    window.navigate_web_tab('library')
    window.navigate_web_tab('folders')
    wait_for(lambda: len(results) == 1)
    assert titles(results[0]) == [['고화질', '저화질']]


def test_returning_to_the_tab_does_not_search_again(bridge, window, results, calls):
    find(bridge, results)
    window.navigate_web_tab('library')
    window.navigate_web_tab('folders')
    bridge.snapshot()
    window.wait_for_database_workers()
    assert len(calls) == 1


def test_a_library_changed_while_away_is_searched_once_when_the_page_asks(bridge, window, shelf, core, results, calls, monkeypatch):
    gate = Gate(core, monkeypatch)
    ask(bridge)
    assert gate.entered.wait(30)
    calls.clear()
    window.navigate_web_tab('library')
    shelf.add('떠난 사이', FRONT, size=100, pixels=(640, 360))
    window.library_page.refresh()
    window.navigate_web_tab('folders')
    QThreadPool.globalInstance().waitForDone()
    ask(bridge)
    wait_for(lambda: results)
    assert titles(results[0]) == [['고화질', '저화질', '떠난 사이']] and len(calls) == 1


@pytest.mark.parametrize('closed', [False, True])
def test_a_request_that_arrives_after_leaving_waits_for_the_return(bridge, window, results, calls, closed):
    find(bridge, results)
    window.library_page.refresh()
    change = json.loads(bridge.snapshot())['libraryChange']
    window.navigate_web_tab('library')
    bridge.findNearDuplicates(change)
    window.web_host.controllers['folders'].deactivated()
    QThreadPool.globalInstance().waitForDone()
    assert len(calls) == 1
    if closed:
        bridge.stopNearDuplicates()
    window.navigate_web_tab('folders')
    QThreadPool.globalInstance().waitForDone()
    assert len(calls) == (1 if closed else 2)


def test_an_old_result_does_not_replace_the_one_after_a_dismissal(bridge, core, results, monkeypatch):
    group, = find(bridge, results)['found']['groups']
    gate = Gate(core, monkeypatch)
    ask(bridge)
    assert gate.entered.wait(30)
    assert ok(bridge.dismissNearDuplicates(dismissal([video['videoId'] for video in group['videos']])))
    assert gate.cancelled.wait(30)
    wait_for(lambda: len(results) == 2)
    assert results[1]['found']['groups'] == [] and len(results[1]['found']['dismissals']) == 1
    assert results[1]['generation'] > results[0]['generation']


def test_a_failure_is_told_and_can_be_tried_again(bridge, core, results, monkeypatch):
    original = core.near_duplicates

    def broken(*, cancelled):
        raise sqlite3.OperationalError('장면 색인을 읽지 못했습니다')
    monkeypatch.setattr(core, 'near_duplicates', broken)
    failed = find(bridge, results)
    assert failed['error'] == '장면 색인을 읽지 못했습니다' and failed['found'] is None
    assert 'groups' in json.loads(bridge.duplicates())
    monkeypatch.setattr(core, 'near_duplicates', original)
    assert titles(find(bridge, results)) == [['고화질', '저화질']]


def test_searching_is_told_from_start_to_just_before_the_result(bridge, core, results, monkeypatch):
    events = []
    bridge.foldersNearDuplicatesSearching.connect(events.append)
    bridge.foldersNearDuplicatesFound.connect(lambda text: events.append('결과'))
    gate = Gate(core, monkeypatch)
    ask(bridge)
    assert gate.entered.wait(30)
    assert 'error' in json.loads(bridge.dismissNearDuplicates(''))
    assert events == [True]
    gate.release.set()
    wait_for(lambda: results)
    assert events == [True, False, '결과']


def test_dismissing_and_restoring_search_again(bridge, shelf, results):
    shelf.add('셋째', FRONT, size=100, pixels=(640, 360))
    group, = find(bridge, results)['found']['groups']
    first, second, third = (video['videoId'] for video in group['videos'])
    assert ok(bridge.dismissNearDuplicates(dismissal([first, second, third], apart=third)))
    wait_for(lambda: len(results) == 2)
    assert titles(results[-1]) == [['고화질', '저화질']]
    row, = results[-1]['found']['dismissals']
    assert [(video['title'], video['excluded'], video['missing']) for video in row['videos']] == [
        ('고화질', False, False), ('셋째', False, False), ('저화질', False, False)]
    assert ok(bridge.dismissNearDuplicates(dismissal([first, second])))
    wait_for(lambda: len(results) == 3)
    assert titles(results[-1]) == [] and len(results[-1]['found']['dismissals']) == 2

    assert ok(bridge.restoreNearDuplicates(row['dismissedAt']))
    wait_for(lambda: len(results) == 4)
    assert titles(results[-1]) == [['고화질', '저화질', '셋째']]
    assert 'error' in json.loads(bridge.restoreNearDuplicates(row['dismissedAt']))


def test_refused_dismissals_reach_the_screen_and_save_nothing(bridge, core, results):
    group, = find(bridge, results)['found']['groups']
    first, second = (video['videoId'] for video in group['videos'])
    for broken in ('', 'null', '[]', '{}', dismissal('x'), dismissal(['1', '2']), dismissal([first]), dismissal([first, first]),
                   dismissal([first, 999]), dismissal([first, second], apart='x'), dismissal([first, second], apart=999),
                   dismissal([first, True]), dismissal([first, second], apart=True)):
        assert 'error' in json.loads(bridge.dismissNearDuplicates(broken)), broken
    other = sqlite3.connect(core.database, isolation_level=None)
    other.execute('BEGIN IMMEDIATE')
    try:
        with busy_timeout(0.05):
            assert 'locked' in json.loads(bridge.dismissNearDuplicates(dismissal([first, second])))['error']
    finally:
        other.close()
    assert len(results) == 1
    again = find(bridge, results)
    assert again['found'] == results[0]['found'] and again['found']['dismissals'] == []


def test_dismissing_works_during_a_scan(bridge, window, shelf, core, results, monkeypatch):
    group, = find(bridge, results)['found']['groups']
    keep, discard = (Path(location['path']) for location in group['videos'][0]['locations'])
    core.add_watched_folder(shelf.folder / 'videos0')
    video_file(shelf.folder / 'videos0', '새 영상.mkv', b'new')
    entered, release = threading.Event(), threading.Event()

    def read(path):
        entered.set()
        assert release.wait(30)
        return MediaInfo(100.0, 'matroska')
    monkeypatch.setattr(shelf.media, 'read', read)
    window.scan()
    assert entered.wait(30)
    try:
        with pytest.raises(ValueError, match='검사 중입니다'):
            core.clean_duplicates(CleanupRequest(group['videos'][0]['videoId'], (keep,), (discard,)))
        assert ok(bridge.dismissNearDuplicates(dismissal([video['videoId'] for video in group['videos']])))
        wait_for(lambda: results[-1]['found']['dismissals'])
        assert ok(bridge.restoreNearDuplicates(results[-1]['found']['dismissals'][0]['dismissedAt']))
        wait_for(lambda: titles(results[-1]) == [['고화질', '저화질']])
        assert window.worker is not None
    finally:
        release.set()
    wait_for(lambda: window.worker is None)


def test_codecs_are_read_only_for_the_expanded_group(bridge, shelf, results):
    probed, events = [], []
    shelf.media.read_codecs = lambda path, *, cancellation: probed.append(path) or MediaCodecs('hevc', ('aac',))
    bridge.foldersCodecRead.connect(lambda text: events.append(json.loads(text)))
    group, = find(bridge, results)['found']['groups']
    assert probed == []
    assert ok(bridge.expandNearDuplicate(json.dumps([video['videoId'] for video in group['videos']])))
    wait_for(lambda: len(events) == 3)
    assert [(event['videoId'], event['path']) for event in events] == [
        (video['videoId'], location['path']) for video in sorted(group['videos'], key=lambda video: video['videoId'])
        for location in video['locations']]
    assert {(event['state'], event['video'], event['audio']) for event in events} == {('read', 'HEVC', 'AAC')}
    assert len(results) == 1
    for broken in ('', '{}', '[]', '["1", "2"]', '[999, 1000]'):
        assert 'error' in json.loads(bridge.expandNearDuplicate(broken)), broken

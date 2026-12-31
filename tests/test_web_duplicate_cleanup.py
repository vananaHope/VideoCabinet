from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from time import monotonic

import pytest

from qt_wait import wait_for
from test_duplicate_cleanup import SRT, Media, Trash, scan, write
from test_web_library_page import window_factory  # noqa: F401
from my_video_manager.core import AppCore
from my_video_manager.database import busy_timeout
from my_video_manager.media import MediaCodecs


@pytest.fixture
def media():
    return Media()


@pytest.fixture
def trash(tmp_path):
    return Trash(tmp_path / 'trash')


@pytest.fixture
def core(tmp_path, media, trash):
    core = AppCore(media=media, clock=lambda: datetime(2026, 12, 29, tzinfo=timezone.utc),
                   database=tmp_path / 'data/library.sqlite3', trash=trash)
    for name in ('a.mkv', 'sub/b.mkv', 'sub/c.mkv'):
        write(tmp_path / 'videos' / name)
    write(tmp_path / 'videos/only.mkv', '하나뿐')
    scan(core, tmp_path / 'videos')
    return core


@pytest.fixture
def window(window_factory):
    window = window_factory()
    window.navigate_web_tab('folders')
    return window


@pytest.fixture
def bridge(window):
    return window.web_host.channel.registeredObjects()['folders']


def snapshot(bridge):
    return json.loads(bridge.snapshot())


def groups(bridge):
    return json.loads(bridge.duplicates())['groups']


def request(group, keep, disconnects=()):
    return json.dumps(dict(videoId=group['videoId'], keep=keep, disconnects=list(disconnects),
                           discard=[row['path'] for row in group['locations'] if row['path'] not in keep]))


def codec_events(bridge):
    events = []
    bridge.foldersCodecRead.connect(lambda text: events.append(json.loads(text)))
    return events


def test_section_gives_the_count_first_and_the_groups_on_request(bridge, core, tmp_path, monkeypatch):
    calls = []
    original = core.duplicate_groups
    monkeypatch.setattr(core, 'duplicate_groups', lambda: calls.append(1) or original())
    state = snapshot(bridge)
    assert state['duplicateCount'] == 1 and state['cleaning'] is False and state['cleanup'] is None
    assert calls == []
    group, = groups(bridge)
    assert calls == [1]
    root = tmp_path / 'videos'
    assert [row['path'] for row in group['locations']] == [str(root / name) for name in ('a.mkv', 'sub/b.mkv', 'sub/c.mkv')]
    assert group['keep'] == str(root / 'a.mkv')
    assert (group['width'], group['height'], group['format'], group['duration']) == (1920, 1080, 'Matroska', 100)
    assert group['thumbnail'].startswith('mvm-thumb://video/')


def test_sizes_that_are_not_recorded_stay_unknown(bridge, core):
    with closing(sqlite3.connect(core.database)) as db, db:
        db.execute('UPDATE locations SET size=NULL')
    group, = groups(bridge)
    assert [row['size'] for row in group['locations']] == [None] * 3 and group['bitrate'] is None


def test_codecs_arrive_only_for_the_expanded_group(bridge, media, core, tmp_path):
    events = codec_events(bridge)
    group, = groups(bridge)
    assert media.probed == []
    second, third = tmp_path / 'videos/sub/b.mkv', tmp_path / 'videos/sub/c.mkv'
    media.codecs[tmp_path / 'videos/a.mkv'] = MediaCodecs('hevc', ('dts', 'ac3'))
    media.codecs[second] = RuntimeError('moov atom not found')
    third.unlink()
    assert json.loads(bridge.expandDuplicate(group['videoId'])) == {'ok': True}
    wait_for(lambda: len(events) == 3)
    assert [(event['state'], event['video'], event['audio'], event['message']) for event in events] == [
        ('read', 'HEVC', 'DTS, AC3', ''), ('failed', '', '', 'moov atom not found'), ('missing', '', '', '')]
    assert {event['videoId'] for event in events} == {group['videoId']}
    assert 'error' in json.loads(bridge.expandDuplicate(99999))


@pytest.mark.parametrize('leave', ['collapse', 'tab', 'quit'])
def test_leaving_the_expanded_group_cancels_reading(bridge, window, media, leave):
    events, group = codec_events(bridge), groups(bridge)[0]
    entered, cancelled = threading.Event(), threading.Event()

    def blocked(cancellation):
        entered.set()
        if cancellation.wait(30):
            cancelled.set()

    for row in group['locations']:
        media.codecs[Path(row['path'])] = blocked
    bridge.expandDuplicate(group['videoId'])
    assert entered.wait(30)
    if leave == 'collapse':
        bridge.collapseDuplicate()
    elif leave == 'tab':
        window.navigate_web_tab('library')
    else:
        window.wait_for_database_workers()
    assert cancelled.wait(30)
    assert events == []
    if leave == 'tab':
        media.codecs.clear()
        window.navigate_web_tab('folders')
        wait_for(lambda: len(events) == 3)


def test_quitting_does_not_wait_for_a_reading_that_ignores_cancellation(bridge, window, media):
    group, entered, release = groups(bridge)[0], threading.Event(), threading.Event()

    def stuck(cancellation):
        entered.set()
        release.wait(30)

    media.codecs[Path(group['locations'][0]['path'])] = stuck
    bridge.expandDuplicate(group['videoId'])
    assert entered.wait(30)
    try:
        started = monotonic()
        window.wait_for_database_workers()
        assert monotonic() - started < 5
    finally:
        release.set()


def test_clean_runs_in_the_background_and_updates_every_view(bridge, window, core, trash):
    group, = groups(bridge)
    states, threads = [], []
    bridge.foldersChanged.connect(lambda text: states.append(json.loads(text)))
    trash.before = lambda path: threads.append(threading.get_ident())
    keep = [group['locations'][1]['path']]
    change = snapshot(bridge)['libraryChange']

    assert json.loads(bridge.cleanDuplicate(request(group, keep))) == {'ok': True}
    assert states[-1]['cleaning'] and states[-1]['scanning']
    wait_for(lambda: window.worker is None)

    assert threads and threading.get_ident() not in threads and len(trash) == 2
    state = snapshot(bridge)
    assert state['cleaning'] is False and state['scanning'] is False
    assert state['duplicateCount'] == 0 and groups(bridge) == []
    assert state['libraryChange'] > change
    cleanup = state['cleanup']
    assert cleanup['moved'] == 2 and cleanup['failures'] == [] and cleanup['error'] == ''
    assert cleanup['movedBytes'] == 2 * group['locations'][0]['size']
    assert state['report'] == states[0]['report']
    card, = (video for video in window.library_page.payload()['videos'] if video['id'] == group['videoId'])
    assert card['locationCount'] == 1

    assert json.loads(bridge.dismissCleanup(cleanup['revision'])) == {'ok': True}
    assert snapshot(bridge)['cleanup'] is None


def test_partial_failure_is_reported_per_path_and_the_group_stays(bridge, window, core, trash, tmp_path):
    group, = groups(bridge)
    locked = tmp_path / 'videos/sub/c.mkv'
    trash.refused[locked] = '다른 프로그램이 파일을 쓰고 있습니다.'
    bridge.cleanDuplicate(request(group, [group['keep']]))
    wait_for(lambda: window.worker is None)
    cleanup = snapshot(bridge)['cleanup']
    assert cleanup['moved'] == 1
    assert cleanup['failures'] == [dict(path=str(locked), message='다른 프로그램이 파일을 쓰고 있습니다.')]
    left, = groups(bridge)
    assert [row['path'] for row in left['locations']] == [group['keep'], str(locked)]


@pytest.mark.parametrize('tab, message', [('folders', ''), ('library', '복사본 2개를 휴지통으로 옮겼습니다')])
def test_the_result_is_told_once_wherever_the_user_is(bridge, window, tab, message):
    group, = groups(bridge)
    window.navigate_web_tab(tab)
    bridge.cleanDuplicate(request(group, [group['keep']]))
    wait_for(lambda: window.worker is None)
    assert window.statusBar().currentMessage() == message
    assert snapshot(bridge)['cleanup']['message'] == '복사본 2개를 휴지통으로 옮겼습니다'


def test_a_copy_moved_but_not_recorded_is_told_apart(bridge, window, core, trash):
    group, = groups(bridge)
    other = sqlite3.connect(core.database, isolation_level=None, check_same_thread=False)
    trash.before = lambda path: other.in_transaction or other.execute('BEGIN IMMEDIATE')
    clean = core.clean_duplicates

    def quickly(chosen):
        with busy_timeout(0.05):
            result = clean(chosen)
        other.execute('ROLLBACK')
        return result
    core.clean_duplicates = quickly
    bridge.cleanDuplicate(request(group, [group['keep']]))
    wait_for(lambda: window.worker is None)
    other.close()

    cleanup = snapshot(bridge)['cleanup']
    assert cleanup['message'] == '복사본 2개를 휴지통으로 옮겼습니다 · 2개는 라이브러리에 기록하지 못했습니다'
    assert cleanup['moved'] == 2 and len(cleanup['failures']) == 2


def test_refusals_reach_the_screen(bridge, window, core, trash, tmp_path):
    group, = groups(bridge)
    first, second, third = (row['path'] for row in group['locations'])
    for broken in ('', '[]', '{}', '{"videoId": "x", "keep": [], "discard": [], "disconnects": []}', 'null',
                   json.dumps(dict(videoId=group['videoId'], keep=[first], discard=[second, third])),
                   json.dumps(dict(videoId=group['videoId'], keep=[], discard=[first, second, third], disconnects=[])),
                   json.dumps(dict(videoId=group['videoId'], keep=[first], discard=[second, third], disconnects='x')),
                   json.dumps(dict(videoId=group['videoId'], keep=[first], discard=[1, 2], disconnects=[]))):
        assert 'error' in json.loads(bridge.cleanDuplicate(broken)), broken
    assert window.worker is None

    core.playback.start(group['videoId'], 0)
    assert json.loads(bridge.cleanDuplicate(request(group, [first]))) == {'ok': True}
    wait_for(lambda: window.worker is None)
    assert '재생 중인 영상' in snapshot(bridge)['cleanup']['error']
    core.playback.end()

    outside = json.dumps(dict(videoId=group['videoId'], keep=[first], disconnects=[],
                              discard=[second, str(tmp_path / 'videos/only.mkv')]))
    bridge.cleanDuplicate(outside)
    wait_for(lambda: window.worker is None)
    assert '복사본 목록이 바뀌었습니다' in snapshot(bridge)['cleanup']['error']
    assert len(trash) == 0 and groups(bridge) == [group]


def test_a_confirmation_that_did_not_show_a_subtitle_is_refused(bridge, window, trash):
    group, = groups(bridge)
    first, second, third = (row['path'] for row in group['locations'])
    subtitle = str(write(Path(second).with_suffix('.srt'), SRT))
    change = snapshot(bridge)['libraryChange']

    bridge.cleanDuplicate(request(group, [first]))
    wait_for(lambda: window.worker is None)

    state = snapshot(bridge)
    assert '끊길 자막이 확인한 것과 달라' in state['cleanup']['error'] and len(trash) == 0
    assert state['libraryChange'] > change
    group, = groups(bridge)
    assert [row['subtitlesIfKept'] for row in group['locations']] == [[], [subtitle], []]

    bridge.cleanDuplicate(request(group, [first], [subtitle]))
    wait_for(lambda: window.worker is None)
    assert snapshot(bridge)['cleanup']['moved'] == 2 and len(trash) == 2 and Path(subtitle).exists()


def test_cleanup_and_scan_lock_each_other(bridge, window, core, trash, media):
    group, = groups(bridge)
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        assert release.wait(30)
        return core.scan()

    window.scan(operation=blocked)
    assert entered.wait(30)
    try:
        assert '검사가 끝난 뒤' in json.loads(bridge.cleanDuplicate(request(group, [group['keep']])))['error']
        assert '검사가 끝난 뒤' in window.tray.quit_blocker()
    finally:
        release.set()
    wait_for(lambda: window.worker is None)

    entered.clear()
    release.clear()
    trash.before = lambda path: (entered.set(), release.wait(30))
    bridge.cleanDuplicate(request(group, [group['keep']]))
    assert entered.wait(30)
    try:
        assert 'error' in json.loads(bridge.action('scan', ''))
        assert '중복 정리가 끝난 뒤' in window.tray.quit_blocker()
        assert snapshot(bridge)['cleaning'] and groups(bridge)
    finally:
        release.set()
    wait_for(lambda: window.worker is None)
    assert len(trash) == 2 and window.tray.quit_blocker() == ''


def test_a_new_cleanup_replaces_the_previous_report(bridge, window, core, trash, tmp_path):
    group, = groups(bridge)
    trash.refused[tmp_path / 'videos/sub/c.mkv'] = '쓰는 중'
    bridge.cleanDuplicate(request(group, [group['keep']]))
    wait_for(lambda: window.worker is None)
    revision = snapshot(bridge)['cleanup']['revision']
    trash.refused.clear()
    group, = groups(bridge)
    bridge.cleanDuplicate(request(group, [group['keep']]))
    assert snapshot(bridge)['cleanup'] is None
    wait_for(lambda: window.worker is None)
    bridge.dismissCleanup(revision)
    assert snapshot(bridge)['cleanup']['moved'] == 1


def test_statistics_counts_copies_and_opens_the_section(window, core):
    from test_web_statistics import state
    group, = core.duplicate_groups()
    host = window.web_host
    host.bridge.ready()
    statistics, folders = host.controllers['statistics'], host.controllers['folders']
    folders.bridge.ready()
    requested = []
    folders.bridge.foldersFocusRequested.connect(requested.append)
    window.navigate_web_tab('statistics')
    wait_for(lambda: state(statistics)['result'] is not None and not state(statistics)['loading'])
    assert state(statistics)['result']['inventory']['duplicate_video_count'] == 1 == core.duplicate_video_count()
    assert json.loads(statistics.bridge.openDuplicates()) == {'ok': True}
    wait_for(lambda: host.active_tab == 'folders' and bool(requested))
    assert requested[-1] == 'folders-duplicates'
    core.exclude_video(group.video_id)
    assert core.statistics_dashboard(30).inventory.duplicate_video_count == 0

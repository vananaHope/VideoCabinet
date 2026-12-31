import json
import sqlite3
import threading

import pytest

from qt_wait import wait_for
from test_duplicate_cleanup import SRT, write
from test_near_duplicate_cleanup import Shelf, highlight, transcribe, watch
from test_near_duplicates import scene
from test_web_library_page import window_factory  # noqa: F401


@pytest.fixture
def shelf(tmp_path):
    return Shelf(tmp_path)


@pytest.fixture
def core(shelf):
    yield shelf.core
    shelf.core.close()


@pytest.fixture
def group(shelf):
    keep, second, third = shelf.add('원본'), shelf.add('둘째', duration=102.5, places=('a/둘째.mkv', 'b/둘째.mkv')), shelf.add('셋째')
    for tag in ('강의', '여행'):
        shelf.core.add_video_tag(second, tag)
    shelf.core.add_video_tag(keep, '강의')
    highlight(shelf, keep, 10)
    highlight(shelf, second, 11, note='메모')
    highlight(shelf, third, 50)
    watch(shelf, third, 30)
    transcribe(shelf, second, 'one', 'two')
    return keep, second, third


@pytest.fixture
def window(core, group, window_factory):  # noqa: F811
    window = window_factory()
    window.navigate_web_tab('folders')
    return window


@pytest.fixture
def bridge(window):
    return window.web_host.channel.registeredObjects()['folders']


@pytest.fixture
def previews(bridge):
    previews = []
    bridge.foldersNearCleanupPreviewed.connect(lambda text: previews.append(json.loads(text)))
    return previews


def choice(keep, *discard):
    return dict(videoIds=[keep, *discard], keep=keep)


def preview(bridge, previews, *videos):
    before = len(previews)
    assert json.loads(bridge.previewNearCleanup(json.dumps(choice(*videos)))) == {'ok': True}
    wait_for(lambda: len(previews) > before)
    return previews[-1]


def clean(bridge, window, videos, token):
    assert json.loads(bridge.cleanNearDuplicates(json.dumps(dict(choice(*videos), token=token)))) == {'ok': True}
    wait_for(lambda: window.worker is None)
    return json.loads(bridge.snapshot())['cleanup']


def test_the_confirmation_shows_what_the_cleanup_then_does(bridge, window, core, shelf, group, previews):
    subtitle = write(shelf.videos / 'a/둘째.ko.srt', SRT)
    core.scan()
    answer = preview(bridge, previews, *group)
    keep, second, third = group
    assert (answer['videoIds'], answer['keep'], answer['error']) == ([keep, second, third], keep, '')
    shown = answer['preview']
    root = shelf.videos
    assert shown['files'] == [dict(path=str(root / name), size=100) for name in ('a/둘째.mkv', 'b/둘째.mkv', '셋째.mkv')]
    assert (shown['tags'], shown['newHighlights'], shown['enrichedHighlights'], shown['viewings']) == (1, 1, 1, 2)
    assert shown['subtitles'] == [dict(kind='원어 자막', lines=2, translated=2)]
    assert shown['series'] is None
    assert shown['disconnects'] == [str(subtitle)] and shown['lengthsDiffer'] is True

    change, viewings = json.loads(bridge.snapshot())['libraryChange'], len(core.viewings(keep))
    report = clean(bridge, window, group, shown['token'])
    assert report['message'] == '유사 영상 2편을 원본에 합치고 파일 3개를 휴지통으로 옮겼습니다'
    assert (report['moved'], report['movedBytes'], report['failures'], report['videos'], report['error']) == (3, 300, [], [], '')
    state = json.loads(bridge.snapshot())
    assert state['libraryChange'] > change and {row['id'] for row in state['excluded']} == {second, third}
    card, = window.library_page.payload()['videos']
    assert card['id'] == keep and [tag.name for tag in core.video_tags(keep)] == ['강의', '여행']
    assert len(core.highlights(keep)) == 2 and len(core.viewings(keep)) == viewings + 2 and len(core.transcript(keep).lines) == 2


def test_the_preview_is_calculated_off_the_screen_thread(bridge, core, group, previews, monkeypatch):
    threads, original = [], core.preview_near_duplicate_cleanup
    monkeypatch.setattr(core, 'preview_near_duplicate_cleanup',
                        lambda choice: threads.append(threading.get_ident()) or original(choice))
    preview(bridge, previews, *group)
    assert threads and threading.get_ident() not in threads


def test_only_the_last_asked_preview_arrives(bridge, window, core, group, previews, monkeypatch):
    keep, second, third = group
    entered, release, original = threading.Event(), threading.Event(), core.preview_near_duplicate_cleanup

    def held(choice):
        entered.set()
        assert release.wait(30)
        return original(choice)
    monkeypatch.setattr(core, 'preview_near_duplicate_cleanup', held)
    bridge.previewNearCleanup(json.dumps(choice(keep, second, third)))
    assert entered.wait(30)
    monkeypatch.setattr(core, 'preview_near_duplicate_cleanup', original)
    assert preview(bridge, previews, second, keep, third)['keep'] == second
    release.set()
    bridge.previewNearCleanup(json.dumps(choice(third, keep, second)))
    assert json.loads(bridge.stopNearCleanupPreview()) == {'ok': True}
    window.wait_for_database_workers()
    wait_for(lambda: window.web_host.isVisible())
    assert [answer['keep'] for answer in previews] == [second]


def test_a_preview_that_fails_says_why(bridge, core, group, previews):
    core.exclude_video(group[1])
    answer = preview(bridge, previews, *group)
    assert answer['preview'] is None and '다시 확인' in answer['error']


def test_files_that_could_not_be_moved_leave_their_video_apart(bridge, window, core, shelf, group, previews):
    stuck = shelf.videos / 'b/둘째.mkv'
    shelf.trash.refused[stuck] = '다른 프로그램이 쓰고 있습니다.'
    report = clean(bridge, window, group, preview(bridge, previews, *group)['preview']['token'])
    assert report['message'] == '유사 영상 1편을 원본에 합치고 파일 2개를 휴지통으로 옮겼습니다 · 1편은 합치지 않았습니다'
    left, = report['videos']
    assert left['title'] == '둘째' and left['moved'] == [str(shelf.videos / 'a/둘째.mkv')]
    assert left['failures'] == [dict(path=str(stuck), message='다른 프로그램이 쓰고 있습니다.')]
    assert '다시 정리하면' in left['message'] and report['failures'] == []


def test_a_moved_file_that_was_not_recorded_is_not_told_as_left(bridge, window, core, shelf, group, previews):
    moved, stuck = shelf.videos / 'a/둘째.mkv', shelf.videos / 'b/둘째.mkv'
    shelf.trash.refused[stuck] = '다른 프로그램이 쓰고 있습니다.'
    token = preview(bridge, previews, *group)['preview']['token']
    with sqlite3.connect(core.database) as db:
        db.execute(f"""CREATE TRIGGER broken BEFORE DELETE ON locations WHEN OLD.path = '{moved}'
            BEGIN SELECT RAISE(ABORT, '디스크 오류'); END""")
    db.close()
    left, = clean(bridge, window, group, token)['videos']
    assert left['moved'] == [str(moved)] and [failure['path'] for failure in left['failures']] == [str(stuck)]
    unrecorded, = left['unrecorded']
    assert unrecorded['path'] == str(moved) and '다시 검사' in unrecorded['message'] and '다시 검사' in left['message']


def test_records_that_changed_while_the_files_moved_are_told(bridge, window, core, shelf, group, previews):
    keep, second, _ = group
    token = preview(bridge, previews, *group)['preview']['token']
    shelf.trash.after = lambda path: path.name == '둘째.mkv' and core.add_video_tag(second, f'나중 {path.parent.name}')
    report = clean(bridge, window, group, token)
    assert report['message'] == ('유사 영상 2편을 원본에 합치고 파일 3개를 휴지통으로 옮겼습니다'
                                 ' · 1편은 확인한 것과 다르게 합쳤습니다')
    told, = report['videos']
    assert (told['title'], told['moved'], told['failures']) == ('둘째', [], [])
    assert '확인한 것과 다르게' in told['message'] and told['message'].endswith('바뀐 것: 태그')


def test_a_video_whose_records_changed_before_its_turn_is_told(bridge, window, core, shelf, group, previews):
    token = preview(bridge, previews, *group)['preview']['token']
    shelf.trash.preparing = lambda path: core.add_video_tag(group[2], '나중 태그')
    stopped, = clean(bridge, window, group, token)['videos']
    assert stopped['title'] == '셋째' and stopped['message'].endswith('바뀐 것: 태그')
    assert '다시 확인' in stopped['message'] and (shelf.videos / '셋째.mkv').is_file()


def test_the_confirmation_shows_inherited_series_and_transfers_it(bridge, window, core, shelf, group, previews):
    keep, second, third = group
    ep0 = shelf.add('프롤로그', look=scene(0, 1))
    ep1 = shelf.add('첫편', look=scene(0, 2))
    ep3 = shelf.add('셋째편', look=scene(0, 3))
    series = core.create_series('강좌 묶음', (ep0, ep1, second, ep3))
    core.exclude_video(ep0)

    answer = preview(bridge, previews, *group)
    assert answer['preview']['series'] == dict(name='강좌 묶음', episode=2)

    report = clean(bridge, window, group, answer['preview']['token'])
    assert (report['videos'], report['error']) == ([], '')
    inherited = core.series_for_video(keep)
    assert inherited is not None and inherited.id == series.id and inherited.video_ids == (ep1, keep, ep3)
    assert core.series_for_video(second) is None


def test_the_confirmation_omits_series_when_the_original_already_has_one(bridge, core, shelf, group, previews):
    keep, second, _ = group
    own_other = shelf.add('원본짝', look=scene(0, 1))
    discard_other = shelf.add('버림짝', look=scene(0, 2))
    core.create_series('원본 시리즈', (keep, own_other))
    core.create_series('버릴 시리즈', (discard_other, second))

    answer = preview(bridge, previews, *group)
    assert answer['preview']['series'] is None


@pytest.mark.parametrize('when', ['preparing', 'after'])
def test_series_changes_before_or_after_moving_report_series_membership(bridge, window, core, shelf, group, previews, when):
    keep, _, third = group
    ep1 = shelf.add('첫편', look=scene(0, 1))
    created = core.create_series('원래 시리즈', (ep1, third))
    token = preview(bridge, previews, *group)['preview']['token']

    setattr(shelf.trash, when, lambda path: path.name == '셋째.mkv'
            and core.update_series(created.id, name='바뀐 시리즈', video_ids=(ep1, third)))
    report = clean(bridge, window, group, token)
    told, = report['videos']
    assert told['title'] == '셋째' and told['message'].endswith('바뀐 것: 시리즈 소속')
    if when == 'preparing':
        assert '다시 확인' in told['message'] and (shelf.videos / '셋째.mkv').is_file()
        assert core.series_for_video(keep) is None
    else:
        assert '확인한 것과 다르게' in report['message'] and '확인한 것과 다르게' in told['message']
        assert core.series_for_video(keep).name == '바뀐 시리즈'


def test_a_merge_that_could_not_be_saved_tells_how_to_recover(bridge, window, core, shelf, group, previews):
    token = preview(bridge, previews, *group)['preview']['token']
    with sqlite3.connect(core.database) as db:
        db.execute(f"""CREATE TRIGGER broken BEFORE UPDATE OF excluded ON videos WHEN NEW.id = {group[1]}
            BEGIN SELECT RAISE(ABORT, '디스크 오류'); END""")
    db.close()
    report = clean(bridge, window, group, token)
    failed, = report['videos']
    assert failed['title'] == '둘째' and len(failed['moved']) == 2 and failed['failures'] == []
    for part in ('디스크 오류', '휴지통에서', '다시 검사'):
        assert part in failed['message']
    assert (report['moved'], report['movedBytes']) == (3, 300)


def test_a_video_that_was_not_started_is_told_apart(bridge, window, core, shelf, group, previews):
    token = preview(bridge, previews, *group)['preview']['token']
    shelf.trash.preparing = lambda path: path.name == '둘째.mkv' and core.playback.start(group[0], 0)
    report = clean(bridge, window, group, token)
    assert (report['message'], report['moved']) == ('유사 영상 2편을 합치지 않았습니다', 0)
    assert [video['title'] for video in report['videos']] == ['둘째', '셋째']
    assert '옮기지 않았습니다' in report['videos'][1]['message'] and report['videos'][1]['moved'] == []


def test_a_refused_cleanup_says_why_and_changes_nothing(bridge, window, core, shelf, group, previews):
    token = preview(bridge, previews, *group)['preview']['token']
    core.add_video_tag(group[1], '나중 태그')
    report = clean(bridge, window, group, token)
    assert report['message'].startswith('유사 영상을 정리하지 않았습니다') and '다시 확인' in report['error']
    assert len(shelf.trash) == 0 and core.excluded_videos() == ()


def test_unreadable_requests_are_refused(bridge, window, group):
    keep, second, _ = group
    good = dict(choice(keep, second), token='x')
    for broken in ('', 'null', '[]', '{}', json.dumps(dict(good, videoIds=[keep])), json.dumps(dict(good, videoIds=[keep, keep])),
                   json.dumps(dict(good, videoIds=['1', '2'])), json.dumps(dict(good, keep=True)), json.dumps(dict(good, keep=999))):
        assert 'error' in json.loads(bridge.cleanNearDuplicates(broken)), broken
        assert 'error' in json.loads(bridge.previewNearCleanup(broken)), broken
    assert 'error' in json.loads(bridge.cleanNearDuplicates(json.dumps(dict(good, token=1))))
    assert window.worker is None


def test_cleanup_and_scan_lock_each_other(bridge, window, core, shelf, group, previews):
    token = preview(bridge, previews, *group)['preview']['token']
    request = json.dumps(dict(choice(*group), token=token))
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        assert release.wait(30)
        return core.scan()
    window.scan(operation=blocked)
    assert entered.wait(30)
    try:
        assert '검사가 끝난 뒤' in json.loads(bridge.cleanNearDuplicates(request))['error']
        assert preview(bridge, previews, *group)['preview']['token'] == token
    finally:
        release.set()
    wait_for(lambda: window.worker is None)

    entered.clear()
    release.clear()
    shelf.trash.before = lambda path: (entered.set(), release.wait(30))
    assert json.loads(bridge.cleanNearDuplicates(request)) == {'ok': True}
    assert entered.wait(30)
    try:
        assert 'error' in json.loads(bridge.action('scan', ''))
        assert '중복 정리가 끝난 뒤' in window.tray.quit_blocker() and json.loads(bridge.snapshot())['cleaning']
    finally:
        release.set()
    wait_for(lambda: window.worker is None)
    assert len(shelf.trash) == 3

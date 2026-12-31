import json
from threading import Event
from time import sleep

import pytest
from PySide6.QtCore import QEvent, QRect
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from qt_wait import wait_for
from test_reel import mark
from test_web_library_data import core  # noqa: F401
from test_web_library_page import window_factory  # noqa: F401

BOX = (24, 200, 480, 270)
CLOSE_SECONDS = 0.2


class Engine:
    def __init__(self, surface):
        self.surface = surface
        self.path = self.start = self.subtitle = self.chooser = None
        self.volume = self.muted = self.normalized = self.delay = None
        self.speed, self.subtitles_shown = 1.0, True
        self.paused = False
        self.seeks, self.positions, self.eof = [], [], False
        self.failure = self.stop_error = None
        self.opens_at_once = True
        self.closed = Event()

    def play(self, path, start=0, *, subtitle=None):
        self.path, self.start, self.subtitle, self.paused = path, start, subtitle, False
        self.positions = []
        if self.opens_at_once:
            self.opened()

    def opened(self):
        self.positions.append((self.start, True))

    def stop(self):
        if self.stop_error is not None:
            raise self.stop_error
        self.path = None

    def pause(self):
        self.paused = True

    def seek_to(self, position, *, resume=False):
        self.seeks.append((position, resume))

    def set_volume(self, volume):
        self.volume = volume

    def set_muted(self, muted):
        self.muted = muted

    def set_loudness_normalization(self, enabled):
        self.normalized = enabled

    def set_subtitle_delay(self, seconds):
        self.delay = seconds

    def prefer_audio_track(self, chooser):
        self.chooser = chooser

    def playback_options(self):
        return self.speed, self.subtitles_shown

    def apply_playback_options(self, options):
        self.speed, self.subtitles_shown = options

    def take_positions(self):
        positions, self.positions = self.positions, []
        return tuple(positions)

    def take_eof(self):
        reached, self.eof = self.eof, False
        return reached

    def take_current_file_failure(self):
        failure, self.failure = self.failure, None
        return failure

    def prepare_close(self):
        pass

    def close(self):
        sleep(CLOSE_SECONDS)
        self.closed.set()


class Preview:
    def __init__(self, window):
        self.window, self.engines, self.run, self.opens_at_once = window, [], 0, True
        window.player_factory = self.create
        self.seconds = 1000.0
        window.monotonic = lambda: self.seconds
        window.show_search()
        window.activateWindow()
        wait_for(window.isActiveWindow)
        self.page = window.web_host.controllers['search']
        self.closings = []
        self.page.bridge.previewClosed.connect(self.closings.append)

    def create(self, surface):
        self.engines.append(Engine(surface))
        self.engine.opens_at_once = self.opens_at_once
        return self.engine

    def find(self, query):
        self.page.bridge.find(query)
        return self.results()

    def results(self):
        return json.loads(self.page.bridge.snapshot())['results']

    def hold(self, key, box=BOX):
        self.run += 1
        return json.loads(self.page.bridge.preview(self.run, key, *box))

    def let_go(self):
        return json.loads(self.page.bridge.stopPreview())

    @property
    def engine(self):
        return self.engines[-1]

    def popup(self):
        host = self.window.web_host
        shown = [surface for surface in host.findChildren(QWidget, 'search-preview') if surface.isVisible()]
        assert len(shown) <= 1
        return shown[0].geometry() if shown else None


@pytest.fixture
def preview(window_factory, core):
    core.prepare_search()
    core.audio.set_volume(35)
    return Preview(window_factory())


def note(core, start, text='찾기'):
    highlight = mark(core, core.videos()[0], start)
    return core.update_highlight(highlight.id, start=start, end=None, note=text)


def test_holding_plays_the_span_in_its_own_engine_and_letting_go_closes_it_at_once(preview, core):
    video = core.videos()[0]
    note(core, 30)
    found, = preview.find('찾기')
    assert preview.engines == [] and preview.popup() is None

    assert preview.hold(found['key']) == {'ok': True}
    engine, = preview.engines
    assert (engine.path, engine.start, engine.paused) == (video.locations[0].path, 29, False)
    assert (engine.volume, engine.muted, engine.normalized) == (35, False, core.audio.loudness_normalization)
    assert (engine.delay, engine.subtitles_shown) == (0, True)
    assert preview.popup() == QRect(*BOX)
    assert preview.window.player is None and preview.window.pages.currentWidget() is preview.window.web_host

    assert preview.let_go() == {'ok': True}
    assert engine.path is None and preview.popup() is None and preview.closings == [1]
    assert not engine.closed.is_set()
    preview.hold(found['key'])
    assert preview.engines == [engine] and engine.path is not None


def test_the_span_starts_over_while_held_at_its_end_and_at_the_end_of_the_file(preview, core):
    note(core, 98)
    found, = preview.find('찾기')
    preview.hold(found['key'])
    engine = preview.engine
    engine.positions = [(95, True), (99.9, False)]
    wait_for(lambda: not engine.positions)
    assert engine.seeks == []
    engine.positions = [(100, False)]
    wait_for(lambda: engine.seeks == [(95, True)])
    engine.positions = [(95, True), (96, False)]
    wait_for(lambda: not engine.positions)
    engine.eof = True
    wait_for(lambda: engine.seeks == [(95, True)] * 2)
    preview.let_go()
    engine.positions, engine.eof = [(100, False)], True
    QApplication.processEvents()
    assert len(engine.seeks) == 2


def leave_the_tab(preview):
    preview.window.navigate_web_tab('library')


def hide_the_window(preview):
    preview.window.close()
    assert not preview.window.isVisible()


def escape_in_an_emergency(preview):
    preview.window.emergency_hide()


def quit_the_app(preview):
    preview.window.tray.quit()
    assert preview.engine.closed.is_set()


@pytest.mark.parametrize('held', [True, False])
@pytest.mark.parametrize('leave', [leave_the_tab, hide_the_window, escape_in_an_emergency, quit_the_app])
def test_leaving_the_search_tab_or_the_app_closes_the_preview_and_frees_its_engine(preview, core, monkeypatch, leave, held):
    from PySide6.QtWidgets import QSystemTrayIcon
    monkeypatch.setattr(QSystemTrayIcon, 'isSystemTrayAvailable', lambda: True)
    note(core, 30)
    found, = preview.find('찾기')
    preview.hold(found['key'])
    engine = preview.engine
    if not held:
        preview.let_go()
    leave(preview)
    assert preview.popup() is None and preview.closings == [1]
    assert engine.closed.wait(5)
    wait_for(lambda: not preview.window.player_shutdown.pending)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not preview.window.web_host.findChildren(QWidget, 'search-preview')


@pytest.mark.parametrize('leave', [leave_the_tab, hide_the_window, escape_in_an_emergency, quit_the_app])
def test_leaving_goes_on_when_the_engine_cannot_unload_the_file(preview, core, monkeypatch, leave):
    from PySide6.QtWidgets import QSystemTrayIcon
    monkeypatch.setattr(QSystemTrayIcon, 'isSystemTrayAvailable', lambda: True)
    note(core, 30)
    found, = preview.find('찾기')
    preview.hold(found['key'])
    engine, said = preview.engine, []
    preview.window.statusBar().messageChanged.connect(said.append)
    engine.stop_error = RuntimeError('멈추지 못함')
    leave(preview)
    assert preview.popup() is None and preview.closings == [1]
    assert engine.closed.wait(5)
    assert '미리보기 실패: 멈추지 못함' in said
    if leave is leave_the_tab:
        assert preview.window.web_host.active_tab == 'library'


def test_an_engine_that_cannot_unload_its_file_is_not_used_again(preview, core):
    note(core, 30)
    found, = preview.find('찾기')
    preview.hold(found['key'])
    broken = preview.engine
    broken.stop_error = RuntimeError('멈추지 못함')
    assert preview.let_go() == {'ok': True}
    assert preview.popup() is None and preview.closings == [1] and broken.closed.wait(5)
    assert preview.window.statusBar().currentMessage() == '미리보기 실패: 멈추지 못함'
    assert preview.hold(found['key']) == {'ok': True}
    assert preview.engine is not broken and preview.engine.path is not None


def test_a_preview_that_arrives_after_leaving_the_tab_does_not_start(preview, core):
    note(core, 30)
    found, = preview.find('찾기')
    preview.window.navigate_web_tab('library')
    preview.hold(found['key'])
    assert preview.engines == [] and preview.popup() is None and preview.closings == [1]
    preview.let_go()
    preview.window.show_search()
    preview.hold(found['key'])
    assert preview.engine.path is not None


def test_a_file_that_cannot_be_opened_closes_the_preview_and_says_so(preview, core):
    note(core, 30)
    found, = preview.find('찾기')
    before = core.all_highlights()
    preview.hold(found['key'])
    preview.engine.failure = 'unrecognized file format'
    wait_for(lambda: preview.closings == [1])
    assert preview.popup() is None and preview.engine.path is None
    assert preview.window.statusBar().currentMessage() == '미리보기 실패: 영상을 열지 못했습니다 · unrecognized file format'
    preview.page.bridge.highlightPreview()
    assert core.all_highlights() == before
    preview.hold(found['key'])
    assert preview.engine.path is not None and len(preview.engines) == 1


def test_an_engine_that_breaks_while_playing_closes_the_preview_and_says_so(preview, core, monkeypatch):
    note(core, 30)
    found, = preview.find('찾기')
    preview.hold(found['key'])

    def broken():
        raise RuntimeError('엔진 멈춤')
    monkeypatch.setattr(preview.engine, 'take_positions', broken)
    wait_for(lambda: preview.closings == [1])
    assert preview.popup() is None and preview.window.statusBar().currentMessage() == '미리보기 실패: 엔진 멈춤'


def test_a_window_that_lost_activation_closes_the_preview_and_does_not_start_one(preview, core):
    note(core, 30)
    found, = preview.find('찾기')
    preview.hold(found['key'])
    other = QWidget()
    other.show()
    other.activateWindow()
    wait_for(other.isActiveWindow)
    assert preview.engine.path is None and preview.popup() is None and preview.closings == [1]
    assert preview.hold(found['key']) == {'ok': True}
    assert preview.engine.path is None and preview.popup() is None and preview.closings == [1, 2]
    other.close()


def test_preview_changes_no_record_and_no_playback_state(preview, core):
    first, second, _ = core.videos()
    core.playback.start(first.id, 0)
    core.playback.report(40)
    core.playback.end()
    core.prepare_search()

    def records():
        return (core.viewings(first.id), core.viewing_status_map(), core.video_viewing_statistics(), core.playback.session,
                core.library_snapshot(), core.all_highlights(), core.last_video_revisited_at(first.id),
                core.playback_source_name, preview.window.playback_list, core.playback_subtitle_language,
                core.random_continuous_enabled)
    results = preview.find('Python')
    before = records()
    for found in results:
        preview.hold(found['key'])
        preview.engine.positions = [(preview.engine.start, True), (preview.engine.start + 5, False)]
        wait_for(lambda: preview.engine.seeks)
        preview.engine.seeks.clear()
        preview.let_go()
    assert {engine.start for engine in preview.engines} and records() == before
    core.save_viewings()
    assert records() == before


def test_a_title_result_is_previewed_from_the_resume_point(preview, core):
    video = core.videos()[0]
    core.playback.start(video.id, 0)
    core.playback.report(40)
    core.playback.end()
    found = next(result for result in preview.find(video.title) if result['source'] == '제목')
    preview.hold(found['key'])
    assert preview.engine.start == 40


def test_a_result_without_its_file_is_not_previewed_and_says_why(preview, core):
    video = core.videos()[0]
    note(core, 30)
    video.locations[0].path.unlink()
    core.scan()
    found, = preview.find('찾기')
    assert found['missing']
    expected = {'error': '파일 없음: 영상의 위치를 다시 연결한 뒤 재생하세요.'}
    assert preview.hold(found['key']) == json.loads(preview.page.bridge.play(found['key'])) == expected
    assert preview.engines == [] and preview.popup() is None
    assert 'error' in preview.hold('없는 결과')


def test_renaming_a_tag_that_still_matches_leaves_the_list_and_the_selection_alone(preview, core):
    tags = [core.add_video_tag(video.id, f'표적 {name}') for video, name in zip(sorted(core.videos(), key=lambda v: v.id), '가나다')]
    before = preview.find('표적')
    preview.page.bridge.select(before[1]['key'])
    preview.window.navigate_web_tab('library')
    core.rename_tag(tags[1].id, '표적 새 이름')
    preview.window.web_host.content_changed()
    preview.window.navigate_web_tab('search')
    shown = json.loads(preview.page.bridge.snapshot())
    assert [result['key'] for result in shown['results']] == [result['key'] for result in before]
    assert shown['selectedIndex'] == 1
    assert ''.join(part['text'] for part in shown['results'][1]['text']) == '표적 새 이름'


def test_a_listed_subtitle_line_still_leads_to_its_scene_after_its_file_was_read_again(preview, core):
    path = core.videos()[0].locations[0].path.with_suffix('.en.srt')
    line = '1\n00:00:30,000 --> 00:00:32,000\n표적 원래\n'
    path.write_text(line, encoding='utf-8')
    core.scan()
    found, = preview.find('표적')
    path.write_text('1\n00:00:10,000 --> 00:00:12,000\n표적 새 줄\n\n' + line, encoding='utf-8')
    core.scan()
    preview.window.web_host.content_changed()
    preview.page.refresh()
    assert [result['start'] for result in preview.results()] == [30, 10]
    preview.hold(found['key'])
    assert preview.engine.start == 29


def test_preview_pauses_the_main_player_and_borrows_its_subtitle_setting(preview, core):
    note(core, 30)
    found, = preview.find('찾기')
    main = preview.window.player = Engine(0)
    main.subtitles_shown = False
    preview.hold(found['key'])
    assert main.paused and preview.engine is not main and not preview.engine.subtitles_shown
    preview.let_go()
    assert main.paused
    preview.window.player = None


@pytest.mark.parametrize('action', ['another result', 'the same result', 'a new query', 'playing'])
def test_moving_on_closes_the_preview(preview, core, action):
    note(core, 30)
    note(core, 60)
    first, second = preview.find('찾기')
    preview.hold(first['key'])
    engine, bridge = preview.engine, preview.page.bridge
    if action == 'another result':
        bridge.select(second['key'])
        assert engine.path is None
        preview.hold(second['key'])
        assert (engine.path is not None, engine.start) == (True, 59)
    elif action == 'the same result':
        bridge.select(first['key'])
        assert engine.path is not None and preview.closings == []
    elif action == 'a new query':
        bridge.find('다른 말')
        assert engine.path is None and preview.popup() is None
    else:
        assert json.loads(bridge.play(first['key'])) == {'ok': True}
        assert engine.path is None and preview.popup() is None
        wait_for(lambda: core.playback.session is not None)
        assert preview.window.player is not engine and core.playback.position == 30
        assert engine.closed.wait(5)


def test_an_engine_that_cannot_start_leaves_no_popup(preview, core, monkeypatch):
    note(core, 30)
    found, = preview.find('찾기')

    def refuse(surface):
        raise RuntimeError('엔진을 만들 수 없습니다.')
    create, preview.window.player_factory = preview.window.player_factory, refuse
    assert preview.hold(found['key']) == {'error': '엔진을 만들 수 없습니다.'}
    assert preview.popup() is None
    preview.window.player_factory = create
    monkeypatch.setattr(Engine, 'play', lambda *args, **options: refuse(None))
    assert preview.hold(found['key']) == {'error': '엔진을 만들 수 없습니다.'}
    assert preview.popup() is None and preview.closings == [2]


def spans(core):
    return [(highlight.start, highlight.end) for highlight in core.all_highlights() if highlight.end is not None]


def offer(preview):
    return json.loads(preview.window.web_host.bridge.shellSnapshot())['highlightUndo']


def undo(preview, identifier):
    return json.loads(preview.window.web_host.bridge.undoHighlight(identifier))


def save_one(preview, core, start=30):
    note(core, start)
    found = next(result for result in preview.find('찾기') if result['start'] == start)
    core.delete_highlight(next(h for h in core.all_highlights() if h.start == start and h.end is None).id)
    preview.hold(found['key'])
    assert json.loads(preview.page.bridge.highlightPreview()) == {'ok': True}
    return found


def test_a_highlight_saved_while_previewing_keeps_the_preview_and_can_be_undone_after_it_closes(preview, core):
    offers = []
    preview.window.web_host.bridge.shellHighlightUndoChanged.connect(lambda value: offers.append(json.loads(value)))
    save_one(preview, core)
    assert spans(core) == [(29, 34)] and preview.engine.path is not None and preview.closings == []
    assert offer(preview)['message'] == '하이라이트를 저장했습니다.' and offers == [offer(preview)]
    identifier = offer(preview)['id']
    preview.let_go()
    preview.window.navigate_web_tab('reel')
    reel = preview.window.web_host.controllers['reel']
    assert len(json.loads(reel.bridge.snapshot())['entries']) == 1
    shown = []
    reel.bridge.changed.connect(lambda value: shown.append(json.loads(value)))
    assert undo(preview, identifier) == {'ok': True}
    assert spans(core) == [] and offer(preview) is None and offers[-1] is None
    assert shown[-1]['entries'] == []
    assert undo(preview, identifier) == {'error': '되돌릴 수 있는 시간이 지났습니다.'}


def press_h(preview):
    return json.loads(preview.page.bridge.highlightPreview())


OPEN_FAILED = '미리보기 실패: 영상을 열지 못했습니다 · unrecognized file format'
CLOSED_BEFORE_OPENING = '하이라이트를 저장하지 못했습니다: 영상이 열리기 전에 미리보기가 닫혔습니다.'


def test_h_saves_nothing_when_the_file_has_already_failed_to_open(preview, core):
    found, *_ = preview.find('Python')
    preview.hold(found['key'])
    preview.engine.failure = 'unrecognized file format'
    assert press_h(preview) == {'ok': True}
    assert spans(core) == [] and offer(preview) is None
    assert preview.closings == [1] and preview.popup() is None
    assert preview.window.statusBar().currentMessage() == OPEN_FAILED


@pytest.mark.parametrize('opens', [True, False])
def test_h_pressed_before_the_file_opens_waits_for_it(preview, core, opens):
    preview.opens_at_once = False
    found, *_ = preview.find('Python')
    preview.hold(found['key'])
    assert press_h(preview) == {'ok': True} and press_h(preview) == {'ok': True}
    QTest.qWait(100)
    assert spans(core) == [] and preview.closings == []
    if opens:
        preview.engine.opened()
        wait_for(lambda: spans(core) == [(0, 5)])
        QTest.qWait(100)
        assert spans(core) == [(0, 5)] and offer(preview) is not None and preview.closings == []
        assert preview.window.statusBar().currentMessage() == ''
    else:
        preview.engine.failure = 'unrecognized file format'
        wait_for(lambda: preview.closings == [1])
        assert spans(core) == [] and preview.window.statusBar().currentMessage() == OPEN_FAILED


def test_an_earlier_file_that_opened_does_not_speak_for_the_next_one(preview, core):
    found, *_ = preview.find('Python')
    preview.hold(found['key'])
    QTest.qWait(100)
    preview.let_go()
    preview.engine.opens_at_once = False
    preview.hold(found['key'])
    press_h(preview)
    assert spans(core) == []


@pytest.mark.parametrize('ends', ['unknown', 'opened', 'failed'])
def test_letting_go_right_after_h_saves_or_says_why_not(preview, core, ends):
    preview.opens_at_once = False
    found, *_ = preview.find('Python')
    preview.hold(found['key'])
    press_h(preview)
    if ends == 'opened':
        preview.engine.opened()
    elif ends == 'failed':
        preview.engine.failure = 'unrecognized file format'
    preview.let_go()
    assert preview.closings == [1] and preview.engine.path is None
    assert spans(core) == ([(0, 5)] if ends == 'opened' else [])
    assert preview.window.statusBar().currentMessage() == {'unknown': CLOSED_BEFORE_OPENING, 'opened': '', 'failed': OPEN_FAILED}[ends]
    preview.opens_at_once = preview.engine.opens_at_once = True
    preview.hold(found['key'])
    QTest.qWait(100)
    assert len(spans(core)) == (ends == 'opened')


def test_a_waiting_h_that_cannot_be_saved_says_why_and_keeps_the_preview(preview, core, monkeypatch):
    preview.opens_at_once = False
    errors = []
    preview.page.bridge.error.connect(errors.append)
    found, *_ = preview.find('Python')
    preview.hold(found['key'])
    press_h(preview)

    def refuse(plan):
        raise ValueError('저장할 수 없습니다.')
    monkeypatch.setattr(core, 'save_preview_highlight_unless_saved', refuse)
    preview.engine.opened()
    wait_for(lambda: errors)
    QTest.qWait(100)
    assert errors == ['저장할 수 없습니다.'] and preview.closings == []


def test_the_undo_offer_ends_after_eight_seconds(preview, core):
    offers = []
    preview.window.web_host.bridge.shellHighlightUndoChanged.connect(lambda value: offers.append(json.loads(value)))
    save_one(preview, core)
    preview.seconds += 7.9
    QTest.qWait(300)
    assert offers == [offer(preview)]
    preview.seconds += 0.1
    wait_for(lambda: offers[-1] is None)
    assert offer(preview) is None and spans(core) == [(29, 34)]


@pytest.mark.parametrize('later,left', [(7.9, []), (8, [(29, 34)])])
def test_the_time_to_undo_is_measured_when_undo_arrives(preview, core, later, left):
    save_one(preview, core)
    identifier = offer(preview)['id']
    preview.seconds += later
    answer = undo(preview, identifier)
    assert spans(core) == left
    assert answer == ({'error': '되돌릴 수 있는 시간이 지났습니다.'} if left else {'ok': True})
    assert offer(preview) is None


def test_undo_removes_only_the_latest_saved_highlight(preview, core):
    save_one(preview, core, 30)
    earlier = offer(preview)['id']
    save_one(preview, core, 60)
    assert undo(preview, earlier) == {'error': '되돌릴 수 있는 시간이 지났습니다.'}
    assert undo(preview, offer(preview)['id']) == {'ok': True}
    assert spans(core) == [(29, 34)]


def test_undo_leaves_a_highlight_that_was_changed_and_says_so(preview, core):
    save_one(preview, core)
    saved = next(h for h in core.all_highlights() if h.end == 34)
    core.update_highlight(saved.id, start=29, end=34, note='남길 메모')
    undo(preview, offer(preview)['id'])
    assert spans(core) == [(29, 34)] and offer(preview) is None
    assert '그대로 두었습니다' in preview.window.statusBar().currentMessage()


def test_an_already_saved_scene_is_only_announced(preview, core):
    note(core, 30)
    found, = preview.find('찾기')
    preview.hold(found['key'])
    preview.page.bridge.highlightPreview()
    assert spans(core) == [] and offer(preview) is None
    assert preview.window.statusBar().currentMessage() == '이미 저장된 하이라이트가 있습니다'
    assert preview.engine.path is not None


def test_no_highlight_is_saved_without_a_preview(preview, core):
    found = save_one(preview, core)
    preview.let_go()
    before = core.all_highlights()
    preview.page.bridge.select(found['key'])
    preview.page.bridge.highlightPreview()
    assert core.all_highlights() == before


def test_saving_and_undoing_leave_the_search_list_and_selection_alone(preview, core):
    note(core, 30)
    note(core, 60)
    found = preview.find('찾기')
    preview.page.bridge.select(found[1]['key'])
    before = json.loads(preview.page.bridge.snapshot())
    core.delete_highlight(next(h for h in core.all_highlights() if h.start == 60).id)
    sent = []
    preview.page.bridge.changed.connect(sent.append)
    preview.hold(found[1]['key'])
    preview.page.bridge.highlightPreview()
    assert spans(core) == [(59, 64)]
    undo(preview, offer(preview)['id'])
    after = json.loads(preview.page.bridge.snapshot())
    assert sent == [] and spans(core) == [] and preview.engine.path is not None
    assert {**after, 'generation': 0} == {**before, 'generation': 0}

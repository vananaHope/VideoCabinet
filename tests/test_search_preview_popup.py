"""검색 미리보기 팝업의 재생·닫힘·엔진 수명과, 미리보기가 다른 기록을 바꾸지 않는지 검색 브리지에서 검증한다."""
import json
from threading import Event
from time import sleep

import pytest
from PySide6.QtCore import QEvent, QRect
from PySide6.QtWidgets import QApplication, QWidget

from qt_wait import wait_for
from test_reel import mark
from test_web_library_data import core
from test_web_library_page import window_factory

BOX = (24, 200, 480, 270)
CLOSE_SECONDS = 0.2


class Engine:
    """mpv 대신 받은 요청을 기억하고, 시험이 정한 위치를 보고하는 엔진."""
    def __init__(self, surface):
        self.surface = surface
        self.path = self.start = self.subtitle = self.chooser = None
        self.volume = self.muted = self.normalized = self.delay = None
        self.speed, self.subtitles_shown = 1.0, True
        self.paused = False
        self.seeks, self.positions, self.eof = [], [], False
        self.closed = Event()

    def play(self, path, start=0, *, subtitle=None):
        self.path, self.start, self.subtitle, self.paused = path, start, subtitle, False

    def stop(self):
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

    def prepare_close(self):
        pass

    def close(self):
        sleep(CLOSE_SECONDS)
        self.closed.set()


class Preview:
    """검색 탭을 연 창과, 그 창이 만든 엔진들. 사용자가 검색 화면에서 하는 요청을 그대로 보낸다."""
    def __init__(self, window):
        self.window, self.engines, self.run = window, [], 0
        window.player_factory = self.create
        window.show_search()
        window.activateWindow()
        wait_for(window.isActiveWindow)
        self.page = window.web_host.controllers['search']
        self.closings = []
        self.page.bridge.previewClosed.connect(self.closings.append)

    def create(self, surface):
        self.engines.append(Engine(surface))
        return self.engines[-1]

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
        """화면에 보이는 팝업의 웹 셸 안 자리. 없으면 None이다."""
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


def test_the_undo_offer_ends_after_eight_seconds(preview, core):
    save_one(preview, core)
    timer = preview.window.web_host.highlight_undo.timer
    assert timer.interval() == 8000 and timer.isActive()
    identifier = offer(preview)['id']
    timer.setInterval(1)
    wait_for(lambda: offer(preview) is None)
    assert undo(preview, identifier) == {'error': '되돌릴 수 있는 시간이 지났습니다.'}
    assert spans(core) == [(29, 34)]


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

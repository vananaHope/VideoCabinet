import json

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QWidget

from qt_wait import wait_for
from test_reel import mark
from test_search_preview_popup import Engine
from test_web_library_data import core  # noqa: F401
from my_video_manager.search import SearchResponse, SearchResult
from test_web_search_pending import ACTIVE, OPTIONS, PAGE_TEXT, click, js, open_window, page_of, press, type_query, view  # noqa: F401

FOCUSED = 'document.activeElement.id'
PLACEHOLDER = 'document.querySelectorAll("[data-slot=search-preview]").length'


class Keyboard:
    def __init__(self, window):
        self.window = window

    def send(self, kind, key, text='', repeated=False):
        QApplication.sendEvent(view(self.window), QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier, text, repeated))
        self.wait_until_web_and_python_have_handled_it()

    def wait_until_web_and_python_have_handled_it(self):
        js(self.window, 'window.__settled = null; requestAnimationFrame(() => window.__search.snapshot(() => { window.__settled = true }))')
        wait_for(lambda: js(self.window, 'window.__settled') is True)

    def down(self, key=Qt.Key.Key_Space, text=' ', *, repeated=False):
        self.send(QEvent.Type.KeyPress, key, text, repeated)

    def up(self, key=Qt.Key.Key_Space, text=' '):
        self.send(QEvent.Type.KeyRelease, key, text)


@pytest.fixture
def results(open_window, core):
    video = core.videos()[0]
    for start in (20, 40, 60):
        highlight = mark(core, video, start)
        core.update_highlight(highlight.id, start=start, end=None, note=f'찾기 {start}')
    window = open_window('찾기')
    window.engines = []
    window.seconds = 1000.0
    window.monotonic = lambda: window.seconds
    window.player_factory = lambda surface: window.engines.append(Engine(surface)) or window.engines[-1]
    window.activateWindow()
    wait_for(window.isActiveWindow)
    # 창이 활성이 되기 전에 받은 Qt 초점은 웹 문서까지 가지 않는다. 문서에 초점이 있어야 blur도 온다.
    view(window).clearFocus()
    view(window).setFocus()
    wait_for(lambda: js(window, 'document.hasFocus()'))
    press(window, Qt.Key.Key_Down)
    wait_for(lambda: js(window, FOCUSED) == 'search-results')
    press(window, Qt.Key.Key_Home)
    wait_for(lambda: js(window, ACTIVE) == 'search-result-0')
    return window


def playing(window):
    engine = window.engines[-1] if window.engines else None
    start = engine.start if engine is not None and engine.path is not None else None
    shown = [w for w in window.web_host.findChildren(QWidget, 'search-preview') if w.isVisible()]
    assert len(shown) == js(window, PLACEHOLDER) == (start is not None)
    return start


def test_space_previews_while_it_is_held_on_the_result_list(results):
    keyboard = Keyboard(results)
    keyboard.down()
    assert playing(results) == 19
    for _ in range(3):
        keyboard.down(repeated=True)
    assert playing(results) == 19 and len(results.engines) == 1
    scroll = js(results, 'document.getElementById("search-results").scrollTop')
    keyboard.up()
    assert playing(results) is None
    assert (js(results, FOCUSED), scroll) == ('search-results', 0)
    keyboard.down()
    assert playing(results) == 19 and len(results.engines) == 1


def test_space_types_a_space_in_the_query_and_the_guides_name_the_key(results):
    keyboard = Keyboard(results)
    click(results, '#search-query')
    wait_for(lambda: js(results, FOCUSED) == 'search-query')
    keyboard.down()
    keyboard.up()
    assert js(results, 'document.getElementById("search-query").value').count(' ') == 1
    assert results.engines == [] and playing(results) is None
    assert '누르는 동안 미리보기' in js(results, PAGE_TEXT)


def test_a_quick_tap_leaves_nothing_behind(results):
    for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease) * 3:
        QApplication.sendEvent(view(results), QKeyEvent(kind, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, ' '))
    keyboard = Keyboard(results)
    keyboard.up(Qt.Key.Key_Shift, '')
    assert playing(results) is None and len(results.engines) == 1


def test_escape_closes_only_the_preview(results):
    keyboard = Keyboard(results)
    keyboard.down()
    keyboard.down(Qt.Key.Key_Escape, '')
    assert playing(results) is None
    assert js(results, FOCUSED) == 'search-results' and js(results, OPTIONS) == 3
    assert results.web_host.active_tab == 'search' and results.isVisible()
    keyboard.down(repeated=True)
    assert playing(results) is None


def test_moving_the_selection_closes_the_preview_and_the_next_press_plays_the_new_result(results):
    keyboard = Keyboard(results)
    keyboard.down()
    keyboard.down(Qt.Key.Key_Down, '')
    keyboard.up(Qt.Key.Key_Down, '')
    assert playing(results) is None and js(results, ACTIVE) == 'search-result-1'
    keyboard.down(repeated=True)
    assert playing(results) is None
    keyboard.up()
    keyboard.down()
    assert playing(results) == 39


def test_enter_closes_the_preview_and_plays_as_usual(results, core):
    keyboard = Keyboard(results)
    keyboard.down()
    preview = results.engines[0]
    QApplication.sendEvent(view(results), QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier, '\r'))
    wait_for(lambda: results.pages.currentWidget() is results.playback_page)
    assert preview.closed.wait(5) and results.player is not preview
    assert core.playback.position == 20


@pytest.mark.parametrize('leave', ['focus', 'blur', 'hidden', 'tab', 'new query'])
def test_leaving_the_list_without_letting_go_closes_the_preview(results, leave):
    keyboard = Keyboard(results)
    keyboard.down()
    assert playing(results) == 19
    if leave == 'focus':
        js(results, "document.getElementById('search-query').focus()")
    elif leave == 'blur':
        js(results, "window.dispatchEvent(new Event('blur'))")
    elif leave == 'hidden':
        js(results, "document.dispatchEvent(new Event('visibilitychange'))")
    elif leave == 'tab':
        results.navigate_web_tab('library')
    else:
        type_query(results, '찾기 2')
    wait_for(lambda: js(results, PLACEHOLDER) == 0 and results.engines[-1].path is None)
    assert playing(results) is None


def test_a_preview_closed_by_the_app_can_be_started_again(results):
    keyboard = Keyboard(results)
    keyboard.down()
    page_of(results).preview.stop()
    wait_for(lambda: js(results, PLACEHOLDER) == 0)
    keyboard.up()
    keyboard.down()
    assert playing(results) == 19


def test_a_missing_file_is_explained_on_the_page_without_a_popup(results, core):
    core.videos()[0].locations[0].path.unlink()
    core.scan()
    results.web_host.content_changed()
    page_of(results).refresh()
    wait_for(lambda: '파일 없음' in js(results, PAGE_TEXT))
    keyboard = Keyboard(results)
    keyboard.down()
    wait_for(lambda: '파일 없음: 영상의 위치를 다시 연결한 뒤 재생하세요.' in js(results, PAGE_TEXT))
    assert results.engines == [] and playing(results) is None


BOXES = '''JSON.stringify((() => {
  const box = e => { if (!e || !e.getClientRects().length) return null; const r = e.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom] }
  const list = document.getElementById('search-results')
  return { row: box(list.querySelector('[aria-selected=true]')), list: box(list), notice: box(document.querySelector('[data-slot=notice-layer]')),
           preview: box(document.querySelector('[data-slot=search-preview]')), window: [0, 0, innerWidth, innerHeight] }
})())'''


def overlap(first, second):
    return first[0] < second[2] and second[0] < first[2] and first[1] < second[3] and second[1] < first[3]


def surface_box(window):
    shown, = [w for w in window.web_host.findChildren(QWidget, 'search-preview') if w.isVisible()]
    box = shown.geometry()
    return [box.x(), box.y(), box.x() + box.width(), box.y() + box.height()]


def assert_clear_of_the_row_and_the_notice(window, *, smallest):
    data = json.loads(js(window, BOXES))
    surface = surface_box(window)
    assert not overlap(surface, data['row']) and data['notice'] and not overlap(surface, data['notice'])
    assert 0 <= surface[0] and 0 <= surface[1] and surface[2] <= data['window'][2] and surface[3] <= data['list'][3]
    assert surface[2] - surface[0] >= smallest
    assert data['preview'] == surface


@pytest.mark.parametrize('size,smallest', [((1100, 720), 470), ((1700, 1000), 480), ((760, 520), 200)])
@pytest.mark.parametrize('count,chosen', [(1, 'Home'), (500, 'Home'), (500, 'End')])
def test_popup_stays_inside_the_window_and_off_the_chosen_row_and_the_notice(
        results, core, monkeypatch, size, smallest, count, chosen):
    title = '아주 긴 제목 ' * 30 if chosen == 'End' else '짧은 제목'
    video = core.videos()[0]
    monkeypatch.setattr(core, 'search', lambda query: SearchResponse(tuple(
        SearchResult(video.id, title, 'note', '메모 ' * 20, start=n, identity=str(n)) for n in range(count))))
    results.resize(*size)
    type_query(results, '새 검색')
    wait_for(lambda: js(results, OPTIONS) == count and js(results, 'innerWidth') == results.web_host.width())
    js(results, "document.getElementById('search-results').focus()")
    press(results, getattr(Qt.Key, f'Key_{chosen}'))
    keyboard = Keyboard(results)
    keyboard.down()
    results.statusBar().showMessage('작업을 마쳤습니다.')
    wait_for(lambda: json.loads(js(results, BOXES))['notice'])
    keyboard.down(repeated=True)
    assert_clear_of_the_row_and_the_notice(results, smallest=smallest)

    results.resize(size[0] - 60, size[1] - 40)
    wait_for(lambda: js(results, 'innerWidth') == results.web_host.width() == size[0] - 60)
    keyboard.down(repeated=True)
    keyboard.down(repeated=True)
    assert_clear_of_the_row_and_the_notice(results, smallest=min(smallest, 400) - 80)


@pytest.mark.parametrize('size', [(600, 520), (600, 720), (860, 600)])
def test_popup_above_the_last_row_of_a_narrow_window_leaves_room_for_notices_and_does_not_move(
        results, core, monkeypatch, size):
    for highlight in core.all_highlights():
        core.delete_highlight(highlight.id)
    video = core.videos()[0]
    monkeypatch.setattr(core, 'search', lambda query: SearchResponse(tuple(
        SearchResult(video.id, '짧은 제목', 'note', '메모', start=n, identity=str(n)) for n in range(60))))
    results.resize(*size)
    type_query(results, '새 검색')
    wait_for(lambda: js(results, OPTIONS) == 60 and js(results, 'innerWidth') == results.web_host.width())
    js(results, "document.getElementById('search-results').focus()")
    press(results, Qt.Key.Key_End)
    keyboard = Keyboard(results)
    keyboard.down()
    before = surface_box(results)
    assert json.loads(js(results, BOXES))['notice'] is None
    for _ in range(2):
        keyboard.down(Qt.Key.Key_H, 'h')
        keyboard.up(Qt.Key.Key_H, 'h')
    wait_for(lambda: js(results, "document.querySelectorAll('[data-slot=notice-layer] [data-slot=notice]').length") == 2)
    keyboard.down(repeated=True)
    keyboard.down(repeated=True)
    data, (_, _, right, bottom) = json.loads(js(results, BOXES)), surface_box(results)
    assert surface_box(results) == before
    assert bottom <= data['row'][1] and right > data['notice'][0]
    assert_clear_of_the_row_and_the_notice(results, smallest=200)


UNDO = 'section[aria-label="앱 안내"] [aria-label="하이라이트 저장 되돌리기"]'


def test_h_saves_only_while_previewing_and_the_offer_outlives_the_preview(results, core):
    keyboard = Keyboard(results)
    before = core.all_highlights()
    keyboard.down(Qt.Key.Key_H, 'ㅗ')
    keyboard.up(Qt.Key.Key_H, 'ㅗ')
    assert core.all_highlights() == before
    for highlight in before:
        core.delete_highlight(highlight.id)

    keyboard.down()
    keyboard.down(Qt.Key.Key_H, 'ㅗ')
    for _ in range(3):
        keyboard.down(Qt.Key.Key_H, 'ㅗ', repeated=True)
    saved, = core.all_highlights()
    assert (saved.start, saved.end) == (19, 24) and playing(results) == 19
    assert '이미 저장된' not in results.statusBar().currentMessage()
    wait_for(lambda: js(results, f"document.querySelectorAll('{UNDO}').length") == 1)
    keyboard.up(Qt.Key.Key_H, 'ㅗ')
    keyboard.down(Qt.Key.Key_H, 'ㅗ')
    wait_for(lambda: '이미 저장된 하이라이트가 있습니다' in js(results, 'document.body.innerText'))
    assert core.all_highlights() == (saved,)
    keyboard.up()
    assert playing(results) is None

    js(results, f"document.querySelector('{UNDO} button').focus()")
    keyboard.down(Qt.Key.Key_Return, '\r')
    wait_for(lambda: core.all_highlights() == () and js(results, f"document.querySelectorAll('{UNDO}').length") == 0)
    wait_for(lambda: js(results, FOCUSED) == 'search-results')
    assert js(results, OPTIONS) == 3 and js(results, ACTIVE) == 'search-result-0'


def test_focus_returns_to_the_list_when_the_undo_offer_expires(results, core):
    for highlight in core.all_highlights():
        core.delete_highlight(highlight.id)
    keyboard = Keyboard(results)
    keyboard.down()
    keyboard.down(Qt.Key.Key_H, 'h')
    keyboard.up()
    wait_for(lambda: js(results, f"document.querySelectorAll('{UNDO}').length") == 1)
    js(results, f"document.querySelector('{UNDO} button').focus()")
    results.seconds += 8
    wait_for(lambda: js(results, FOCUSED) == 'search-results')


def test_a_saved_highlight_is_in_the_library_details_when_that_tab_is_shown_again(results, core):
    for highlight in core.all_highlights():
        core.delete_highlight(highlight.id)
    library, video = results.web_host.controllers['library'], core.videos()[0]
    results.navigate_web_tab('library')
    library.move_selection(video.id)
    tab = "document.querySelector('[aria-label=\"영상 상세 탭\"] [data-tab=highlights]')"
    wait_for(lambda: js(results, f'!!{tab}'))
    js(results, f'{tab}.click()')
    page_text = "document.querySelector('[data-page=library]').innerText"
    wait_for(lambda: js(results, f"{tab}.getAttribute('aria-current')") == 'page')
    assert '00:19' not in js(results, page_text)
    results.navigate_web_tab('search')
    wait_for(lambda: js(results, FOCUSED) == 'search-results')
    keyboard = Keyboard(results)
    keyboard.down()
    keyboard.down(Qt.Key.Key_H, 'h')
    keyboard.up()
    results.navigate_web_tab('library')
    wait_for(lambda: '00:19' in js(results, page_text))

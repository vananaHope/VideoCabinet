"""폴더 패널과 폴더 위치 줄을 실제 웹 셸(offscreen)에서 검증한다.

패널 여닫기는 자리만 바꾸고 고른 폴더는 그대로 적용된다. 폴더 위치 줄의 뒤로·앞으로는 폴더와 함께 보던 자리와 고른 카드를 되살린다.
"""
from datetime import datetime, timezone
import json
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtTest import QTest

from qt_wait import wait_for
from test_library_return_ui import Player
from test_web_library_data import Media
from test_web_library_loading import click, js
from test_web_library_place import box, near, place, press, view
from my_video_manager.core import AppCore
from my_video_manager.library_views import FOLDER_PANEL_WIDTH, default_options
from my_video_manager.ui import MainWindow

GRID = 'document.getElementById("library-grid")'
CELLS = 'document.querySelectorAll("#library-grid [role=gridcell]").length'
CRUMBS = """JSON.stringify([...document.querySelectorAll('nav[aria-label="폴더 위치"] li')].map(e => e.innerText.trim()))"""
TREE = """JSON.stringify([...document.querySelectorAll('#library-folders [role=treeitem]')].map(e => e.innerText.replace(/\\s+/g, ' ').trim()))"""
SELECTED_FOLDER = """document.querySelector('#library-folders [role=treeitem][aria-selected=true]')?.querySelector('.truncate').innerText"""


@pytest.fixture
def library(tmp_path):
    """감시 폴더 아래 애니(바로 든 영상 2개, 2화 3개, 10화 3개)·영화(40개)와 직접 추가한 영상 4개."""
    core = AppCore(media=Media(), clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
                   database=tmp_path / 'data/library.sqlite3')
    watched = tmp_path / '감시'
    counts = {watched / '애니': 2, watched / '애니' / '2화': 3, watched / '애니' / '10화': 3, watched / '영화': 40, tmp_path / '따로': 4}
    index = 0
    for folder, count in counts.items():
        folder.mkdir(parents=True, exist_ok=True)
        for _ in range(count):
            index += 1
            path = folder / f'clip {index:03}.mkv'
            path.write_bytes(f'video {index}'.encode())
            core.add_file(path)
    core.add_watched_folder(watched)
    # 시작 검사·자동 감지의 작업 알림이 시험 중의 화면을 바꾸지 않게 끈다.
    core.set_automatic_detection_enabled(False)
    core.watched = watched
    return core


@pytest.fixture
def open_window(library, qapp):
    windows = []

    def create(**options):
        library.save_library_view_options({**default_options(), 'card_size': 'small', **options})
        window = MainWindow(library, player_factory=Player)
        windows.append(window)
        window.resize(1100, 720)
        window.show()
        host = window.web_host
        wait_for(lambda: host._frontend_ready and 'library' in host._ready_pages)
        wait_for(lambda: js(window, CELLS) > 0)
        wait_for(lambda: js(window, "document.activeElement?.id ?? ''") == 'library-grid')
        return window

    yield create
    for window in windows:
        window.tray.quit()
        window.deleteLater()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def folder_id(core, *parts):
    path = core.watched.joinpath(*parts)
    return next(node['id'] for node in core.library_view_index().folders if node['path'] == str(path))


def root_name(core):
    """감시 폴더가 화면에 보이는 이름. Windows에서는 드라이브가 붙는다('감시 (C:)')."""
    return next(node['name'] for node in core.library_view_index().folders if node['path'] == str(core.watched))


def crumbs(window):
    return json.loads(js(window, CRUMBS))


def tree(window):
    return json.loads(js(window, TREE))


def click_folder(window, name):
    index = int(js(window, f"[...document.querySelectorAll('#library-folders [role=treeitem]')].findIndex(e => e.querySelector('.truncate').innerText === {json.dumps(name)})"))
    assert index >= 0, (name, tree(window))
    click(window, f'#library-folders [role=treeitem]:nth-of-type({index + 1})')


def wait_folder(window, folder):
    wait_for(lambda: window.library_page.options['folder'] == folder)
    count = len(window.library_page.visible_ids)
    wait_for(lambda: js(window, f"{GRID}.getAttribute('aria-rowcount') !== null") and f'표시 {count}개' in js(window, "document.querySelector('[aria-label=\"라이브러리 등록·표시 개수\"]').innerText"))


def scroll_and_pick(window, top):
    """격자를 내린 뒤 완전히 보이는 카드 하나를 클릭해 고른다."""
    js(window, f'{GRID}.scrollTop = {top}')
    wait_for(lambda: js(window, f'{GRID}.scrollTop') == top)
    full = f"""(() => {{ const g = {GRID}.getBoundingClientRect()
      const cell = [...document.querySelectorAll('#library-grid [role=gridcell]')].find(cell => {{ const r = cell.getBoundingClientRect(); return r.top >= g.top + 4 && r.bottom <= g.bottom - 4 }})
      return cell ? Number(cell.id.slice(6)) : 0 }})()"""
    wait_for(lambda: js(window, full) > 0)
    target = int(js(window, full))
    click(window, f'#video-{target}')
    wait_for(lambda: window.library_page.selected_id == target)
    return target


def test_closed_panel_keeps_selected_folder_and_location_bar_shows_it(open_window, library):
    anime = folder_id(library, '애니')
    window = open_window(folder=anime)
    page = window.library_page
    # 패널이 닫혀 있어도 고른 폴더의 영상만 보이고, 폴더 위치 줄이 지금 폴더를 알린다.
    assert not js(window, '!!document.getElementById("library-folder-panel")')
    assert len(page.visible_ids) == 8 and crumbs(window) == ['영상 전체', root_name(library), '애니']
    assert js(window, "document.querySelector('nav[aria-label=\"폴더 위치\"] [aria-current=location]').innerText") == '애니'
    grid = box(window, '#library-grid')

    # 패널을 열어도 결과와 고른 카드, 격자의 세로 자리는 그대로다.
    selected = page.selected_id
    click(window, 'button[aria-label="폴더 패널"]')
    wait_for(lambda: js(window, '!!document.getElementById("library-folder-panel")'))
    wait_for(lambda: page.options['folders_open'])
    assert len(page.visible_ids) == 8 and page.selected_id == selected and js(window, SELECTED_FOLDER) == '애니'
    assert box(window, '#library-grid')['top'] == grid['top']
    click(window, 'button[aria-label="폴더 패널"]')
    wait_for(lambda: not page.options['folders_open'])
    assert len(page.visible_ids) == 8 and page.selected_id == selected and library.library_view_options()['folder'] == anime

    # 영상 전체로는 폴더 위치 줄에서 간다. 폴더를 고르지 않아도 줄의 높이가 같아 격자가 밀리지 않는다.
    click(window, 'nav[aria-label="폴더 위치"] li:first-child button')
    wait_folder(window, '')
    assert len(page.visible_ids) == 52 and crumbs(window) == ['영상 전체']
    assert box(window, '#library-grid') == grid
    assert js(window, "document.querySelector('button[aria-label=\"상위 폴더\"]').disabled") is True


def test_tree_opens_watched_folders_only_and_orders_numbers_as_numbers(open_window, library):
    window = open_window(folders_open=True)
    page, root = window.library_page, root_name(library)
    wait_for(lambda: js(window, '!!document.getElementById("library-folder-panel")'))
    # 처음에는 감시 폴더 바로 아래까지만 펼친다. 영상 전체 행은 등록 영상 수를, 폴더는 하위까지 합친 수를 보인다.
    assert tree(window) == ['영상 전체 52', root + ' 48', '애니 8', '영화 40', '직접 추가 4']
    assert js(window, "document.querySelector('#library-folders [role=treeitem]:nth-of-type(3)').getAttribute('aria-expanded')") == 'false'

    # 화살표 자리는 행 높이만큼 길다. 눌러 펴면 숫자를 수로 읽는 순서로 놓이고(2화가 10화보다 앞), 펼침은 저장된다.
    toggle = box(window, '#library-folders [role=treeitem]:nth-of-type(3) [data-slot=folder-toggle]')
    row = box(window, '#library-folders [role=treeitem]:nth-of-type(3)')
    assert toggle['height'] == row['height'] and toggle['width'] >= 20
    click(window, '#library-folders [role=treeitem]:nth-of-type(3) [data-slot=folder-toggle]')
    anime = folder_id(library, '애니')
    wait_for(lambda: page.options['toggled_folders'] == [anime])
    wait_for(lambda: tree(window) == ['영상 전체 52', root + ' 48', '애니 8', '2화 3', '10화 3', '영화 40', '직접 추가 4'])
    # 화살표만 눌렀으므로 폴더는 옮기지 않는다.
    assert page.options['folder'] == '' and library.library_view_options()['toggled_folders'] == [anime]

    # 고른 폴더의 상위를 접으면 그 상위 폴더로 옮겨 간다.
    click_folder(window, '10화')
    wait_folder(window, folder_id(library, '애니', '10화'))
    click(window, '#library-folders [role=treeitem]:nth-of-type(3) [data-slot=folder-toggle]')
    wait_folder(window, anime)
    wait_for(lambda: tree(window) == ['영상 전체 52', root + ' 48', '애니 8', '영화 40', '직접 추가 4'])
    assert page.options['toggled_folders'] == []


def test_saved_folder_inside_collapsed_parent_is_shown_in_tree(open_window, library):
    # 접힌 폴더 아래의 폴더가 골라져 있으면(옛 저장값을 새 기본 펼침으로 읽었을 때 등) 그 폴더까지의 길은 펼쳐 보인다.
    deep = folder_id(library, '애니', '2화')
    window = open_window(folders_open=True, folder=deep)
    root = root_name(library)
    wait_for(lambda: js(window, '!!document.getElementById("library-folder-panel")'))
    assert tree(window) == ['영상 전체 52', root + ' 48', '애니 8', '2화 3', '10화 3', '영화 40', '직접 추가 4']
    assert js(window, SELECTED_FOLDER) == '2화' and crumbs(window) == ['영상 전체', root_name(library), '애니', '2화']


def test_back_and_forward_restore_folder_scroll_and_selected_card(open_window, library):
    window = open_window(folders_open=True)
    page = window.library_page
    wait_for(lambda: js(window, '!!document.getElementById("library-folder-panel")'))
    back, forward = 'button[aria-label="뒤로"]', 'button[aria-label="앞으로"]'
    disabled = lambda selector: js(window, f"document.querySelector('{selector}').disabled")
    assert disabled(back) and disabled(forward)

    # 영상 전체에서 몇 줄 내려 카드를 고르고 영화 폴더로 간다. 새 폴더는 맨 위에서 시작하고 첫 카드가 골라진다.
    picked = scroll_and_pick(window, 700)
    before = place(window, picked)
    click_folder(window, '영화')
    movies = folder_id(library, '영화')
    wait_folder(window, movies)
    wait_for(lambda: js(window, f'{GRID}.scrollTop') == 0)
    assert page.selected_id == page.visible_ids[0] and not disabled(back) and disabled(forward)
    inside = scroll_and_pick(window, 400)
    inside_place = place(window, inside)

    # 뒤로: 영상 전체로 돌아가 그때 보던 자리와 고른 카드를 되살린다.
    click(window, back)
    wait_folder(window, '')
    wait_for(lambda: page.selected_id == picked)
    wait_for(lambda: place(window, picked)['top'] == before['top'])
    assert near(place(window, picked)['y'], before['y']) and disabled(back) and not disabled(forward)
    assert js(window, f"{GRID}.getAttribute('aria-activedescendant')") == f'video-{picked}'

    # 앞으로(Alt+→): 영화 폴더의 자리와 카드도 되살린다. 격자에 초점이 있어도 페이지가 받는다.
    js(window, f'{GRID}.focus(); true')
    QTest.keyClick(view(window), Qt.Key.Key_Right, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, movies)
    wait_for(lambda: page.selected_id == inside)
    wait_for(lambda: place(window, inside)['top'] == inside_place['top'])
    assert near(place(window, inside)['y'], inside_place['y']) and disabled(forward)

    # Alt+←도 뒤로다. Alt+↑는 상위 폴더로 가며 새 기록 칸을 쌓아, 앞으로 기록은 사라진다.
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, '')
    wait_for(lambda: page.selected_id == picked)
    QTest.keyClick(view(window), Qt.Key.Key_Right, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, movies)
    QTest.keyClick(view(window), Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, folder_id(library))
    assert crumbs(window) == ['영상 전체', root_name(library)] and disabled(forward) and not disabled(back)
    # 마우스 옆 단추도 같은 기록을 오간다. 누른 자리의 카드로 초점이 옮겨 가지 않는다.
    center = box(window, '#library-grid')
    point = QPoint(round(center['left'] + 100), round(center['top'] + 100))
    QTest.mouseClick(view(window), Qt.MouseButton.BackButton, Qt.KeyboardModifier.NoModifier, point)
    wait_folder(window, movies)
    QTest.mouseClick(view(window), Qt.MouseButton.ForwardButton, Qt.KeyboardModifier.NoModifier, point)
    wait_folder(window, folder_id(library))
    assert js(window, "document.activeElement?.id ?? ''") == 'library-grid'
    # 기록은 보기 조건에 저장하지 않는다.
    assert set(library.library_view_options()) == set(default_options())


def test_arrow_keys_in_tree_are_one_history_step_and_home_end_move_to_edges(open_window, library):
    window = open_window(folders_open=True)
    page = window.library_page
    wait_for(lambda: js(window, '!!document.getElementById("library-folder-panel")'))
    click_folder(window, '영화')
    movies = folder_id(library, '영화')
    wait_folder(window, movies)
    wait_for(lambda: js(window, "document.activeElement?.id ?? ''") == 'library-folders')
    # 방향키로 연달아 옮긴 것(영화 → 직접 추가 → 영상 전체 → 직접 추가)은 기록에서 한 칸이다.
    QTest.keyClick(view(window), Qt.Key.Key_Down)
    wait_folder(window, 'direct')
    QTest.keyClick(view(window), Qt.Key.Key_Home)
    wait_folder(window, '')
    QTest.keyClick(view(window), Qt.Key.Key_End)
    wait_folder(window, 'direct')
    assert js(window, SELECTED_FOLDER) == '직접 추가' and crumbs(window) == ['영상 전체', '직접 추가']
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, movies)
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, '')
    assert js(window, "document.querySelector('button[aria-label=\"뒤로\"]').disabled") is True
    assert page.options['folder'] == ''


def test_panel_width_changes_by_keys_and_drag_and_is_saved(open_window, library):
    window = open_window(folders_open=True)
    page = window.library_page
    wait_for(lambda: js(window, '!!document.getElementById("library-folder-panel")'))
    rem = js(window, 'parseFloat(getComputedStyle(document.documentElement).fontSize)')
    width = lambda: box(window, '#library-folder-panel')['width'] / rem
    separator = '[role=separator][aria-label="폴더 패널 폭"]'
    assert width() == FOLDER_PANEL_WIDTH['default'] and js(window, f"{GRID}.getAttribute('aria-colcount')") == '3'
    selected = scroll_and_pick(window, 500)
    before = place(window, selected)

    # 경계선은 트리 다음 Tab 자리이고(격자에서 Shift+Tab), ←/→로 0.5rem씩 바꾼다. 바꾼 폭은 저장된다.
    js(window, f'{GRID}.focus(); true')
    QTest.keyClick(view(window), Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
    wait_for(lambda: js(window, "document.activeElement?.getAttribute('aria-label')") == '폴더 패널 폭')
    for _ in range(2):
        QTest.keyClick(view(window), Qt.Key.Key_Right)
    wait_for(lambda: page.options['folder_panel_width'] == FOLDER_PANEL_WIDTH['default'] + 1)
    wait_for(lambda: width() == FOLDER_PANEL_WIDTH['default'] + 1)
    assert library.library_view_options()['folder_panel_width'] == FOLDER_PANEL_WIDTH['default'] + 1
    # 폭이 바뀌어 열 수가 달라져도 고른 카드는 같은 세로 위치에 남는다(#263).
    wait_for(lambda: place(window, selected)['columns'] == 2)
    assert near(place(window, selected)['y'], before['y']) and page.selected_id == selected

    # 최소 폭보다 좁아지지 않는다. Enter는 기본 폭으로 되돌린다.
    for _ in range(12):
        QTest.keyClick(view(window), Qt.Key.Key_Left)
    wait_for(lambda: page.options['folder_panel_width'] == FOLDER_PANEL_WIDTH['min'])
    wait_for(lambda: width() == FOLDER_PANEL_WIDTH['min'])
    QTest.keyClick(view(window), Qt.Key.Key_Return)
    wait_for(lambda: page.options['folder_panel_width'] == FOLDER_PANEL_WIDTH['default'])
    wait_for(lambda: place(window, selected)['columns'] == 3)
    assert near(place(window, selected)['y'], before['y'])

    # 끌어서 넓힌다. 격자에 카드 한 열이 남는 폭에서 멈추고, 놓을 때 그 폭을 저장한다.
    handle = box(window, separator)
    start = QPoint(round(handle['left'] + handle['width'] / 2), round(handle['top'] + 200))
    target = view(window)
    QTest.mousePress(target, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(target, start + QPoint(48, 0))
    wait_for(lambda: near(width() * rem, FOLDER_PANEL_WIDTH['default'] * rem + 48))
    # 끄는 동안에는 저장하지 않는다.
    assert page.options['folder_panel_width'] == FOLDER_PANEL_WIDTH['default']
    QTest.mouseMove(target, start + QPoint(2000, 0))
    wait_for(lambda: js(window, f"{GRID}.getAttribute('aria-colcount')") == '1')
    room = box(window, '#library-grid')
    card = js(window, f"parseFloat(getComputedStyle({GRID}).getPropertyValue('--grid-card-width')) * {rem}")
    assert room['width'] >= card, (room, card)
    QTest.mouseRelease(target, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start + QPoint(2000, 0))
    wait_for(lambda: page.options['folder_panel_width'] > FOLDER_PANEL_WIDTH['default'] + 3)
    saved = page.options['folder_panel_width']
    assert near(width() * rem, saved * rem) and library.library_view_options()['folder_panel_width'] == saved
    assert js(window, 'document.documentElement.scrollWidth - document.documentElement.clientWidth') <= 0


def test_long_location_folds_leading_folders_into_menu(open_window, library):
    deep = library.watched / ('아주 긴 하위 폴더 이름 ' * 4).strip() / ('둘째 긴 폴더 이름 ' * 4).strip() / ('셋째 긴 폴더 이름 ' * 4).strip() / '마지막'
    deep.mkdir(parents=True)
    (deep / 'deep.mkv').write_bytes(b'deep')
    library.add_file(deep / 'deep.mkv')
    window = open_window(folder=folder_id(library, *deep.relative_to(library.watched).parts))
    # 길이 줄보다 길면 앞쪽 폴더부터 "…" 메뉴로 접는다. 마지막 폴더는 늘 보이고 줄 밖으로 넘치지 않는다.
    shown = crumbs(window)
    assert shown[-1] == '마지막' and shown[0] == '' and len(shown) < 6, shown
    nav, last = box(window, 'nav[aria-label="폴더 위치"]'), box(window, 'nav[aria-label="폴더 위치"] [aria-current=location]')
    assert last['right'] <= nav['right'] + 0.5 and js(window, 'document.documentElement.scrollWidth - document.documentElement.clientWidth') <= 0
    # 접힌 폴더는 메뉴에서 골라 갈 수 있다.
    press(window, 'button[aria-label="접힌 상위 폴더"]')
    wait_for(lambda: js(window, "document.querySelectorAll('[role=menu] [role=menuitem]').length") > 0)
    items = json.loads(js(window, "JSON.stringify([...document.querySelectorAll('[role=menu] [role=menuitem]')].map(e => e.innerText))"))
    assert items[:2] == ['영상 전체', root_name(library)]
    click(window, '[role=menu] [role=menuitem]:nth-of-type(2)')
    wait_folder(window, folder_id(library))
    assert crumbs(window) == ['영상 전체', root_name(library)]


def test_location_folds_and_unfolds_when_window_width_changes(open_window, library):
    middle = library.watched / '가운데 길이 폴더 하나' / '가운데 길이 폴더 둘' / '가운데 길이 폴더 셋' / '끝'
    middle.mkdir(parents=True)
    (middle / 'middle.mkv').write_bytes(b'middle')
    library.add_file(middle / 'middle.mkv')
    window = open_window(folder=folder_id(library, *middle.relative_to(library.watched).parts))
    whole = ['영상 전체', root_name(library), '가운데 길이 폴더 하나', '가운데 길이 폴더 둘', '가운데 길이 폴더 셋', '끝']
    assert crumbs(window) == whole
    # 다른 것은 그대로 두고 창만 좁혀도 접고, 다시 넓히면 편다.
    window.resize(620, 720)
    wait_for(lambda: crumbs(window)[0] == '')
    shown = crumbs(window)
    assert shown[-1] == '끝' and len(shown) < len(whole) + 1, shown
    nav, last = box(window, 'nav[aria-label="폴더 위치"]'), box(window, 'nav[aria-label="폴더 위치"] [aria-current=location]')
    assert last['right'] <= nav['right'] + 0.5
    window.resize(1100, 720)
    wait_for(lambda: crumbs(window) == whole)

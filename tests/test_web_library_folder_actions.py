"""폴더 메뉴·폴더에서 보기·글자로 찾기·폴더 위치 줄의 하위 폴더 목록을 실제 웹 셸(offscreen)에서 검증한다.

폴더 메뉴는 폴더를 옮기지 않고 그 자리의 폴더에 일을 한다. "폴더에서 보기"는 그 영상을 고른 채 도착하고 뒤로 한 번이면 떠난 곳이다.
"""
import json
import os
from pathlib import Path
import threading

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from qt_wait import wait_for
from test_web_library_folder_cards import ACTIVE, pick, record_plays, return_to_list, videos_in
from test_web_library_folders import (SELECTED_FOLDER, click_folder, crumbs, folder_id, library, open_window, root_name, shown_count,  # noqa: F401
                                      tree, wait_folder)
from test_web_library_loading import click, js
from test_web_library_place import box, place, press, view
from watching import watch

FOLDER_ITEMS = ['Windows 탐색기에서 열기', '위치 복사', '이 폴더 다시 검사']
EXPAND_ITEMS = ['하위 폴더 모두 펴기', '하위 폴더 모두 접기']
ITEMS = "[...document.querySelectorAll('[role=menu] [role=menuitem]')]"
FIND = 'document.getElementById("library-folder-find")'
FOCUS = "document.activeElement?.id ?? ''"
COUNT = "document.querySelector('[aria-label=\"라이브러리 등록·표시 개수\"]')"
SUBFOLDER_LISTS = """JSON.stringify([...document.querySelectorAll('nav[aria-label="폴더 위치"] button[aria-label$="의 하위 폴더"]')].map(e => e.getAttribute('aria-label').replace('의 하위 폴더', '')))"""


def panel(window):
    wait_for(lambda: js(window, '!!document.getElementById("library-folder-panel")'))


def row(window, name):
    """폴더 패널에서 그 이름인 행의 선택자."""
    found = js(window, f"[...document.querySelectorAll('#library-folders [role=treeitem]')].find(e => e.querySelector('.truncate').innerText === {json.dumps(name)})?.id ?? ''")
    assert found, (name, tree(window))
    return f'#{found}'


def right_click(window, selector):
    rect = box(window, selector)
    QTest.mouseClick(view(window), Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier,
                     QPoint(round((rect['left'] + rect['right']) / 2), round((rect['top'] + rect['bottom']) / 2)))


def menu(window):
    return json.loads(js(window, f'JSON.stringify({ITEMS}.map(e => e.innerText))'))


def menu_closed(window):
    wait_for(lambda: not js(window, "!!document.querySelector('[role=menu]')"))


def choose(window, text):
    """열린 메뉴에서 그 항목을 눌러 고르고 메뉴가 닫힐 때까지 기다린다."""
    rect = json.loads(js(window, f'JSON.stringify({ITEMS}[{menu(window).index(text)}].getBoundingClientRect())'))
    QTest.mouseClick(view(window), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     QPoint(round(rect['x'] + rect['width'] / 2), round(rect['y'] + rect['height'] / 2)))
    menu_closed(window)


def open_menu(window, selector, items):
    right_click(window, selector)
    wait_for(lambda: menu(window) == items)


def in_folder(core, *parts):
    """그 폴더에 바로 든 영상의 ID."""
    folder = core.watched.joinpath(*parts) if parts else None
    return [video.id for video in core.videos() if any(location.path.parent == folder for location in video.locations)]


def test_panel_row_menu_acts_on_the_folder_under_the_pointer_without_going_there(open_window, library, monkeypatch):
    opened = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(Path(url.toLocalFile())) or True)
    window = open_window(folders_open=True)
    page = window.library_page
    panel(window)
    # 하위 폴더가 없는 폴더의 메뉴에는 모두 펴기·접기가 없다. 메뉴를 열어도 폴더는 옮기지 않고, 메뉴가 열린 행은 면으로 보인다.
    open_menu(window, row(window, '영화'), FOLDER_ITEMS)
    assert page.options['folder'] == '' and js(window, SELECTED_FOLDER) == '영상 전체'
    looks = lambda name: json.loads(js(window, f"(() => {{ const s = getComputedStyle(document.querySelector('{row(window, name)}')); return JSON.stringify([s.backgroundColor, s.color]) }})()"))  # noqa: E731
    assert js(window, f"document.querySelector('{row(window, '영화')}').dataset.menu") == 'open'
    assert looks('영화')[0] != looks('애니')[0] and looks('영화')[1] != looks('애니')[1]
    choose(window, 'Windows 탐색기에서 열기')
    wait_for(lambda: opened == [library.watched / '영화'])

    # 하위 폴더가 있는 폴더에는 모두 펴기·접기가 가운데에 있다. 위치 복사는 그 폴더의 전체 경로를 복사한다.
    open_menu(window, row(window, '애니'), FOLDER_ITEMS[:2] + EXPAND_ITEMS + FOLDER_ITEMS[2:])
    choose(window, '위치 복사')
    wait_for(lambda: QApplication.clipboard().text() == str(library.watched / '애니'))
    assert page.options['folder'] == '' and js(window, SELECTED_FOLDER) == '영상 전체'

    # 열지 못하면(폴더가 옮겨졌거나 드라이브가 끊김) 그 위치를 넣어 알린다.
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: False)
    open_menu(window, row(window, '영화'), FOLDER_ITEMS)
    choose(window, 'Windows 탐색기에서 열기')
    wait_for(lambda: '폴더를 열지 못했습니다' in js(window, "document.querySelector('[data-slot=notice][data-tone=error]')?.innerText ?? ''"))
    assert str(library.watched / '영화') in js(window, "document.querySelector('[data-slot=notice][data-tone=error]').innerText")


def test_panel_row_menu_starts_with_resume_only_for_folders_that_have_a_target(open_window, library, monkeypatch):
    started = record_plays(monkeypatch)
    target = videos_in(library, '애니', '2화')[0]
    watch(library, target, 40)
    watch(library, next(video.id for video in library.videos() if video.locations[0].path.parent.name == '따로'), 40)
    window = open_window(folders_open=True)
    page, core = window.library_page, window.core
    panel(window)
    selected = page.selected_id
    open_menu(window, row(window, '영화'), FOLDER_ITEMS)
    QTest.keyClick(view(window), Qt.Key.Key_Escape)
    menu_closed(window)
    open_menu(window, row(window, '영상 전체'), EXPAND_ITEMS)
    QTest.keyClick(view(window), Qt.Key.Key_Escape)
    menu_closed(window)
    right_click(window, row(window, '직접 추가'))
    QTest.qWait(300)
    assert not js(window, "!!document.querySelector('[role=menu]')")
    open_menu(window, row(window, '애니'), ['이어보기'] + FOLDER_ITEMS[:2] + EXPAND_ITEMS + FOLDER_ITEMS[2:])
    QTest.keyClick(view(window), Qt.Key.Key_Down)
    wait_for(lambda: js(window, "document.activeElement?.innerText ?? ''") == '이어보기')
    QTest.keyClick(view(window), Qt.Key.Key_Return)
    wait_for(lambda: core.playback.session is not None)
    assert started == [('clip 003', 37)] and core.playback.session.video_id == target
    assert window.playback_list == tuple(core.library_folder_scope({**page.options, 'folder': folder_id(library, '애니')})) and len(window.playback_list) == 8
    assert window.playback_list_name == '애니'
    return_to_list(window)
    menu_closed(window)
    assert (page.options['folder'], page.selected_id, page.selected_folder) == ('', selected, None) and js(window, SELECTED_FOLDER) == '영상 전체'


def test_rescan_from_the_menu_registers_new_files_of_that_folder_only(open_window, library, monkeypatch):
    window = open_window(folders_open=True)
    page, root = window.library_page, root_name(library)
    panel(window)
    for folder in ('애니', '영화'):
        (library.watched / folder / 'new.mkv').write_bytes(f'new in {folder}'.encode())
    # 검사를 붙잡아 두어 검사 중의 메뉴를 본다.
    gate, scan = threading.Event(), library.scan
    monkeypatch.setattr(library, 'scan', lambda **options: gate.wait(60) and scan(**options))
    open_menu(window, row(window, '영화'), FOLDER_ITEMS)
    choose(window, '이 폴더 다시 검사')
    wait_for(lambda: page.worker is not None)
    try:
        # 검사는 한 번에 하나만 돈다. 검사 중에는 다시 검사를 고를 수 없고, 열기와 복사는 그대로 쓴다.
        right_click(window, row(window, '애니'))
        wait_for(lambda: json.loads(js(window, f"JSON.stringify({ITEMS}.map(e => e.hasAttribute('data-disabled')))")) == [False, False, False, False, True])
        QTest.keyClick(view(window), Qt.Key.Key_Escape)
        menu_closed(window)
    finally:
        gate.set()
    # 영화에 새로 든 파일만 등록된다. 애니의 새 파일은 그대로다.
    wait_for(lambda: page.worker is None and len(page.video_ids) == 53)
    wait_for(lambda: tree(window) == ['영상 전체 53', root + ' 49', '애니 8', '영화 41', '직접 추가 4'])
    assert not any(location.path == library.watched / '애니' / 'new.mkv' for video in library.videos() for location in video.locations)


def test_expand_and_collapse_all_from_the_menu(open_window, library):
    window = open_window(folders_open=True)
    page, root = window.library_page, root_name(library)
    anime, ten = folder_id(library, '애니'), folder_id(library, '애니', '10화')
    panel(window)
    # 직접 추가는 디스크의 폴더가 아니고 하위 폴더도 없어 메뉴가 열리지 않는다.
    right_click(window, row(window, '직접 추가'))
    QTest.qWait(300)
    assert not js(window, "!!document.querySelector('[role=menu]')") and page.options['folder'] == ''
    # 영상 전체에는 모두 펴기·접기만 있다. 펴면 트리 전체가 펴지고 펼침이 저장된다.
    open_menu(window, row(window, '영상 전체'), EXPAND_ITEMS)
    choose(window, '하위 폴더 모두 펴기')
    wait_for(lambda: tree(window) == ['영상 전체 52', root + ' 48', '애니 8', '2화 3', '10화 3', '영화 40', '직접 추가 4'])
    wait_for(lambda: library.library_view_options()['toggled_folders'] == [anime])

    # 고른 폴더가 접혀 가려지면 화살표로 접을 때처럼 접은 폴더로 옮겨 간다.
    click_folder(window, '10화')
    wait_folder(window, ten)
    open_menu(window, row(window, root), FOLDER_ITEMS[:2] + EXPAND_ITEMS + FOLDER_ITEMS[2:])
    choose(window, '하위 폴더 모두 접기')
    wait_folder(window, folder_id(library))
    wait_for(lambda: tree(window) == ['영상 전체 52', root + ' 48', '직접 추가 4'])
    assert page.options['toggled_folders'] == [folder_id(library)]
    # 뒤로 가면 접기 전의 폴더다. 그 폴더까지의 길은 다시 펴져 보인다.
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, ten)
    wait_for(lambda: js(window, SELECTED_FOLDER) == '10화')


def test_menu_key_opens_the_menu_of_the_selected_row_and_of_the_selected_folder_card(open_window, library, monkeypatch):
    opened = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(Path(url.toLocalFile())) or True)
    window = open_window(folders_open=True)
    page, anime = window.library_page, folder_id(library, '애니')
    panel(window)
    click_folder(window, '애니')
    wait_folder(window, anime)
    wait_for(lambda: js(window, FOCUS) == 'library-folder-find')
    # 메뉴 키는 고른 행의 메뉴를 열고 첫 항목에 초점을 둔다. Enter로 고르고, 닫히면 초점이 트리로 돌아와 방향키가 이어진다.
    QTest.keyClick(view(window), Qt.Key.Key_Menu)
    wait_for(lambda: menu(window) == FOLDER_ITEMS[:2] + EXPAND_ITEMS + FOLDER_ITEMS[2:])
    wait_for(lambda: js(window, "document.activeElement?.innerText ?? ''") == 'Windows 탐색기에서 열기')
    # 메뉴 안의 방향키는 메뉴만 옮긴다. 뒤의 폴더는 그대로다.
    QTest.keyClick(view(window), Qt.Key.Key_Down)
    wait_for(lambda: js(window, "document.activeElement?.innerText ?? ''") == '위치 복사')
    QTest.keyClick(view(window), Qt.Key.Key_Up)
    wait_for(lambda: js(window, "document.activeElement?.innerText ?? ''") == 'Windows 탐색기에서 열기')
    assert page.options['folder'] == anime
    QTest.keyClick(view(window), Qt.Key.Key_Return)
    menu_closed(window)
    wait_for(lambda: opened == [library.watched / '애니'])
    wait_for(lambda: js(window, FOCUS) == 'library-folder-find')
    QTest.keyClick(view(window), Qt.Key.Key_Down)
    wait_folder(window, folder_id(library, '영화'))
    QTest.keyClick(view(window), Qt.Key.Key_Up)
    wait_folder(window, anime)

    # 격자의 폴더 카드도 같은 메뉴다(모두 펴기·접기는 패널에만 있다). Shift+F10은 고른 카드의, 우클릭은 그 자리 카드의 메뉴를 연다.
    click(window, '#folder-card-0')
    wait_for(lambda: page.selected_folder == folder_id(library, '애니', '2화') and js(window, ACTIVE) == 'folder-card-0')
    QTest.keyClick(view(window), Qt.Key.Key_F10, Qt.KeyboardModifier.ShiftModifier)
    wait_for(lambda: menu(window) == FOLDER_ITEMS)
    choose(window, 'Windows 탐색기에서 열기')
    wait_for(lambda: opened == [library.watched / '애니', library.watched / '애니' / '2화'])
    open_menu(window, '#folder-card-1', FOLDER_ITEMS)
    choose(window, '위치 복사')
    wait_for(lambda: QApplication.clipboard().text() == str(library.watched / '애니' / '10화'))
    # 메뉴는 폴더로 들어가지 않는다.
    assert page.options['folder'] == anime


def test_show_in_folder_arrives_with_the_video_selected_and_is_one_history_step(open_window, library):
    window = open_window()
    page = window.library_page
    anime, movies = folder_id(library, '애니'), folder_id(library, '영화')
    # 카드 메뉴에서는 "재생" 바로 뒤에 있다. 영상 전체의 첫 화면에 보이는, 애니에 바로 든 영상에서 고른다.
    first = next(video_id for video_id in page.visible_ids if video_id in in_folder(library, '애니') and place(window, video_id)['full'])
    right_click(window, f'#video-{first}')
    wait_for(lambda: menu(window)[:2] == ['재생', '폴더에서 보기'])
    choose(window, '폴더에서 보기')
    wait_folder(window, anime)
    wait_for(lambda: page.selected_id == first and js(window, ACTIVE) == f'video-{first}')
    assert crumbs(window) == ['영상 전체', root_name(library), '애니']
    # 뒤로 한 번이면 떠난 곳이다.
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, '')
    assert js(window, "document.querySelector('button[aria-label=\"뒤로\"]').disabled") is True

    # 상세 패널의 "다른 작업"에서는 맨 앞이다. 폴더에서 한참 아래에 놓이는 영상도 보이는 데까지 옮겨져 도착한다.
    last = [video_id for video_id in page.visible_ids if video_id in in_folder(library, '영화')][-1]
    pick(window, last)
    press(window, 'button[aria-label="다른 작업"]')
    wait_for(lambda: menu(window)[:1] == ['폴더에서 보기'])
    choose(window, '폴더에서 보기')
    wait_folder(window, movies)
    wait_for(lambda: page.selected_id == last and place(window, last)['full'])
    assert page.visible_ids[-1] == last and place(window, last)['top'] > 0

    # 이미 그 폴더를 보고 있으면 그 영상을 고르기만 한다. 기록은 쌓이지 않는다.
    js(window, 'document.getElementById("library-grid").scrollTop = 0; true')
    other = next(video_id for video_id in page.visible_ids if video_id != last and place(window, video_id)['full'])
    right_click(window, f'#video-{other}')
    wait_for(lambda: menu(window)[:2] == ['재생', '폴더에서 보기'])
    choose(window, '폴더에서 보기')
    wait_for(lambda: page.selected_id == other)
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, '')


def test_show_in_folder_goes_to_direct_group_and_asks_when_the_video_sits_in_several_folders(open_window, library):
    # 애니에 든 영상과 같은 파일을 영화에도 두어, 한 영상이 두 폴더에 있게 한다.
    twin = in_folder(library, '애니')[0]
    source = next(location.path for video in library.videos() if video.id == twin for location in video.locations)
    (library.watched / '영화' / 'twin.mkv').write_bytes(source.read_bytes())
    library.add_file(library.watched / '영화' / 'twin.mkv')
    assert len(library.videos()) == 52
    window = open_window()
    page = window.library_page

    # 감시 폴더 밖에서 직접 추가한 영상은 직접 추가로 간다.
    direct = next(video.id for video in library.videos() if all(library.watched not in location.path.parents for location in video.locations))
    pick(window, direct)
    press(window, 'button[aria-label="다른 작업"]')
    wait_for(lambda: menu(window)[:1] == ['폴더에서 보기'])
    choose(window, '폴더에서 보기')
    wait_folder(window, 'direct')
    wait_for(lambda: page.selected_id == direct and crumbs(window) == ['영상 전체', '직접 추가'])

    # 여러 폴더에 있으면 어느 폴더에서 볼지 묻는다. 목록은 폴더 패널과 같은 순서이고 위치가 함께 보인다.
    click(window, 'nav[aria-label="폴더 위치"] li:first-child button')
    wait_folder(window, '')
    pick(window, twin)
    press(window, 'button[aria-label="다른 작업"]')
    wait_for(lambda: menu(window)[:1] == ['폴더에서 보기'])
    choose(window, '폴더에서 보기')
    rows = "[...document.querySelectorAll('[role=dialog] [aria-label=\"이 영상이 든 폴더\"] button')]"
    wait_for(lambda: js(window, f'{rows}.length') == 2)
    assert json.loads(js(window, f"JSON.stringify({rows}.map(e => e.innerText.split('\\n').map(s => s.trim()).filter(Boolean)))")) == [
        ['애니', str(library.watched / '애니')], ['영화', str(library.watched / '영화')]]
    assert page.options['folder'] == ''
    # ↓로 옮겨 Enter로 고른다.
    js(window, f'{rows}[0].focus(); true')
    QTest.keyClick(view(window), Qt.Key.Key_Down)
    wait_for(lambda: js(window, f'document.activeElement === {rows}[1]'))
    QTest.keyClick(view(window), Qt.Key.Key_Return)
    wait_folder(window, folder_id(library, '영화'))
    wait_for(lambda: page.selected_id == twin and not js(window, "!!document.querySelector('[role=dialog]')"))


def compose(window, *values):
    """조합을 끝내지 않고 입력을 이어 보낸다. 각 입력 직후 선택된 폴더를 돌려준다."""
    return json.loads(js(window, f"""(() => {{
      const input = {FIND}, names = [];
      if (!window.mvmComposing) input.dispatchEvent(new CompositionEvent('compositionstart', {{bubbles: true, data: ''}}));
      window.mvmComposing = true;
      for (const value of {json.dumps(values, ensure_ascii=False)}) {{
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, value);
        input.dispatchEvent(new InputEvent('input', {{bubbles: true, data: value, inputType: 'insertCompositionText', isComposing: true}}));
        input.dispatchEvent(new CompositionEvent('compositionupdate', {{bubbles: true, data: value}}));
        names.push({SELECTED_FOLDER});
      }}
      return JSON.stringify(names)
    }})()"""))


def test_typing_goes_to_the_folder_whose_name_starts_with_it(open_window, library):
    anime, movies = folder_id(library, '애니'), folder_id(library, '영화')
    two, ten = folder_id(library, '애니', '2화'), folder_id(library, '애니', '10화')
    # 이어 친 글자를 붙여 읽는지 가르려고 "1"로 시작하는 폴더를 둘 둔다.
    (library.watched / '애니' / '12화').mkdir()
    (library.watched / '애니' / '12화' / 'clip 900.mkv').write_bytes(b'video 900')
    library.add_file(library.watched / '애니' / '12화' / 'clip 900.mkv')
    twelve = folder_id(library, '애니', '12화')
    window = open_window(folders_open=True, toggled_folders=[anime])
    page, root = window.library_page, root_name(library)
    panel(window)
    assert tree(window) == ['영상 전체 53', root + ' 49', '애니 9', '2화 3', '10화 3', '12화 1', '영화 40', '직접 추가 4']
    click_folder(window, '영화')
    wait_folder(window, movies)
    wait_for(lambda: js(window, FOCUS) == 'library-folder-find')
    # 친 글자로 시작하는 폴더로 간다. 이어서 친 글자는 붙여 읽어 "1" 다음의 "2"는 2화가 아니라 12화다.
    QTest.keyClicks(view(window), '12')
    wait_folder(window, twelve)
    # 맞는 폴더가 없는 글자는 아무것도 옮기지 않는다.
    QTest.keyClicks(view(window), 'z')
    QTest.qWait(150)
    assert page.options['folder'] == twelve and js(window, SELECTED_FOLDER) == '12화'
    # 1초쯤 치지 않으면 친 글자를 잊고 새로 찾는다.
    wait_for(lambda: js(window, f'{FIND}.value') == '')
    QTest.keyClicks(view(window), '2')
    wait_folder(window, two)
    wait_for(lambda: js(window, f'{FIND}.value') == '')

    # 한글은 조합 중에도 찾는다. 같은 낱자 하나는 그 글자로 시작하는 다음 폴더로 돌아가며 간다(2화 다음의 영화).
    compose(window, 'ㅇ')
    wait_folder(window, movies)
    # "애니"를 치는 도중의 "앤"도 애니에 맞는다(받침으로 잠깐 붙은 첫소리).
    compose(window, '애')
    wait_folder(window, anime)
    compose(window, '앤', '애니')
    QTest.qWait(200)
    assert page.options['folder'] == anime and js(window, SELECTED_FOLDER) == '애니'
    # 글자로 옮긴 것은 방향키처럼 연달아 한 칸이다. 뒤로 한 번이면 눌러서 간 영화다.
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, movies)

    # 한글 입력기는 마지막 글자("니")를 다음 키가 올 때까지 조합 중으로 쥐고 있다. 그대로 1초쯤 쉬면 앞서 친 "애니"는 잊고,
    # 이어 친 글자만 읽는다. "니"에 받침으로 붙은 ㅇ 하나는 영화 다음의 ㅇ인 영상 전체로, "영화"는 영화로 간다.
    QTest.qWait(1300)
    assert js(window, FOCUS) == 'library-folder-find' and js(window, f'{FIND}.value') == '애니'
    compose(window, '애닝')
    wait_folder(window, '')
    compose(window, '애니여', '애니영', '애니영ㅎ', '애니영화')
    wait_folder(window, movies)
    # 조합이 끝나고 한동안 치지 않으면 입력란이 비워진다.
    js(window, f"{FIND}.dispatchEvent(new CompositionEvent('compositionend', {{bubbles: true, data: '화'}})); true")
    wait_for(lambda: js(window, f'{FIND}.value') == '')
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, '')


def end_composition(window, data):
    js(window, f"""(() => {{
      window.mvmComposing = false;
      {FIND}.dispatchEvent(new CompositionEvent('compositionend', {{bubbles: true, data: {json.dumps(data, ensure_ascii=False)}}}));
      return true
    }})()""")


def add_folders(library, *names):
    for index, name in enumerate(names, 901):
        (library.watched / name).mkdir()
        (library.watched / name / f'clip {index}.mkv').write_bytes(f'video {index}'.encode())
        library.add_file(library.watched / name / f'clip {index}.mkv')


def stays(window, value, name):
    compose(window, value)
    QTest.qWait(150)
    assert js(window, f'{FIND}.value') == value and js(window, SELECTED_FOLDER) == name


def typing_from_alps(open_window, library):
    add_folders(library, 'Alps', 'Amber', '가나다', '가을', '각도')
    window = open_window(folders_open=True)
    panel(window)
    assert tree(window) == ['영상 전체 57', root_name(library) + ' 53', 'Alps 1', 'Amber 1', '가나다 1', '가을 1', '각도 1', '애니 8', '영화 40', '직접 추가 4']
    click_folder(window, 'Alps')
    wait_folder(window, folder_id(library, 'Alps'))
    wait_for(lambda: js(window, FOCUS) == 'library-folder-find')
    return window


def backspace(window, value):
    QTest.keyClick(view(window), Qt.Key.Key_Backspace)
    wait_for(lambda: js(window, f'{FIND}.value') == value)


def forgotten(window):
    wait_for(lambda: js(window, f'{FIND}.value') == '')


def from_alps_again(window, library):
    forgotten(window)
    click_folder(window, 'Alps')
    wait_folder(window, folder_id(library, 'Alps'))


def test_repeating_a_hangul_syllable_goes_round_the_folders_that_start_with_it(open_window, library):
    add_folders(library, '가나다', '가을', '감자')
    first, second = folder_id(library, '가나다'), folder_id(library, '가을')
    window = open_window(folders_open=True)
    page, root = window.library_page, root_name(library)
    panel(window)
    assert tree(window) == ['영상 전체 55', root + ' 51', '가나다 1', '가을 1', '감자 1', '애니 8', '영화 40', '직접 추가 4']
    assert root.startswith('감시')
    click_folder(window, root)
    wait_folder(window, folder_id(library))
    wait_for(lambda: js(window, FOCUS) == 'library-folder-find')

    compose(window, 'ㄱ')
    wait_folder(window, first)
    stays(window, '가', '가나다')
    assert page.options['folder'] == first
    stays(window, '각', '가나다')
    assert page.options['folder'] == first
    compose(window, '가가')
    wait_folder(window, second)
    stays(window, '가각', '가을')
    assert page.options['folder'] == second
    compose(window, '가가가')
    wait_folder(window, first)
    assert js(window, SELECTED_FOLDER) == '가나다'


def test_repeating_a_hangul_syllable_passes_over_a_folder_that_the_half_typed_next_one_reached(open_window, library):
    window = typing_from_alps(open_window, library)
    first, second, angle = (folder_id(library, name) for name in ('가나다', '가을', '각도'))
    compose(window, 'ㄱ')
    wait_folder(window, first)
    stays(window, '가', '가나다')
    compose(window, '각')
    wait_folder(window, angle)
    compose(window, '가가')
    wait_folder(window, second)
    end_composition(window, '가')
    QTest.qWait(150)
    assert window.library_page.options['folder'] == second and js(window, SELECTED_FOLDER) == '가을'
    stays(window, '가각', '가을')
    compose(window, '가가가')
    wait_folder(window, first)
    assert js(window, SELECTED_FOLDER) == '가나다'


def test_repeating_a_hangul_syllable_confirmed_each_time_passes_over_the_half_typed_folder_too(open_window, library):
    window = typing_from_alps(open_window, library)
    first, second = folder_id(library, '가나다'), folder_id(library, '가을')
    compose(window, 'ㄱ', '가')
    wait_folder(window, first)
    end_composition(window, '가')
    compose(window, '가ㄱ', '가가')
    wait_folder(window, second)
    end_composition(window, '가')
    QTest.qWait(150)
    assert window.library_page.options['folder'] == second and js(window, SELECTED_FOLDER) == '가을'
    compose(window, '가가ㄱ', '가가가')
    wait_folder(window, first)
    assert js(window, SELECTED_FOLDER) == '가나다'


def test_typing_a_syllable_with_a_final_consonant_stays_on_the_folder_that_starts_with_it(open_window, library):
    window = typing_from_alps(open_window, library)
    angle = folder_id(library, '각도')
    compose(window, 'ㄱ', '가', '각')
    wait_folder(window, angle)
    QTest.qWait(150)
    assert window.library_page.options['folder'] == angle and js(window, SELECTED_FOLDER) == '각도'
    end_composition(window, '각')
    stays(window, '각ㄷ', '각도')
    stays(window, '각도', '각도')
    assert window.library_page.options['folder'] == angle


def test_other_repeats_and_joined_syllables_go_where_they_went_before(open_window, library):
    window = typing_from_alps(open_window, library)
    alps, amber, first, second, angle = (folder_id(library, name) for name in ('Alps', 'Amber', '가나다', '가을', '각도'))

    QTest.keyClicks(view(window), 'a')
    wait_folder(window, amber)
    QTest.keyClicks(view(window), 'a')
    wait_folder(window, alps)
    forgotten(window)

    compose(window, 'ㄱ')
    wait_folder(window, first)
    compose(window, 'ㄱㄱ')
    wait_folder(window, second)
    compose(window, 'ㄱㄱㄱ')
    wait_folder(window, angle)
    end_composition(window, 'ㄱ')
    forgotten(window)

    click_folder(window, 'Alps')
    wait_folder(window, alps)
    compose(window, '가')
    wait_folder(window, first)
    compose(window, '가가')
    wait_folder(window, second)
    end_composition(window, '가')
    forgotten(window)
    compose(window, '가가')
    wait_folder(window, first)
    end_composition(window, '가')
    forgotten(window)

    # 40편짜리 영화 격자까지 기다리면 1초가 지나 이어 치기 대신 새 검색을 검사하게 된다.
    movie_row = row(window, '영화')
    assert compose(window, '가') == ['가나다']
    click(window, movie_row)
    wait_for(lambda: js(window, SELECTED_FOLDER) == '영화')
    assert compose(window, '가가') == ['가나다']
    wait_folder(window, first)
    end_composition(window, '가')
    forgotten(window)

    click_folder(window, '가을')
    wait_folder(window, second)
    compose(window, 'ㄱ')
    wait_folder(window, angle)
    stays(window, '가', '각도')
    compose(window, '간')
    wait_folder(window, first)
    stays(window, '가나', '가나다')


def test_pausing_after_clicking_a_folder_forgets_the_first_composed_syllable(open_window, library):
    window = typing_from_alps(open_window, library)
    compose(window, '가')
    wait_folder(window, folder_id(library, '가나다'))
    click_folder(window, '영화')
    wait_folder(window, folder_id(library, '영화'))
    # 조합 중인 첫 '가'를 잊으면 두 번째 '가'는 새 검색이다. 'ㄱㅏ'로 시작하는 감시 폴더가 먼저다.
    QTest.qWait(1300)
    assert compose(window, '가가') == [root_name(library)]
    wait_folder(window, folder_id(library))
    end_composition(window, '가')


def test_retyping_a_repeat_after_backspace_goes_on_from_the_selected_folder(open_window, library):
    window = typing_from_alps(open_window, library)
    alps, amber, first, second, angle = (folder_id(library, name) for name in ('Alps', 'Amber', '가나다', '가을', '각도'))

    QTest.keyClicks(view(window), 'a')
    wait_folder(window, amber)
    QTest.keyClicks(view(window), 'a')
    wait_folder(window, alps)
    backspace(window, 'a')
    QTest.keyClicks(view(window), 'a')
    wait_folder(window, amber)

    from_alps_again(window, library)
    compose(window, 'ㄱ')
    wait_folder(window, first)
    compose(window, 'ㄱㄱ')
    wait_folder(window, second)
    end_composition(window, 'ㄱ')
    backspace(window, 'ㄱ')
    compose(window, 'ㄱㄱ')
    wait_folder(window, angle)
    end_composition(window, 'ㄱ')

    from_alps_again(window, library)
    compose(window, '가')
    wait_folder(window, first)
    compose(window, '가가')
    wait_folder(window, second)
    end_composition(window, '가')
    backspace(window, '가')
    # 한 글자를 조합하는 도중에 백엔드와 격자를 기다리면 이어 치기 제한 시간(1초)이 지날 수 있다.
    assert compose(window, '가ㄱ', '가가') == ['각도', '가나다']
    wait_folder(window, first)
    end_composition(window, '가')

    from_alps_again(window, library)
    compose(window, '가')
    wait_folder(window, first)
    compose(window, '가가')
    wait_folder(window, second)
    end_composition(window, '가')
    backspace(window, '가')
    backspace(window, '')
    compose(window, '가가')
    wait_folder(window, first)
    end_composition(window, '가')

    from_alps_again(window, library)
    QTest.keyClicks(view(window), 'a')
    wait_folder(window, amber)
    QTest.keyClicks(view(window), 'l')
    wait_folder(window, alps)
    backspace(window, 'a')
    QTest.keyClicks(view(window), 'a')
    wait_folder(window, amber)


def typing_from_alps_among_three_ga_folders(open_window, library):
    add_folders(library, 'Alps', '가나다', '가다', '가을', '각도')
    window = open_window(folders_open=True)
    panel(window)
    assert tree(window) == ['영상 전체 57', root_name(library) + ' 53', 'Alps 1', '가나다 1', '가다 1', '가을 1', '각도 1', '애니 8', '영화 40', '직접 추가 4']
    click_folder(window, 'Alps')
    wait_folder(window, folder_id(library, 'Alps'))
    wait_for(lambda: js(window, FOCUS) == 'library-folder-find')
    return window


def test_retyping_a_hangul_syllable_after_deleting_another_one_passes_over_the_half_typed_folder_from_the_selected_one(open_window, library):
    window = typing_from_alps_among_three_ga_folders(open_window, library)
    first, second, third = (folder_id(library, name) for name in ('가나다', '가다', '가을'))
    compose(window, '가')
    wait_folder(window, first)
    compose(window, '가다')
    wait_folder(window, second)
    end_composition(window, '다')
    backspace(window, '가')
    assert compose(window, '가ㄱ', '가가') == ['각도', '가을']
    wait_folder(window, third)


def test_retyping_a_hangul_repeat_after_backspace_passes_over_the_half_typed_folder_from_the_selected_one(open_window, library):
    window = typing_from_alps_among_three_ga_folders(open_window, library)
    first, second, third = (folder_id(library, name) for name in ('가나다', '가다', '가을'))
    compose(window, '가')
    wait_folder(window, first)
    compose(window, '가가')
    wait_folder(window, second)
    end_composition(window, '가')
    backspace(window, '가')
    assert compose(window, '가ㄱ', '가가') == ['각도', '가을']
    wait_folder(window, third)


def test_retyping_a_hangul_repeat_after_deleting_another_syllable_inside_its_composition_goes_on_from_the_selected_folder(open_window, library):
    window = typing_from_alps_among_three_ga_folders(open_window, library)
    first, second, third = (folder_id(library, name) for name in ('가나다', '가다', '가을'))
    compose(window, '가')
    wait_folder(window, first)
    compose(window, '가다')
    wait_folder(window, second)
    stays(window, '가ㄷ', '가다')
    stays(window, '가', '가다')
    assert compose(window, '가ㄱ', '가가') == ['각도', '가을']
    wait_folder(window, third)


def test_retyping_a_hangul_repeat_deleted_inside_its_composition_goes_on_from_the_selected_folder(open_window, library):
    window = typing_from_alps(open_window, library)
    first, second, angle = (folder_id(library, name) for name in ('가나다', '가을', '각도'))

    compose(window, '가')
    wait_folder(window, first)
    compose(window, '가가')
    wait_folder(window, second)
    stays(window, '가ㄱ', '가을')
    stays(window, '가', '가을')
    assert compose(window, '가ㄱ', '가가') == ['각도', '가나다']
    wait_folder(window, first)
    end_composition(window, '가')

    from_alps_again(window, library)
    compose(window, '가')
    wait_folder(window, first)
    compose(window, '각')
    wait_folder(window, angle)
    stays(window, '', '각도')
    compose(window, '가가')
    wait_folder(window, first)


def test_hangul_composition_that_shrinks_on_the_way_to_the_next_syllable_keeps_the_repeat_going(open_window, library):
    window = typing_from_alps(open_window, library)
    first, second, angle = (folder_id(library, name) for name in ('가나다', '가을', '각도'))
    compose(window, 'ㄱ')
    wait_folder(window, first)
    stays(window, '가', '가나다')
    compose(window, '각')
    wait_folder(window, angle)
    stays(window, '가', '각도')
    end_composition(window, '가')
    compose(window, '가가')
    wait_folder(window, second)
    stays(window, '가각', '가을')
    stays(window, '가가', '가을')
    compose(window, '가가가')
    wait_folder(window, first)


def test_tab_reaches_the_tree_through_the_find_input_and_tab_or_enter_leaves_to_the_grid(open_window, library):
    window = open_window(folders_open=True)
    panel(window)
    # 격자에서 Shift+Tab 두 번(폭 조절 경계선, 트리)이면 트리다. 초점은 글자로 찾기의 입력란이 받고, 고른 폴더를 그 입력란이 알린다.
    # (초점 윤곽선은 offscreen 창의 문서가 초점 이벤트를 받지 않아 여기서 보지 못한다. 실창에서 확인한다.)
    js(window, 'document.getElementById("library-grid").focus(); true')
    QTest.keyClick(view(window), Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
    wait_for(lambda: js(window, "document.activeElement?.getAttribute('aria-label')") == '폴더 패널 폭')
    QTest.keyClick(view(window), Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
    wait_for(lambda: js(window, FOCUS) == 'library-folder-find')
    assert js(window, f"{FIND}.getAttribute('aria-activedescendant')") == js(window, "document.querySelector('#library-folders [aria-selected=true]').id")
    # 방향키로 옮기고 Tab으로 바로 격자에 간다(경계선을 거치지 않는다).
    QTest.keyClick(view(window), Qt.Key.Key_End)
    wait_folder(window, 'direct')
    QTest.keyClick(view(window), Qt.Key.Key_Tab)
    wait_for(lambda: js(window, FOCUS) == 'library-grid')
    # 눌러서 고른 뒤에도 입력란이 초점을 갖는다. Enter도 격자로 간다.
    click_folder(window, '영화')
    wait_folder(window, folder_id(library, '영화'))
    wait_for(lambda: js(window, FOCUS) == 'library-folder-find')
    QTest.keyClick(view(window), Qt.Key.Key_Return)
    wait_for(lambda: js(window, FOCUS) == 'library-grid')


def test_location_chevrons_list_subfolders_and_go_there(open_window, library):
    anime, two, ten = folder_id(library, '애니'), folder_id(library, '애니', '2화'), folder_id(library, '애니', '10화')
    window = open_window(folder=ten)
    root = root_name(library)
    lists = lambda: json.loads(js(window, SUBFOLDER_LISTS))  # noqa: E731
    current = "JSON.stringify(%s.filter(e => e.getAttribute('aria-current') === 'true').map(e => e.innerText))" % ITEMS
    # 폴더 이름 뒤의 ›는 그 폴더의 하위 폴더 목록을 연다. 하위 폴더가 없는 지금 폴더 뒤에는 없다.
    assert crumbs(window) == ['영상 전체', root, '애니', '10화'] and lists() == ['영상 전체', root, '애니']
    press(window, 'button[aria-label="애니의 하위 폴더"]')
    wait_for(lambda: menu(window) == ['2화', '10화'])
    # 지금 길 위의 폴더가 표시된다.
    assert json.loads(js(window, current)) == ['10화']
    choose(window, '2화')
    wait_folder(window, two)
    assert crumbs(window) == ['영상 전체', root, '애니', '2화']

    # 지금 폴더에 하위 폴더가 있으면 그 뒤에도 ›가 붙어, 한 단계 아래로 바로 간다.
    click(window, 'nav[aria-label="폴더 위치"] li:nth-of-type(3) button')
    wait_folder(window, anime)
    wait_for(lambda: lists() == ['영상 전체', root, '애니'])
    assert crumbs(window) == ['영상 전체', root, '애니']
    click(window, 'button[aria-label="애니의 하위 폴더"]')
    wait_for(lambda: menu(window) == ['2화', '10화'])
    assert json.loads(js(window, current)) == []
    choose(window, '10화')
    wait_folder(window, ten)
    # 목록으로 간 것도 뒤로·앞으로 기록에 한 칸씩 쌓인다.
    QTest.keyClick(view(window), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, anime)

    # 영상 전체의 목록에는 감시 폴더와 직접 추가가 있다.
    click(window, 'button[aria-label="영상 전체의 하위 폴더"]')
    wait_for(lambda: menu(window) == [root, '직접 추가'])
    choose(window, '직접 추가')
    wait_folder(window, 'direct')
    # 직접 추가에는 하위 폴더가 없다. 줄은 격자 밖으로 넘치지 않는다.
    assert crumbs(window) == ['영상 전체', '직접 추가'] and lists() == ['영상 전체']
    assert js(window, 'document.documentElement.scrollWidth - document.documentElement.clientWidth') <= 0


def test_toolbar_counts_folders_apart_from_videos_without_moving_the_toolbar(open_window, library):
    window = open_window()
    page = window.library_page
    count = lambda: js(window, f'{COUNT}.innerText')  # noqa: E731
    assert count() == '등록 영상 52개 · 표시 52개'
    places = lambda: [box(window, selector) for selector in ('button[aria-label="정렬 방향"]', '[aria-label="무작위 재생"]')]  # noqa: E731
    before = places()
    # 하위 폴더만 있는 폴더는 "표시 0개"가 아니라 폴더 수를 따로 적는다. 툴바의 다른 것들은 밀리지 않는다.
    click(window, 'button[aria-label="영상 전체의 하위 폴더"]')
    wait_for(lambda: menu(window) == [root_name(library), '직접 추가'])
    choose(window, root_name(library))
    wait_folder(window, folder_id(library))
    assert count() == '등록 영상 52개 · 표시 폴더 2개 · 영상 0개' and page.visible_ids == []
    assert not js(window, "!!document.querySelector('#library-grid [data-slot=empty-state]')")
    assert places() == before


def test_folder_that_vanished_is_replaced_by_its_nearest_folder_and_saved(open_window, library):
    ten = folder_id(library, '애니', '10화')
    window = open_window(folder=ten)
    page = window.library_page
    # 고른 폴더의 영상이 모두 빠지면 그 폴더가 사라진다. 가장 가까운 상위 폴더로 옮기고, 다음 실행도 거기서 시작하게 저장한다.
    for video_id in in_folder(library, '애니', '10화'):
        library.exclude_video(video_id)
    page.refresh()
    wait_folder(window, folder_id(library, '애니'))
    assert library.library_view_options()['folder'] == folder_id(library, '애니')
    assert crumbs(window) == ['영상 전체', root_name(library), '애니']

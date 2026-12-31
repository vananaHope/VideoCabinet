"""격자의 폴더 카드와 "하위 폴더 포함"을 실제 웹 셸(offscreen)에서 검증한다.

폴더 안에서는 하위 폴더가 폴더 카드로 영상 앞에 놓이고 영상은 그 폴더에 바로 든 것만 보인다. 폴더 카드는 영상 카드와 같은 크기라
방향키가 둘을 한 줄로 이어 옮겨 다니고, 더블클릭·Enter·상세 패널의 "들어가기"로 들어간다.
"""
from datetime import datetime, timezone
import json
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from qt_wait import wait_for
from test_library_return_ui import Player
from watching import watch, watch_a_minute_later
from test_web_library_data import Media
from test_web_library_loading import click, js
from test_web_library_place import box, near, place, view
from test_web_library_folders import GRID, click_folder, crumbs, folder_id, library, open_window, root_name, wait_folder  # noqa: F401
from test_web_library_quick_search import VIEW_REPLY, focus_search
from test_web_tab_reshow import RECORDER, held, hold, release

CARDS = """JSON.stringify([...document.querySelectorAll('#library-grid [role=gridcell]')].map(e => e.dataset.folder !== undefined ? ['폴더', ...e.innerText.split('\\n').slice(1)] : ['영상']))"""
ACTIVE = f"{GRID}.getAttribute('aria-activedescendant')"
TOGGLE = '#library-include-subfolders'
LOCATION = 'nav[aria-label="폴더 위치"]'
DETAIL = """(() => { const panel = document.querySelector('aside[aria-label^="선택"]'); return JSON.stringify([panel.getAttribute('aria-label'), panel.querySelector('h2')?.innerText ?? '', [...panel.querySelectorAll('dd')].map(e => e.innerText)]) })()"""
RANDOM_TITLE = """document.querySelector('[aria-label="무작위 재생"] button').title"""
RESUMES = """JSON.stringify([...document.querySelectorAll('#library-grid [role=gridcell][data-folder]')].map(e => [
  e.querySelector('button')?.innerText.trim() ?? null, e.querySelector('[role=progressbar]')?.getAttribute('aria-valuenow') ?? null,
  e.lastElementChild.lastElementChild.innerText.replace(/\\s+/g, ' ').trim()]))"""
FOLDER_BUTTONS = """JSON.stringify([...document.querySelectorAll('[aria-label="폴더 작업"] button')].map(e => e.innerText.trim()))"""
MENU = """JSON.stringify([...document.querySelectorAll('[role=menu] [role=menuitem]')].map(e => e.innerText))"""
ERRORS = "document.querySelectorAll('[data-slot=notice][data-tone=error]').length"


def cards(window):
    return json.loads(js(window, CARDS))


def toggle(window):
    return json.loads(js(window, f"""(() => {{ const e = document.querySelector('{TOGGLE}')
      return JSON.stringify(e ? [e.getAttribute('aria-checked'), e.getAttribute('aria-disabled')] : null) }})()"""))


def wait_cards(window, folders, videos):
    """격자가 폴더 카드 folders개와 영상 videos개를 그릴 때까지 기다린다(작은 카드라 한 화면에 다 그려진다)."""
    wait_for(lambda: [sum(kind == '폴더' for kind, *_ in cards(window)), sum(kind == '영상' for kind, *_ in cards(window))] == [folders, videos])


def key(window, key, modifier=Qt.KeyboardModifier.NoModifier):
    QTest.keyClick(view(window), key, modifier)


def add_direct_videos(core, count=60, subtitles=False):
    """애니에 바로 든 영상을 넉넉히 더해, 스크롤한 자리에서 폴더 카드 줄이 생기고 사라지게 한다. subtitles면 외부 자막도 함께 둔다."""
    for index in range(count):
        path = core.watched / '애니' / f'extra {index:03}.mkv'
        path.write_bytes(f'extra {index}'.encode())
        if subtitles:
            path.with_suffix('.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nhello\n', encoding='utf-8')
        core.add_file(path)
    if subtitles:
        # 시험용 Media는 무엇이든 영상으로 읽는다. 검사가 자막 파일까지 영상으로 등록하지 않게 한다.
        read = Media.read
        Media.read = lambda self, path: None if path.suffix == '.srt' else read(self, path)
        try:
            core.scan()
        finally:
            Media.read = read


def scroll_to(window, video_id):
    """그 영상의 줄이 격자 위쪽 가까이에 오게 내리고, 그때의 자리를 돌려준다."""
    page = window.library_page
    keys = [card['id'] for card in page.folder_cards] + list(page.visible_ids)
    columns = int(js(window, f"Number({GRID}.getAttribute('aria-colcount'))"))
    height = js(window, f"parseFloat({GRID}.style.getPropertyValue('--grid-row-height')) * parseFloat(getComputedStyle(document.documentElement).fontSize)")
    js(window, f'{GRID}.scrollTop = {round(keys.index(video_id) // columns * height - 60)}; true')
    wait_for(lambda: place(window, video_id)['shown'])
    before = place(window, video_id)
    assert before['top'] > 0
    return before


def pick(window, video_id):
    page = window.library_page
    page.bridge.select(video_id)
    page.publish_library()
    wait_for(lambda: js(window, ACTIVE) == f'video-{video_id}')


def focus_is(window, selector):
    return js(window, f"document.activeElement === document.querySelector({json.dumps(selector)})")


def test_folder_shows_subfolder_cards_before_its_own_videos(open_window, library):
    anime, two, _ = folder_id(library, '애니'), folder_id(library, '애니', '2화'), folder_id(library, '애니', '10화')
    window = open_window(folder=anime)
    page = window.library_page
    wait_cards(window, 2, 2)
    # 하위 폴더는 폴더 패널과 같은 순서(숫자를 수로 읽음)의 폴더 카드로 영상 앞에 놓이고, 정보 칸 네 줄이 모두 차 있다.
    added = '최근 추가 ' + datetime(2026, 1, 1, tzinfo=timezone.utc).astimezone().strftime('%Y. %m. %d.')  # Windows의 strftime은 형식 문자열의 한글을 받지 못한다
    assert cards(window) == [['폴더', '2화', '영상 3개', '하위 폴더 없음', added],
                             ['폴더', '10화', '영상 3개', '하위 폴더 없음', added], ['영상'], ['영상']]
    # 영상은 이 폴더에 바로 든 것만이다. 표시 개수는 영상만 세고 폴더 카드는 따로 적는다.
    assert len(page.visible_ids) == 2 and '표시 폴더 2개 · 영상 2개' in js(window, "document.querySelector('[aria-label=\"라이브러리 등록·표시 개수\"]').innerText")
    # 폴더 카드는 영상 카드와 같은 크기다.
    folder_box, video_box = box(window, '#folder-card-0'), box(window, f'#video-{page.visible_ids[0]}')
    assert (folder_box['width'], folder_box['height']) == (video_box['width'], video_box['height'])
    # 폴더에 들어서면 첫 카드(폴더 카드)가 골라지고, 상세 패널은 그 폴더의 이름·위치·영상 수를 보인다.
    assert (page.selected_folder, page.selected_id, js(window, ACTIVE)) == (two, None, 'folder-card-0')
    label, title, values = json.loads(js(window, DETAIL))
    assert (label, title) == ('선택 폴더 상세', '2화') and values[:3] == [str(library.watched / '애니' / '2화'), '3개', '없음']
    assert toggle(window) == ['false', None]
    assert js(window, RANDOM_TITLE).startswith('무작위 재생 (이 폴더에서)')

    # 감시 폴더는 폴더 카드만 있다. "조건에 맞는 영상이 없습니다" 안내는 뜨지 않는다.
    click(window, f'{LOCATION} li:nth-child(2) button')
    wait_folder(window, folder_id(library))
    wait_cards(window, 2, 0)
    assert [card[1:3] for card in cards(window)] == [['애니', '영상 8개'], ['영화', '영상 40개']]
    assert cards(window)[0][3] == '하위 폴더 2개' and not js(window, "!!document.querySelector('#library-grid [data-slot=empty-state]')")
    # 상위 폴더로 올라왔으니 방금 있던 폴더(애니)의 카드가 골라져 있다.
    assert page.selected_folder == anime

    # 영상 전체에는 폴더 카드도 "하위 폴더 포함"도 없다. 직접 추가도 같다.
    click(window, f'{LOCATION} li:first-child button')
    wait_folder(window, '')
    assert toggle(window) is None and all(kind == '영상' for kind, *_ in cards(window)) and len(page.visible_ids) == 52
    assert js(window, RANDOM_TITLE).startswith('무작위 재생 (현재 결과에서)')
    json.loads(page.bridge.view(json.dumps({**page.options, 'folder': 'direct'})))
    page.publish_library()
    wait_folder(window, 'direct')
    assert toggle(window) is None and len(page.visible_ids) == 4 and cards(window) == [['영상']] * 4
    assert js(window, RANDOM_TITLE).startswith('무작위 재생 (현재 결과에서)')


def test_arrow_keys_cross_folder_and_video_cards_and_enter_goes_in_one_level(open_window, library):
    anime, two, ten = folder_id(library, '애니'), folder_id(library, '애니', '2화'), folder_id(library, '애니', '10화')
    window = open_window(folder=folder_id(library))
    page = window.library_page
    wait_cards(window, 2, 0)
    assert page.selected_folder == anime
    # Enter는 고른 폴더 카드로 들어간다. 누르고 있는 동안의 반복은 무시해 한 번에 한 단계만 들어간다.
    press = lambda repeat: js(window, f"{GRID}.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', bubbles: true, cancelable: true, repeat: {repeat} }})); true")
    press('false')
    wait_folder(window, anime)
    wait_cards(window, 2, 2)
    wait_for(lambda: page.selected_folder == two)
    press('true')
    press('true')
    # 방향키는 폴더 카드와 영상 카드를 한 줄로 이어 옮겨 다닌다. 반복 Enter가 2화로 들어갔다면 거기에는 폴더 카드가 없어 아래 선택이 오지 않는다.
    key(window, Qt.Key.Key_Right)
    wait_for(lambda: (page.selected_folder, js(window, ACTIVE)) == (ten, 'folder-card-1'))
    assert page.options['folder'] == anime and crumbs(window) == ['영상 전체', root_name(library), '애니']
    key(window, Qt.Key.Key_Right)
    first = page.visible_ids[0]
    wait_for(lambda: (page.selected_folder, page.selected_id, js(window, ACTIVE)) == (None, first, f'video-{first}'))
    assert json.loads(js(window, DETAIL))[0] == '선택 영상 상세'
    key(window, Qt.Key.Key_Left)
    wait_for(lambda: (page.selected_folder, page.selected_id) == (ten, None))

    # 들어간 뒤 뒤로(Alt+←)를 누르면 방금 들어갔던 폴더 카드가 골라진 채 돌아온다.
    key(window, Qt.Key.Key_Return)
    wait_folder(window, ten)
    wait_cards(window, 0, 3)
    assert page.selected_id == page.visible_ids[0] and page.selected_folder is None
    key(window, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, anime)
    wait_for(lambda: (page.selected_folder, js(window, ACTIVE)) == (ten, 'folder-card-1'))
    # 상위 폴더로(Alt+↑) 올라가면 방금 있던 폴더의 카드가 골라진다.
    key(window, Qt.Key.Key_Right, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, ten)
    key(window, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, anime)
    wait_for(lambda: (page.selected_folder, js(window, ACTIVE)) == (ten, 'folder-card-1'))
    # 폴더 카드를 고른 동안에는 고른 영상이 없다. 영상에 하는 작업은 아무것도 하지 않는다.
    assert page.selected_video_id() is None


def test_click_selects_double_click_and_detail_button_enter(open_window, library):
    anime, ten = folder_id(library, '애니'), folder_id(library, '애니', '10화')
    window = open_window(folder=anime)
    page = window.library_page
    wait_cards(window, 2, 2)
    # 클릭은 고르기만 한다.
    click(window, '#folder-card-1')
    wait_for(lambda: page.selected_folder == ten)
    assert page.options['folder'] == anime and json.loads(js(window, DETAIL))[1] == '10화'
    # 더블클릭은 들어가기다.
    js(window, "document.getElementById('folder-card-1').dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true })); true")
    wait_folder(window, ten)
    assert crumbs(window)[-1] == '10화'
    # 상세 패널의 "들어가기"도 같다. 들어간 뒤 단추가 사라져도 초점이 격자에 있어 방향키가 이어진다.
    click(window, 'button[aria-label="상위 폴더"]')
    wait_folder(window, anime)
    wait_for(lambda: page.selected_folder == ten)
    wait_for(lambda: js(window, "!!document.querySelector('[aria-label=\"폴더 작업\"] button')"))
    click(window, '[aria-label="폴더 작업"] button')
    wait_folder(window, ten)
    wait_for(lambda: js(window, "document.activeElement?.id ?? ''") == 'library-grid')
    key(window, Qt.Key.Key_Right)
    wait_for(lambda: page.selected_id == page.visible_ids[1])


def test_include_subfolders_toggle_keeps_selected_card_in_place_and_is_saved(open_window, library):
    add_direct_videos(library)
    anime = folder_id(library, '애니')
    window = open_window(folder=anime, include_subfolders=True)
    page = window.library_page
    assert toggle(window) == ['true', None] and len(page.visible_ids) == 68
    assert all(kind == '영상' for kind, *_ in cards(window))
    assert js(window, RANDOM_TITLE).startswith('무작위 재생 (현재 결과에서)')
    direct = library.library_view({**page.options, 'include_subfolders': False})[0]
    # 몇 줄 내려 애니에 바로 든 영상을 고른다.
    picked = direct[40]
    pick(window, picked)
    before = scroll_to(window, picked)
    columns = before['columns']

    # 끄면 폴더 카드 줄이 위에 생기지만 고른 카드는 같은 세로 위치에 남는다. 값은 다음 실행에도 기억한다.
    click(window, TOGGLE)
    wait_for(lambda: page.options['include_subfolders'] is False)
    wait_for(lambda: toggle(window) == ['false', None] and js(window, f"{GRID}.getAttribute('aria-rowcount')") == str(-(-(len(direct) + 2) // columns)))
    assert page.selected_id == picked and len(page.visible_ids) == 62
    wait_for(lambda: near(place(window, picked)['y'], before['y']))
    assert place(window, picked)['top'] != before['top'] and library.library_view_options()['include_subfolders'] is False
    # Space로도 켜고 끈다. 켜면 폴더 카드가 사라지고 고른 카드는 다시 같은 자리다.
    assert js(window, f"document.activeElement === document.querySelector('{TOGGLE}')")
    key(window, Qt.Key.Key_Space)
    wait_for(lambda: page.options['include_subfolders'] is True)
    wait_for(lambda: toggle(window) == ['true', None] and near(place(window, picked)['y'], before['y']))
    assert page.selected_id == picked and len(page.visible_ids) == 68


def test_search_finds_in_subfolders_and_locks_the_toggle_until_cleared(open_window, library):
    anime, two = folder_id(library, '애니'), folder_id(library, '애니', '2화')
    window = open_window(folder=anime)
    page = window.library_page
    wait_cards(window, 2, 2)
    inside = library.library_view({**page.options, 'folder': two})[0]
    title = next(video.title for video in library.videos() if video.id == inside[0])
    assert inside[0] not in page.visible_ids
    # 검색어가 있으면 하위 폴더까지 찾고 폴더 카드는 숨는다. "하위 폴더 포함"은 켜진 채 잠기고 기억해 둔 값은 그대로다.
    js(window, "document.querySelector('[aria-label=\"영상 제목 빠른 검색\"]').focus(); true")
    QTest.keyClicks(view(window), title)
    wait_for(lambda: page.options['query'] == title)
    wait_cards(window, 0, 1)
    assert page.visible_ids == [inside[0]] and toggle(window) == ['true', 'true']
    assert '하위 폴더까지 찾는 중' in js(window, f"document.querySelector('{LOCATION}').innerText")
    assert js(window, RANDOM_TITLE).startswith('무작위 재생 (현재 결과에서)')
    # 잠긴 동안 눌러도 기억해 둔 값은 바뀌지 않는다. 바뀌었다면 아래에서 검색어를 지워도 폴더 카드가 돌아오지 않는다.
    click(window, TOGGLE)

    # "검색어 지우기"를 누르면 폴더 카드가 돌아온다. 단추가 사라지므로 초점은 풀린 "하위 폴더 포함"으로 간다.
    index = int(js(window, f"[...document.querySelectorAll('{LOCATION} button')].findIndex(e => e.innerText === '검색어 지우기')"))
    assert index >= 0
    position = json.loads(js(window, f"(() => {{ const r = document.querySelectorAll('{LOCATION} button')[{index}].getBoundingClientRect(); return JSON.stringify([r.x + r.width / 2, r.y + r.height / 2]) }})()"))
    QTest.mouseClick(view(window), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(*map(round, position)))
    wait_for(lambda: page.options['query'] == '')
    wait_cards(window, 2, 2)
    assert page.options['include_subfolders'] is False
    assert toggle(window) == ['false', None] and js(window, "document.querySelector('[aria-label=\"영상 제목 빠른 검색\"]').value") == ''
    assert js(window, f"document.activeElement === document.querySelector('{TOGGLE}')")
    assert '하위 폴더까지 찾는 중' not in js(window, f"document.querySelector('{LOCATION}').innerText")


def test_filter_keeps_folder_cards_that_hold_a_match_with_the_matching_count(open_window, library):
    anime, ten = folder_id(library, '애니'), folder_id(library, '애니', '10화')
    inside = library.library_view({**library.library_view_options(), 'folder': ten})[0]
    tag = library.add_video_tag(inside[0], '고름')
    window = open_window(folder=anime)
    page = window.library_page
    wait_cards(window, 2, 2)
    # 필터는 폴더 카드를 둔 채 거른다. 맞는 영상이 든 폴더만 카드로 남고 카드에는 맞는 영상 수를 적는다.
    json.loads(page.bridge.view(json.dumps({**page.options, 'tags': [tag.id]})))
    page.publish_library()
    wait_cards(window, 1, 0)
    assert cards(window)[0][1:3] == ['10화', '영상 1개'] and page.selected_folder == ten
    assert not js(window, "!!document.querySelector('#library-grid [data-slot=empty-state]')")
    assert toggle(window) == ['false', None]


def test_random_play_inside_folder_picks_from_subfolders_and_returns_to_the_holding_card(open_window, library):
    root, anime, movies = folder_id(library), folder_id(library, '애니'), folder_id(library, '영화')
    window = open_window(folder=root)
    page = window.library_page
    wait_cards(window, 2, 0)
    assert page.visible_ids == [] and js(window, RANDOM_TITLE).startswith('무작위 재생 (이 폴더에서)')
    # 폴더 카드만 있는 폴더에서도 하위 폴더의 영상에서 골라 재생하고, 재생 목록 이름은 "이 폴더"다.
    click(window, '[aria-label="무작위 재생"] button')
    wait_for(lambda: window.core.playback.session is not None)
    played = window.core.playback.session.video_id
    assert played in page.index.members[root] and window.playback_list_name == '이 폴더' and len(window.playback_list) == 48
    # 돌아오면 본 영상이 든 하위 폴더의 카드가 골라져 있다.
    window.back_to_list()
    wait_for(lambda: not window.web_host.return_pending and window.core.playback.session is None)
    holder = anime if played in page.index.members[anime] else movies
    wait_for(lambda: page.selected_folder == holder)
    wait_for(lambda: js(window, ACTIVE) == f'folder-card-{0 if holder == anime else 1}')
    assert page.selected_id is None and page.options['folder'] == root


def test_filter_and_chip_keep_selected_card_in_place_when_folder_card_row_goes_and_comes(open_window, library):
    # 애니에 바로 든 영상 60개에만 외부 자막이 있다. "외부 자막 있음" 필터를 켜면 폴더 카드 줄이 사라지고, 끄면 돌아온다.
    add_direct_videos(library, subtitles=True)
    anime = folder_id(library, '애니')
    window = open_window(folder=anime)
    page = window.library_page
    wait_for(lambda: len(page.folder_cards) == 2 and len(page.visible_ids) == 62)
    shown = lambda: js(window, "document.querySelector('[aria-label=\"라이브러리 등록·표시 개수\"]').innerText")
    picked = page.visible_ids[42]
    pick(window, picked)
    before = scroll_to(window, picked)

    # 필터 패널에서 켠다. 폴더 카드 줄과 맞지 않는 영상이 사라져도 고른 카드는 같은 세로 위치에 남는다.
    js(window, "[...document.querySelectorAll('main[aria-label=\"라이브러리\"] button')].find(b => b.innerText.trim() === '필터').click(); true")
    panel = '[aria-label="라이브러리 필터 패널"]'
    wait_for(lambda: js(window, f"!!document.querySelector('{panel}')"))
    js(window, f"[...document.querySelectorAll('{panel} button')].find(b => b.innerText.trim() === '외부 자막 있음').click(); true")
    wait_for(lambda: page.options['external'] is True)
    wait_for(lambda: len(page.folder_cards) == 0 and '표시 60개' in shown())
    wait_for(lambda: near(place(window, picked)['y'], before['y']))
    assert page.selected_id == picked and place(window, picked)['top'] != before['top']
    key(window, Qt.Key.Key_Escape)
    wait_for(lambda: not js(window, f"!!document.querySelector('{panel}')"))

    # 조건 칩의 X로 지운다(칩은 보기 조건 전체를 보낸다). 폴더 카드 줄이 돌아와도 같은 자리다.
    chip = '[aria-label="적용한 검색 조건"] button[aria-label$="지우기"]'
    wait_for(lambda: js(window, f"!!document.querySelector('{chip}')"))
    click(window, chip)
    wait_for(lambda: page.options['external'] is False)
    wait_for(lambda: len(page.folder_cards) == 2 and '표시 폴더 2개 · 영상 62개' in shown())
    wait_for(lambda: near(place(window, picked)['y'], before['y']))
    assert page.selected_id == picked and near(place(window, picked)['top'], before['top'])


def test_turning_off_include_subfolders_shows_the_folder_card_that_took_the_selection(open_window, library):
    add_direct_videos(library)
    anime, ten = folder_id(library, '애니'), folder_id(library, '애니', '10화')
    # 내림차순이라 10화의 영상(clip …)은 맨 아래쪽이다.
    window = open_window(folder=anime, include_subfolders=True, descending=True)
    page = window.library_page
    inside = library.library_view({**page.options, 'folder': ten})[0][0]
    pick(window, inside)
    scroll_to(window, inside)
    # 끄면 고른 영상이 폴더 카드 안으로 들어가 코어가 그 폴더 카드를 고른다. 맨 위에 생긴 그 카드까지 보이게 한다.
    click(window, TOGGLE)
    wait_for(lambda: page.selected_folder == ten)
    wait_for(lambda: js(window, ACTIVE) == 'folder-card-1' and js(window, "!!document.getElementById('folder-card-1')"))
    grid, card = box(window, '#library-grid'), box(window, '#folder-card-1')
    assert card['top'] >= grid['top'] and card['bottom'] <= grid['bottom']


def test_focus_goes_to_the_grid_when_the_focused_control_leaves_the_screen(open_window, library):
    root, anime = folder_id(library), folder_id(library, '애니')
    window = open_window(folder=anime)
    page = window.library_page
    wait_cards(window, 2, 2)
    on_grid = lambda: js(window, "document.activeElement?.id ?? ''") == 'library-grid'
    up = lambda: key(window, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)

    # "하위 폴더 포함"에 초점을 둔 채 영상 전체로 올라가면 그 단추가 사라진다. 초점은 문서로 떨어지지 않고 격자로 간다.
    js(window, f"document.querySelector('{TOGGLE}').focus(); true")
    up()
    wait_folder(window, root)
    assert focus_is(window, TOGGLE)
    up()
    wait_folder(window, '')
    wait_for(on_grid)
    # 영상 상세의 "재생"에 초점을 둔 채 폴더 카드가 골라지는 폴더로 가면 상세 패널이 폴더 상세로 바뀐다.
    play = '[aria-label="영상 작업"] button'
    wait_for(lambda: js(window, f"!!document.querySelector('{play}')"))
    js(window, f"document.querySelector('{play}').focus(); true")
    key(window, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, root)
    wait_for(lambda: page.selected_folder == anime)
    wait_for(on_grid)
    # 폴더 상세의 "들어가기"에 초점을 둔 채 영상이 골라지는 폴더로 가도 같다.
    enter = '[aria-label="폴더 작업"] button'
    js(window, f"document.querySelector('{enter}').focus(); true")
    assert focus_is(window, enter)
    up()
    wait_folder(window, '')
    wait_for(on_grid)
    # 격자에서 방향키가 이어진다.
    first, second = page.visible_ids[:2]
    wait_for(lambda: page.selected_id == first)
    key(window, Qt.Key.Key_Right)
    wait_for(lambda: page.selected_id == second)


def test_back_selects_the_first_card_when_the_recorded_card_left_the_folder(open_window, library):
    anime, two, ten = folder_id(library, '애니'), folder_id(library, '애니', '2화'), folder_id(library, '애니', '10화')
    tags = [library.add_video_tag(library.library_view({**library.library_view_options(), 'folder': folder})[0][0], '고름') for folder in (two, ten)]
    window = open_window(folders_open=True, folder=anime, toggled_folders=[anime])
    page = window.library_page
    wait_cards(window, 2, 2)
    # 애니에 바로 든 영상을 고른 채 폴더 패널에서 10화로 간다. 기록에는 그 영상이 남는다.
    recorded = page.visible_ids[0]
    click(window, f'#video-{recorded}')
    wait_for(lambda: page.selected_id == recorded)
    click_folder(window, '10화')
    wait_folder(window, ten)
    # 그사이 필터가 걸려 기록해 둔 영상이 애니의 결과에서 빠진다(폴더 카드 둘은 맞는 영상이 있어 남는다).
    json.loads(page.bridge.view(json.dumps({**page.options, 'tags': [tags[0].id]})))
    page.publish_library()
    wait_for(lambda: '표시 1개' in js(window, "document.querySelector('[aria-label=\"라이브러리 등록·표시 개수\"]').innerText"))
    # 뒤로: 기록해 둔 카드가 없으니 방금 있던 폴더(10화)의 카드가 아니라 첫 카드(2화)를 고르고 맨 위에서 시작한다.
    key(window, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    wait_folder(window, anime)
    wait_for(lambda: (page.selected_folder, js(window, ACTIVE)) == (two, 'folder-card-0'))
    assert [card[1] for card in cards(window) if card[0] == '폴더'] == ['2화', '10화'] and js(window, f'{GRID}.scrollTop') == 0


def videos_in(core, *parts):
    folder = core.watched.joinpath(*parts)
    return [video.id for video in sorted(core.videos(), key=lambda video: video.title) if video.locations[0].path.parent == folder]


def resumes(window):
    return json.loads(js(window, RESUMES))


def record_plays(monkeypatch):
    started = []
    monkeypatch.setattr(Player, 'play', lambda self, path, start, *, subtitle: started.append((path.stem, start)))
    return started


def return_to_list(window):
    window.back_to_list()
    wait_for(lambda: not window.web_host.return_pending and window.core.playback.session is None)


def move_while_playing(window, key_name, target):
    window.playback_page.run_command(window.core.command_for_key(key_name))
    wait_for(lambda: window.core.playback.session.video_id == target)


def test_folder_card_offers_resume_or_next_only_when_the_folder_has_a_target(open_window, library):
    anime, ten = folder_id(library, '애니'), folder_id(library, '애니', '10화')
    watch(library, videos_in(library, '애니', '2화')[0], 40)
    watch(library, videos_in(library, '애니', '10화')[0], 95)
    window = open_window(folder=anime)
    page = window.library_page
    wait_cards(window, 2, 2)
    assert resumes(window) == [['이어보기', '40', '이어보기 · clip 003 · 00:40'], ['다음 화', None, '다음 화 · clip 007']]
    def sizes(selector):
        return [(rect['width'], rect['height']) for rect in (box(window, selector), box(window, f'{selector} > :last-child'))]

    assert sizes('#folder-card-0') == sizes('#folder-card-1') == sizes(f'#video-{page.visible_ids[0]}')
    assert js(window, "document.querySelectorAll('button button, button [role=gridcell], [role=gridcell] [role=gridcell]').length") == 0
    assert js(window, "document.querySelector('#folder-card-0').tagName") == 'DIV' and js(window, "document.querySelector('#folder-card-0 button').tabIndex") == -1
    assert json.loads(js(window, FOLDER_BUTTONS)) == ['들어가기', '이어보기']
    click(window, '#folder-card-1 [data-slot=folder-resume]')
    wait_for(lambda: page.selected_folder == ten)
    wait_for(lambda: json.loads(js(window, FOLDER_BUTTONS)) == ['들어가기', '다음 화'])

    click(window, f'{LOCATION} li:nth-child(2) button')
    wait_folder(window, folder_id(library))
    wait_cards(window, 2, 0)
    added = '최근 추가 ' + datetime(2026, 1, 1, tzinfo=timezone.utc).astimezone().strftime('%Y. %m. %d.')
    assert resumes(window)[1] == [None, None, added]
    click(window, '#folder-card-1')
    wait_for(lambda: page.selected_folder == folder_id(library, '영화'))
    wait_for(lambda: json.loads(js(window, FOLDER_BUTTONS)) == ['들어가기'])


def test_resume_button_plays_the_target_in_the_folders_order_and_returns_to_that_card(open_window, library, monkeypatch):
    started = record_plays(monkeypatch)
    anime, two, ten = folder_id(library, '애니'), folder_id(library, '애니', '2화'), folder_id(library, '애니', '10화')
    first, second, third = videos_in(library, '애니', '10화')
    watch(library, second, 40)
    watch(library, videos_in(library, '애니', '2화')[0], 95)
    window = open_window(folder=anime)
    page, core = window.library_page, window.core
    wait_cards(window, 2, 2)
    assert page.selected_folder == two
    assert resumes(window) == [['다음 화', None, '다음 화 · clip 004'], ['이어보기', '40', '이어보기 · clip 007 · 00:40']]
    click(window, '#folder-card-1 button')
    wait_for(lambda: core.playback.session is not None)
    assert started == [('clip 007', 37)] and core.playback.session.video_id == second
    assert (page.options['folder'], page.selected_folder, page.selected_id) == (anime, ten, None)
    wait_for(lambda: js(window, ACTIVE) == 'folder-card-1')
    assert window.playback_list == tuple(core.library_folder_scope({**page.options, 'folder': ten})) and window.playback_list_name == '10화'
    assert set(window.playback_list) == {first, second, third}
    assert (first, second, third) in [series.video_ids for series in core.series()]
    for key_name, target in (('PgDn', third), ('PgUp', second), ('PgUp', first), ('PgDn', second)):
        move_while_playing(window, key_name, target)

    core.playback.report(60)
    return_to_list(window)
    wait_for(lambda: resumes(window)[1] == ['이어보기', '60', '이어보기 · clip 007 · 01:00'])
    wait_for(lambda: js(window, ACTIVE) == 'folder-card-1')
    assert (page.options['folder'], page.selected_folder, page.selected_id) == (anime, ten, None)
    assert json.loads(js(window, FOLDER_BUTTONS)) == ['들어가기', '이어보기']
    wait_for(lambda: js(window, "document.activeElement?.id ?? ''") == 'library-grid')

    click(window, '#folder-card-0')
    wait_for(lambda: page.selected_folder == two)
    wait_for(lambda: json.loads(js(window, FOLDER_BUTTONS)) == ['들어가기', '다음 화'])
    click(window, '[aria-label="폴더 작업"] button:nth-child(2)')
    wait_for(lambda: core.playback.session is not None)
    assert started[-1] == ('clip 004', 0) and window.playback_list_name == '2화' and page.options['folder'] == anime
    return_to_list(window)
    wait_for(lambda: js(window, ACTIVE) == 'folder-card-0')
    assert js(window, ERRORS) == 0


def test_resume_button_keeps_card_click_double_click_and_keys_as_they_were(open_window, library, monkeypatch):
    started = record_plays(monkeypatch)
    anime, two, ten = folder_id(library, '애니'), folder_id(library, '애니', '2화'), folder_id(library, '애니', '10화')
    watch(library, videos_in(library, '애니', '10화')[0], 40)
    window = open_window(folder=anime)
    page, core = window.library_page, window.core
    wait_cards(window, 2, 2)
    # 더블클릭은 브라우저에서 클릭 두 번(detail 1, 2)과 dblclick으로 온다.
    js(window, """(() => { const button = document.querySelector('#folder-card-1 button')
      for (const [type, detail] of [['click', 1], ['click', 2], ['dblclick', 2]]) button.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, detail }))
      return true })()""")
    wait_for(lambda: core.playback.session is not None)
    return_to_list(window)
    wait_for(lambda: js(window, ACTIVE) == 'folder-card-1')
    assert started == [('clip 006', 37)] and page.options['folder'] == anime and js(window, ERRORS) == 0

    click(window, '#folder-card-0')
    wait_for(lambda: page.selected_folder == two)
    key(window, Qt.Key.Key_Right)
    wait_for(lambda: page.selected_folder == ten and js(window, ACTIVE) == 'folder-card-1')
    assert started == [('clip 006', 37)] and core.playback.session is None
    key(window, Qt.Key.Key_F10, Qt.KeyboardModifier.ShiftModifier)
    wait_for(lambda: json.loads(js(window, MENU)) == ['이어보기', 'Windows 탐색기에서 열기', '위치 복사', '이 폴더 다시 검사'])
    wait_for(lambda: js(window, "document.activeElement?.innerText ?? ''") == '이어보기')
    key(window, Qt.Key.Key_Return)
    wait_for(lambda: core.playback.session is not None)
    assert [name for name, _ in started] == ['clip 006'] * 2 and window.playback_list_name == '10화'
    return_to_list(window)
    wait_for(lambda: js(window, "document.activeElement?.id ?? ''") == 'library-grid')
    key(window, Qt.Key.Key_Return)
    wait_folder(window, ten)
    click(window, 'button[aria-label="상위 폴더"]')
    wait_folder(window, anime)
    js(window, "document.getElementById('folder-card-1').dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true })); true")
    wait_folder(window, ten)
    assert len(started) == 2


def test_resume_pressed_before_a_new_view_arrives_never_plays_another_video_than_the_screen_showed(open_window, library, monkeypatch):
    started = record_plays(monkeypatch)
    earlier, latest, _ = videos_in(library, '애니', '2화')
    watch(library, earlier, 30)
    watch_a_minute_later(library, latest, 40)
    window = open_window(folder=folder_id(library, '애니'))
    page, core = window.library_page, window.core
    wait_cards(window, 2, 2)
    showing_latest = ['이어보기', '40', '이어보기 · clip 004 · 00:40']
    assert resumes(window)[0] == showing_latest and page.selected_folder == folder_id(library, '애니', '2화')
    js(window, RECORDER)
    matching_only_the_earlier = '3'
    reply = hold(window, VIEW_REPLY)
    focus_search(window)
    QTest.keyClicks(view(window), matching_only_the_earlier)
    wait_for(lambda: held(window, reply))
    assert page.options['query'] == matching_only_the_earlier and resumes(window)[0] == showing_latest
    def from_card_menu():
        click(window, '#folder-card-0 [data-slot=folder-resume]')
        wait_for(lambda: js(window, "document.activeElement?.id ?? ''") == 'library-grid')
        key(window, Qt.Key.Key_F10, Qt.KeyboardModifier.ShiftModifier)
        wait_for(lambda: js(window, "document.activeElement?.innerText ?? ''") == '이어보기')
        key(window, Qt.Key.Key_Return)

    def from_card():
        click(window, '#folder-card-0 button')

    def from_detail_panel():
        click(window, '[aria-label="폴더 작업"] button:nth-child(2)')

    for press_resume in (from_card, from_detail_panel, from_card_menu):
        press_resume()
        wait_for(lambda: js(window, ERRORS) == 1)
        assert started == [] and core.playback.session is None and not page.bridge.busy
        click(window, '[data-slot=notice][data-tone=error] button')
        wait_for(lambda: js(window, ERRORS) == 0)
    release(window, reply)
    wait_cards(window, 0, 1)
    assert page.visible_ids == [earlier] and started == []


def test_previous_and_next_while_playing_follow_the_series_even_when_the_folders_list_runs_the_other_way(open_window, library, monkeypatch):
    record_plays(monkeypatch)
    first, second, third = videos_in(library, '애니', '10화')
    watch(library, second, 40)
    window = open_window(folder=folder_id(library, '애니'), sort='title', descending=True)
    page, core = window.library_page, window.core
    wait_cards(window, 2, 2)
    ten = [card['id'] for card in page.folder_cards].index(folder_id(library, '애니', '10화'))
    click(window, f'#folder-card-{ten} button')
    wait_for(lambda: core.playback.session is not None and core.playback.session.video_id == second)
    assert window.playback_list == (third, second, first)
    assert (first, second, third) in [series.video_ids for series in core.series()]
    for key_name, target in (('PgDn', third), ('PgUp', second), ('PgUp', first)):
        move_while_playing(window, key_name, target)


def test_previous_and_next_while_playing_follow_the_folders_filtered_and_sorted_list_outside_a_series(open_window, library, monkeypatch):
    record_plays(monkeypatch)
    shorts = {}
    for name in ('alpha', 'bravo', 'charlie', 'delta'):
        path = library.watched / '단편' / f'{name}.mkv'
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(name.encode())
        library.add_file(path)
        shorts[name] = next(video.id for video in library.videos() if video.locations[0].path == path)
    assert not any(set(shorts.values()) & set(series.video_ids) for series in library.series())
    for name in ('alpha', 'charlie', 'delta'):
        tag = library.add_video_tag(shorts[name], '골라 볼 것')
    watch(library, shorts['charlie'], 40)
    window = open_window(folder=folder_id(library), tags=[tag.id], sort='title', descending=True)
    core = window.core
    wait_cards(window, 1, 0)
    assert resumes(window) == [['이어보기', '40', '이어보기 · charlie · 00:40']]
    click(window, '#folder-card-0 button')
    wait_for(lambda: core.playback.session is not None and core.playback.session.video_id == shorts['charlie'])
    assert window.playback_list == (shorts['delta'], shorts['charlie'], shorts['alpha']) and window.playback_list_name == '단편'
    for key_name, target in (('PgDn', shorts['alpha']), ('PgUp', shorts['charlie']), ('PgUp', shorts['delta'])):
        move_while_playing(window, key_name, target)

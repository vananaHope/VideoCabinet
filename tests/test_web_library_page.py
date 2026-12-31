"""실제 웹 페이지와 셸의 공개 동작을 offscreen에서 검증한다."""
import json
import os
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from test_web_library_data import core  # noqa: F401
from watching import watch
from my_video_manager.ui import MainWindow


@pytest.fixture
def window_factory(core, monkeypatch, qapp):
    app = qapp
    windows = []

    def create(mode='1'):
        if mode != '1':
            raise ValueError("window_factory는 웹 기본 모드 '1'만 지원합니다.")
        window = MainWindow(core)
        windows.append(window)
        window.show()
        app.processEvents()
        return window

    yield create
    for window in windows:
        window.tray.quit()
        window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('args', [(), ('1',)])
def test_library_is_web_by_default(window_factory, args):
    from my_video_manager.web_library_page import WebLibraryPage

    window = window_factory(*args)
    assert isinstance(window.library_page, WebLibraryPage)


def test_window_factory_rejects_removed_qt_mode(window_factory):
    with pytest.raises(ValueError, match="웹 기본 모드 '1'만 지원"):
        window_factory('0')


def test_real_web_snapshot_filter_tag_deletion_and_count(window_factory, core):
    video = core.videos()[0]
    tag = core.add_video_tag(video.id, '강의')
    window = window_factory()
    page = window.library_page
    state = json.loads(page.bridge.snapshot())
    assert {v['id'] for v in state['videos']} == {v.id for v in core.videos()}
    assert json.loads(page.bridge.filter('', tag.id))['visibleIds'] == [video.id]
    # 카드는 결과의 첫 화면만 담고 등록 개수는 따로 보낸다(#267).
    assert [v['id'] for v in page.payload()['videos']] == [video.id] and page.payload()['videoCount'] == 3

    core.delete_tag(tag.id)
    window.refresh()
    state = json.loads(page.bridge.snapshot())
    assert state['tags'] == []
    assert set(state['visibleIds']) == {v.id for v in core.videos()}
    assert len(state['videos']) == 3 and len(state['visibleIds']) == 3 and state['videoCount'] == 3

    core.exclude_video(video.id)
    window.refresh()
    state = json.loads(page.bridge.snapshot())
    assert len(state['videos']) == 2 and len(state['visibleIds']) == 2 and state['videoCount'] == 2


def test_focus_request_survives_until_frontend_ready(window_factory):
    window = window_factory()
    page = window.library_page
    targets = []
    page.bridge.libraryFocusRequested.connect(targets.append)
    page.focus_content()
    assert targets == []
    assert json.loads(page.bridge.snapshot())['videos']
    window.web_host.bridge.ready()
    page.bridge.ready()
    assert targets == ['grid']


def test_view_channel_composes_filters_persists_and_refreshes_presence(window_factory, core):
    from my_video_manager.library_views import default_options
    window = window_factory()
    page = window.library_page
    video = core.videos()[0]
    tag = core.add_video_tag(video.id, '고른 태그')
    page.refresh()
    assert json.loads(page.bridge.snapshot())['tags'] == [
        {'id': tag.id, 'name': '고른 태그', 'key': '고른 태그', 'videoCount': 1}]
    options ={**default_options(), 'folders_open': True, 'folder': 'direct', 'tags': [tag.id],
               'card_size': 'large', 'sort': 'added', 'descending': True}
    result = json.loads(page.bridge.view(json.dumps(options)))
    assert result['visibleIds'] == [video.id]
    assert result['chips'] == [{'key': f'tag:{tag.id}', 'label': tag.name, 'range': None, 'reset': {**options, 'tags': []}}]
    assert core.library_view_options() == options
    assert 'error' in json.loads(page.bridge.view('{broken'))
    assert 'error' in json.loads(page.bridge.view(json.dumps({'sort': 'invalid'})))
    assert page.options == options
    page.return_from_playback()
    assert page.visible_ids == [video.id] and page.options == options
    core.delete_tag(tag.id)
    page.refresh()
    assert page.options['tags'] == [] and len(page.visible_ids) == 3


def test_subtitle_or_highlight_change_reapplies_current_filter(window_factory, core):
    from my_video_manager.library_views import default_options
    from my_video_manager.core import Command, CommandType
    window = window_factory()
    page = window.library_page
    page.bridge.view(json.dumps({**default_options(), 'highlights': True}))
    assert page.visible_ids == []
    video = core.videos()[0]
    core.playback.start(video.id, 5)
    core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
    core.playback.end()
    page.refresh_details(video.id)
    assert page.visible_ids == [video.id]




def test_completed_subtitles_refresh_unselected_card_badge(window_factory, core):
    from my_video_manager.subtitles import TranscriberResult
    from test_web_library_data import Media
    from my_video_manager.core import AppCore
    from datetime import datetime, timezone

    class Transcriber:
        def transcribe(self, *args, **kwargs):
            return TranscriberResult('ko', (), model="large-v3")

    writer = AppCore(media=Media(), clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
                     database=core.database, transcriber=Transcriber())
    window = window_factory()
    page = window.library_page
    video_id = next(vid for vid in page.video_ids if vid != page.selected_id)
    changes = []
    page.bridge.libraryChanged.connect(lambda value: changes.append(json.loads(value)))
    writer.request_subtitles(video_id)
    writer.process_next_subtitle()
    window.subtitles.video_changed.emit(video_id)
    assert len(changes) == 1
    assert next(v for v in changes[0]['videos'] if v['id'] == video_id)['hasSubtitles']
    assert changes[0]['selectedId'] == page.selected_id


def test_thumbnails_send_only_ids_and_batch_while_hidden(window_factory):
    window = window_factory()
    page = window.library_page
    changes, details, thumbnails = [], [], []
    page.bridge.libraryChanged.connect(changes.append)
    page.bridge.libraryDetailsChanged.connect(details.append)
    page.bridge.thumbnailsChanged.connect(lambda value: thumbnails.append(json.loads(value)))
    ids = list(page.video_ids)
    page.refresh_thumbnails({ids[0]})
    assert thumbnails == [[ids[0]]]
    assert changes == details == []
    window.hide()
    page.refresh_thumbnails({ids[0]})
    page.refresh_thumbnails(set(ids[1:]))
    assert len(thumbnails) == 1
    window.show()
    assert thumbnails == [[ids[0]], sorted(ids)]
    assert changes == []


def test_folder_expansion_and_panel_width_survive_panel_close_and_settings_reload(window_factory, core):
    from my_video_manager.library_views import default_options
    window = window_factory()
    page = window.library_page
    options = {**default_options(), 'folders_open': True, 'toggled_folders': ['root|child'], 'folder_panel_width': 16}
    page.bridge.view(json.dumps(options))
    page.bridge.view(json.dumps({**page.options, 'folders_open': False}))
    saved = core.library_view_options()
    assert (saved['toggled_folders'], saved['folder_panel_width']) == (['root|child'], 16.0)
    page.bridge.view(json.dumps({**saved, 'folders_open': True}))
    assert (page.options['toggled_folders'], page.options['folder_panel_width']) == (['root|child'], 16.0)


def test_moving_to_another_folder_selects_its_first_video(window_factory, core, tmp_path):
    # 다른 폴더로 옮기면 맨 위에서 시작하도록 첫 카드를 고른다. 패널 여닫기나 정렬처럼 폴더가 그대로면 선택도 그대로다.
    from my_video_manager.library_views import default_options
    watched = tmp_path / 'watched'
    watched.mkdir()
    for name in ('one', 'two'):
        (watched / f'{name}.mp4').write_bytes(name.encode())
    core.add_watched_folder(watched)
    core.scan()
    window = window_factory()
    page = window.library_page
    folder = next(n['id'] for n in page.index.folders if n['path'] == str(watched))
    inside = page.core.library_view_ids({**default_options(), 'folder': folder})
    assert len(inside) == 2
    json.loads(page.bridge.select(inside[1]))
    moved = json.loads(page.bridge.view(json.dumps({**page.options, 'folder': folder})))
    assert moved['visibleIds'] == inside and moved['selectedId'] == inside[0]
    json.loads(page.bridge.select(inside[1]))
    for same_folder in ({'folders_open': True}, {'descending': True}):
        assert json.loads(page.bridge.view(json.dumps({**page.options, **same_folder})))['selectedId'] == inside[1]


@pytest.fixture
def nested(window_factory, core, tmp_path):
    """감시 폴더 watched 아래 keep.mp4, season/s1.mp4, season/extras/clip.mp4. 반환은 (page, 경로→폴더 ID, 이름→영상 ID)."""
    watched = tmp_path / 'watched'
    files = {'keep': watched / 'keep.mp4', 's1': watched / 'season' / 's1.mp4', 'clip': watched / 'season' / 'extras' / 'clip.mp4'}
    for name, path in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    core.add_watched_folder(watched)
    core.scan()
    page = window_factory().library_page
    folders = {Path(n['path']).relative_to(watched).as_posix(): n['id'] for n in page.index.folders if n['kind'] == 'folder'}
    videos = {v.locations[0].path.stem: v.id for v in core.videos() if v.locations[0].path.stem in files}
    return page, folders, videos


def show(page, **changes):
    state = json.loads(page.bridge.view(json.dumps({**page.options, **changes})))
    return state['visibleIds'], [card['id'] for card in state['folderCards']], state['selectedId'], state['selectedFolder']


def test_folder_view_carries_folder_cards_and_selects_the_first_card(nested):
    page, folders, videos = nested
    # 폴더 카드가 영상보다 앞이라 폴더에 들어가면 첫 폴더 카드를 고른다. 폴더 카드를 고르면 고른 영상은 없다.
    assert show(page, folder=folders['.']) == ([videos['keep']], [folders['season']], None, folders['season'])
    assert page.selected_video_id() is None
    assert show(page, folder=folders['season']) == ([videos['s1']], [folders['season/extras']], None, folders['season/extras'])
    # 폴더 카드가 없으면 첫 영상을 고른다.
    assert show(page, folder=folders['season/extras']) == ([videos['clip']], [], videos['clip'], None)
    assert json.loads(page.bridge.snapshot())['folderCards'] == []


def test_going_up_selects_the_folder_card_just_left(nested):
    page, folders, videos = nested
    show(page, folder=folders['season/extras'])
    # 두 단계 위로 올라가도 방금 있던 폴더 쪽의 폴더 카드를 고른다(탐색기와 같다).
    assert show(page, folder=folders['.'])[2:] == (None, folders['season'])
    show(page, folder=folders['season/extras'])
    assert show(page, folder=folders['season'])[2:] == (None, folders['season/extras'])
    # 영상 전체에는 폴더 카드가 없으니 첫 영상을 고른다.
    visible, cards, selected, selected_folder = show(page, folder='')
    assert cards == [] and selected == visible[0] and selected_folder is None


def test_select_folder_and_select_video_replace_each_other(nested):
    page, folders, videos = nested
    show(page, folder=folders['.'])
    assert json.loads(page.bridge.select(videos['keep'])) == {'selectedId': videos['keep']}
    assert (page.selected_id, page.selected_folder) == (videos['keep'], None)
    assert json.loads(page.bridge.selectFolder(folders['season'])) == {'selectedFolder': folders['season']}
    assert (page.selected_id, page.selected_folder, page.selected_video_id()) == (None, folders['season'], None)
    assert 'error' in json.loads(page.bridge.selectFolder('없는 폴더'))
    assert page.selected_folder == folders['season']
    # 정렬처럼 폴더가 그대로인 변경에는 고른 폴더 카드가 그대로다.
    assert show(page, descending=True)[2:] == (None, folders['season'])
    assert json.loads(page.bridge.clearSelection()) == {'selectedId': None, 'selectedFolder': folders['season']}
    # 검사·태그처럼 목록을 다시 읽는 변경과 자막 작업 뒤의 상세 갱신에도 폴더 카드 선택은 영상으로 튕기지 않는다.
    page.core.add_video_tag(videos['keep'], '태그')
    page.refresh()
    page.refresh_details(videos['keep'])
    assert (page.selected_id, page.selected_folder) == (None, folders['season'])
    assert page.payload()['selectedFolder'] == folders['season'] and page.payload()['selectedId'] is None


def test_selection_moved_by_core_lands_on_the_folder_card_holding_that_video(nested):
    page, folders, videos = nested
    show(page, folder=folders['.'])
    page.bridge.select(videos['keep'])
    # 무작위 이어 재생이 끝난 영상이 지금 폴더에 바로 들어 있지 않으면 그 영상이 든 폴더 카드를 고른다.
    page.move_selection(videos['clip'])
    assert (page.selected_id, page.selected_folder) == (None, folders['season'])
    # 바로 든 영상이면 그 영상을 고른다.
    page.move_selection(videos['keep'])
    assert (page.selected_id, page.selected_folder) == (videos['keep'], None)


def test_turning_off_include_subfolders_selects_the_card_holding_the_selected_video(nested):
    page, folders, videos = nested
    visible, cards, _selected, _folder = show(page, folder=folders['.'], include_subfolders=True)
    assert sorted(visible) == sorted(videos.values()) and cards == []
    page.bridge.select(videos['clip'])
    # 고른 영상이 하위 폴더로 들어가 화면에서 사라지면 그 영상이 든 폴더 카드를 고른다.
    assert show(page, include_subfolders=False) == ([videos['keep']], [folders['season']], None, folders['season'])
    # 다시 켜면 폴더 카드가 사라지고 첫 영상을 고른다.
    visible, cards, selected, selected_folder = show(page, include_subfolders=True)
    assert cards == [] and selected == visible[0] and selected_folder is None


def test_query_hides_folder_cards_and_filter_drops_empty_ones(nested):
    page, folders, videos = nested
    tag = page.core.add_video_tag(videos['keep'], '고름')
    page.refresh()
    show(page, folder=folders['.'])
    assert show(page, query='clip') == ([videos['clip']], [], videos['clip'], None)
    # 필터에 맞는 영상이 하위에 없는 폴더 카드는 사라지고, 고른 카드가 사라지면 첫 카드를 고른다.
    assert show(page, query='', tags=[tag.id]) == ([videos['keep']], [], videos['keep'], None)


def test_random_play_list_is_this_folder_only_while_folder_cards_show(nested):
    page, folders, videos = nested
    show(page, folder=folders['.'])
    ids, name = page.random_play_list()
    # 하위 폴더까지 합친 영상을 지금 정렬(제목)로 줄 세운 목록이다.
    assert (ids, name) == ((videos['clip'], videos['keep'], videos['s1']), '이 폴더')
    # 영상이 바로 든 게 없는 폴더에서도 하위 폴더의 영상에서 고른다.
    tag = page.core.add_video_tag(videos['clip'], '특전')
    page.refresh()
    show(page, folder=folders['season'], tags=[tag.id])
    assert page.visible_ids == [] and page.random_play_list() == ((videos['clip'],), '이 폴더')
    for other in ({'include_subfolders': True}, {'include_subfolders': False, 'query': 'clip'}, {'query': '', 'tags': [], 'folder': ''}):
        show(page, **other)
        assert page.random_play_list() == (tuple(page.visible_ids), '현재 결과')


def watch_and_refresh(page, video_id, end):
    watch(page.core, video_id, end)
    page.refresh()


def test_view_carries_the_folder_resume_of_every_folder_under_the_current_filter(nested):
    page, folders, videos = nested
    assert json.loads(page.bridge.snapshot())['folderResumes'] == []
    watch_and_refresh(page, videos['s1'], 40)
    resume = dict(kind='resume', video=videos['s1'], title='s1', resume_point=40, stopped_percent=40)
    expected = [dict(folder=folders['.'], **resume), dict(folder=folders['season'], **resume)]
    assert json.loads(page.bridge.snapshot())['folderResumes'] == expected
    assert json.loads(page.bridge.view(json.dumps({**page.options, 'folder': folders['.']})))['folderResumes'] == expected
    assert page.payload()['folderResumes'] == expected
    assert json.loads(page.bridge.view(json.dumps({**page.options, 'query': 'clip'})))['folderResumes'] == []
    show(page, query='')
    watch_and_refresh(page, videos['s1'], 95)
    following = dict(kind='next', video=videos['clip'], title='clip', resume_point=None, stopped_percent=None)
    assert page.payload()['folderResumes'] == [dict(folder=folders['.'], **following), dict(folder=folders['season'], **following)]


def resume_shown(page, folder_id):
    shown = next(resume for resume in page.payload()['folderResumes'] if resume['folder'] == folder_id)
    return json.loads(page.bridge.resumeFolder(folder_id, shown['video'], shown['kind']))


def test_resume_folder_plays_the_target_in_that_folders_order_and_selects_its_card(nested, monkeypatch):
    page, folders, videos = nested
    played = []
    monkeypatch.setattr(page.window, 'play_video', lambda video_id: played.append((video_id, page.window.playback_list, page.window.playback_list_name)))
    watch_and_refresh(page, videos['s1'], 40)
    show(page, folder=folders['.'])
    page.bridge.select(videos['keep'])
    assert resume_shown(page, folders['season']) == {'selectedFolder': folders['season']}
    assert played == [] and 'error' in resume_shown(page, folders['season'])
    QApplication.processEvents()
    assert played == [(videos['s1'], (videos['clip'], videos['s1']), 'season')]
    assert (page.selected_id, page.selected_folder) == (None, folders['season'])
    show(page, folder=folders['season/extras'])
    assert resume_shown(page, folders['.']) == {'selectedFolder': None}
    QApplication.processEvents()
    assert played[1] == (videos['s1'], (videos['clip'], videos['keep'], videos['s1']), page.index.folders[0]['name'])
    assert (page.selected_id, page.selected_folder) == (videos['clip'], None)
    tag = page.core.add_video_tag(videos['s1'], '보는 중')
    page.refresh()
    show(page, tags=[tag.id])
    resume_shown(page, folders['season'])
    QApplication.processEvents()
    assert played[2][:2] == (videos['s1'], (videos['s1'],))


def test_resume_folder_plays_nothing_when_the_folders_target_is_not_the_one_the_screen_showed(nested, monkeypatch):
    page, folders, videos = nested
    played = []
    monkeypatch.setattr(page.window, 'play_video', played.append)
    watch_and_refresh(page, videos['s1'], 40)
    season = folders['season']
    assert [(resume['video'], resume['kind']) for resume in page.folder_resumes if resume['folder'] == season] == [(videos['s1'], 'resume')]
    for stale in ((videos['clip'], 'resume'), (videos['s1'], 'next')):
        assert '달라졌습니다' in json.loads(page.bridge.resumeFolder(season, *stale))['error']
    QApplication.processEvents()
    assert played == [] and not page.bridge.busy and page.window.playback_list == ()


def test_resume_folder_plays_nothing_when_the_view_changes_between_the_request_and_the_playback(nested, monkeypatch):
    page, folders, videos = nested
    played, errors = [], []
    monkeypatch.setattr(page.window, 'play_video', played.append)
    page.bridge.libraryError.connect(errors.append)
    watch_and_refresh(page, videos['s1'], 40)
    assert json.loads(page.bridge.resumeFolder(folders['season'], videos['s1'], 'resume')) == {'selectedFolder': None}
    show(page, query='clip')
    QApplication.processEvents()
    assert played == [] and not page.bridge.busy and page.window.playback_list == ()
    assert errors == ['이 폴더에는 이어 볼 영상이 없습니다.']


@pytest.mark.parametrize('folder', ['season/extras', 'direct', 'missing', '', '없는 폴더'])
def test_resume_folder_refuses_folders_without_a_target(nested, monkeypatch, folder):
    page, folders, videos = nested
    played = []
    monkeypatch.setattr(page.window, 'play_video', played.append)
    direct = next(video.id for video in page.core.videos() if video.id not in videos.values())
    watch_and_refresh(page, direct, 40)
    watch_and_refresh(page, videos['s1'], 40)
    assert 'direct' in page.index.members
    assert 'error' in json.loads(page.bridge.resumeFolder(folders.get(folder, folder), videos['s1'], 'resume'))
    QApplication.processEvents()
    assert played == [] and not page.bridge.busy


def test_vanished_folder_moves_to_nearest_remaining_parent(window_factory, core, tmp_path):
    import shutil
    watched = tmp_path / 'watched'
    (watched / 'season' / 'extras').mkdir(parents=True)
    (watched / 'keep.mp4').write_bytes(b'keep')
    (watched / 'season' / 'extras' / 'clip.mp4').write_bytes(b'clip')
    core.add_watched_folder(watched)
    core.scan()
    window = window_factory()
    page = window.library_page
    ids = {n['path']: n['id'] for n in page.index.folders}
    page.bridge.view(json.dumps({**page.options, 'folder': ids[str(watched / 'season' / 'extras')]}))
    shutil.rmtree(watched / 'season')
    core.scan()
    page.refresh()
    # 고른 폴더와 그 위 폴더(season)가 사라졌다. 영상 전체가 아니라 남아 있는 감시 폴더로 간다.
    assert page.options['folder'] == ids[str(watched)]
    assert json.loads(page.bridge.snapshot())['options']['folder'] == ids[str(watched)]


def test_detail_panel_shows_no_speech_and_translation_skip_reason(window_factory, core):
    from datetime import datetime, timezone
    from my_video_manager.core import AppCore
    from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
    from test_web_library_data import Media
    from PySide6.QtCore import QPoint
    from qt_wait import wait_for
    from test_library_return_ui import Player

    class Transcriber:
        result = TranscriberResult('nn', (), 0.61, model="large-v3")

        def transcribe(self, *args, **kwargs):
            return self.result

    transcriber = Transcriber()
    writer = AppCore(media=Media(), clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
                     database=core.database, transcriber=transcriber)
    auto, specified, spoken = (v.id for v in core.videos())
    speech = TranscriberResult('en', (TranscriptSegment(0, 1, 'Hello'),), model="large-v3")
    for video_id, language, result in ((auto, None, transcriber.result), (specified, 'ja', transcriber.result),
                                       (spoken, 'en', speech)):
        transcriber.result = result
        writer.request_subtitles(video_id, language)
        writer.process_next_subtitle()
    window = window_factory()
    window.player_factory = Player
    page, host = window.library_page, window.web_host

    def js(code):
        result = []
        host.engine_page.runJavaScript(code, result.append)
        wait_for(lambda: bool(result))
        return result[0]

    def details():
        return js("document.getElementById('detail-scroll')?.innerText ?? ''")

    def select(video_id, expected, *, release_update=False):
        wait_for(lambda: js(f"!!document.getElementById('video-{video_id}')"))
        js(f"document.getElementById('video-{video_id}').scrollIntoView({{block: 'nearest'}})")
        point = json.loads(js(f"JSON.stringify((() => {{ const r = document.getElementById('video-{video_id}').getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2] }})())"))
        wait_for(lambda: js(f"document.elementFromPoint({point[0]}, {point[1]})?.closest('[role=gridcell]')?.id") == f'video-{video_id}')
        QTest.mouseClick(host.view.focusProxy() or host.view, Qt.MouseButton.LeftButton,
                         pos=QPoint(round(point[0]), round(point[1])))
        wait_for(lambda: page.selected_id == video_id)
        if release_update:
            # 새 선택 뒤 이전 자막 갱신을 받는 순서. 두 프레임은 고정 시간이 아니라
            # replay한 React 상태가 DOM에 반영됐다는 완료 표식이다.
            js("window.releaseLibraryUpdate(); requestAnimationFrame(() => requestAnimationFrame(() => { window.libraryUpdateRendered = true }))")
            wait_for(lambda: js("window.libraryUpdateRendered === true"))
        wait_for(lambda: js(f"document.getElementById('video-{video_id}').getAttribute('aria-selected')") == 'true')
        wait_for(lambda: expected in details())
        return details()

    text = select(auto, '원어 자막 · 말소리를 찾지 못했습니다.')
    assert '원어 자막 · 말소리를 찾지 못했습니다.' in text and '0줄' not in text
    assert '번역 자막 없음 · 원어 자막 줄이 없어 만들지 않았습니다.' in text
    # 자막 완료 push가 WebChannel에서 늦게 전달돼도 그사이 고른 영상은 유지한다.
    # 실제 공개 신호가 만든 snapshot 한 개만 보류하고 나머지 메시지는 통과시킨다.
    def hold_update(signal, video_id):
        js("""(() => {
          window.releaseLibraryUpdate = null;
          window.libraryUpdateRendered = false;
          const transport = qt.webChannelTransport, receive = transport.onmessage;
          transport.onmessage = function(event) {
            const data = JSON.parse(event.data);
            if (data.type === 1 && data.object === 'library' && typeof data.args?.[0] === 'string'
                && JSON.parse(data.args[0]).videos) {
              transport.onmessage = receive;
              window.releaseLibraryUpdate = () => receive.call(transport, event);
            } else receive.call(transport, event);
          };
        })()""")
        signal.emit(video_id)
        wait_for(lambda: js("typeof window.releaseLibraryUpdate === 'function'"))

    hold_update(window.subtitles.video_changed, auto)
    text = select(specified, '원어: ja · 말소리를 찾지 못했습니다.', release_update=True)
    assert '번역 자막 없음 · 원어 자막 줄이 없어 만들지 않았습니다.' in text
    hold_update(window.translations.video_changed, specified)
    text = select(spoken, '원어: en · 1줄', release_update=True)
    assert '말소리' not in text and '만들지 않았습니다' not in text

    # 다시 받아써서 말소리를 찾으면 선택 영상의 안내가 정상 요약으로 바뀐다.
    select(auto, '원어 자막 · 말소리를 찾지 못했습니다.')
    transcriber.result = speech
    writer.request_subtitles(auto, 'en')
    writer.process_next_subtitle()
    window.subtitles.video_changed.emit(auto)
    wait_for(lambda: '원어: en · 1줄' in details())
    assert '말소리' not in details() and '만들지 않았습니다' not in details()

    # 완료 갱신에서 선택이 결과 밖으로 빠지면 코어가 정한 대체 선택을 쓴다.
    page.bridge.view(json.dumps({**page.options, 'query': core.video(specified).title}))
    window.subtitles.video_changed.emit(auto)
    wait_for(lambda: js("document.getElementById('library-grid').getAttribute('aria-activedescendant')") == f'video-{specified}')
    wait_for(lambda: '원어: ja · 말소리를 찾지 못했습니다.' in details())
    assert page.selected_id == specified

    # 일반 갱신/재생 복귀는 현재 웹 선택보다 코어의 명시적인 선택을 우선한다.
    page.bridge.view(json.dumps({**page.options, 'query': ''}))
    page.bridge.select(spoken)
    page.return_from_playback()
    wait_for(lambda: js("document.getElementById('library-grid').getAttribute('aria-activedescendant')") == f'video-{spoken}')
    wait_for(lambda: '원어: en · 1줄' in details())
    assert page.selected_id == spoken

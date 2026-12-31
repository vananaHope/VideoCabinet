"""WebChannel 공개 슬롯의 선택·필터·작업 허용 범위와 오류 응답."""
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from datetime import datetime, timezone
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QWidget
import pytest

from test_web_library_data import Media, core  # noqa: F401
from my_video_manager.core import AppCore
from my_video_manager.library_operations import LibraryOperations
from my_video_manager.web_library_bridge import LibraryBridge
from my_video_manager.web_library_data import snapshot_data, filter_ids


class Page(QWidget):
    def __init__(self, core):
        super().__init__()
        self.core = core
        self.snapshot = core.library_snapshot()
        self.cards = snapshot_data(self.snapshot)
        self.card_index = {v['id']: v for v in self.cards}
        self.video_ids = {v['id'] for v in self.cards}
        self.visible_ids = list(self.video_ids)
        self.selected_id = self.visible_ids[0]
        self.selected_folder, self.folder_cards = None, []
        self.query, self.tag_id = '', None
        self.worker = None
        self.played = []
        self.played_all = []
        self.played_scopes = []
        self.played_names = []
        self.random_list = None
        self.window = SimpleNamespace(play=self.play, play_random_video=self.played_all.append)

    def play(self, video_id, *, random_scope=None, source_name='현재 결과'):
        self.played.append(video_id)
        self.played_scopes.append(random_scope)
        self.played_names.append(source_name)

    def is_active(self):
        return self.isVisible()

    def payload(self):
        return {'videos': self.cards, 'visibleIds': self.visible_ids, 'selectedId': self.selected_id}

    def snapshot_payload(self):
        return self.payload()

    def stamp(self, data):
        return json.dumps(data)

    def apply_filters(self):
        self.visible_ids = filter_ids(self.cards, self.query, self.tag_id)
        if self.selected_id not in self.visible_ids:
            self.selected_id = next(iter(self.visible_ids), None)

    def visible_video_ids(self):
        return tuple(self.visible_ids)

    def random_play_list(self):
        return self.random_list or (self.visible_video_ids(), '현재 결과')

    def refresh_details(self, video_id):
        pass


@pytest.fixture
def bridge(core):
    app = QApplication.instance() or QApplication([])
    page = Page(core)
    bridge = LibraryBridge(page)
    yield bridge, page, app


def test_slots_serialize_core_data_filter_and_selection(bridge):
    bridge, page, app = bridge
    state = json.loads(bridge.snapshot())
    assert len(state['videos']) == len(page.core.videos())
    filtered = json.loads(bridge.filter('한글', 0))
    video_id, = filtered['visibleIds']
    assert json.loads(bridge.select(video_id)) == {'selectedId': video_id}
    assert json.loads(bridge.details(video_id))['has_transcript'] is False
    assert 'error' in json.loads(bridge.select(999999))
    assert 'error' in json.loads(bridge.details(999999))


def test_clear_selection_keeps_a_selection_in_the_result(bridge):
    bridge, page, app = bridge
    # 늦게 도착해도 지금 결과에 든 선택은 지우지 않는다.
    video_id = page.selected_id
    assert json.loads(bridge.clearSelection()) == {'selectedId': video_id, 'selectedFolder': None}
    assert page.selected_id == video_id


def test_clear_selection_clears_a_selection_outside_the_result(bridge):
    bridge, page, app = bridge
    # 0개 결과를 기다리는 동안 이전 결과에서 고른 영상은 라이브러리에 있어 받아들이고, 결과 반영 뒤 비운다.
    picked = page.selected_id
    assert json.loads(bridge.filter('없는 제목', 0))['visibleIds'] == []
    assert json.loads(bridge.select(picked)) == {'selectedId': picked}
    assert json.loads(bridge.clearSelection()) == {'selectedId': None, 'selectedFolder': None}
    assert page.selected_id is None
    assert json.loads(bridge.clearSelection()) == {'selectedId': None, 'selectedFolder': None}


def test_clear_selection_keeps_a_shown_folder_card_and_clears_one_that_left(bridge):
    bridge, page, app = bridge
    # 폴더 카드를 골랐으면 영상이 아니라 폴더 카드가 지금 결과에 있는지로 가린다.
    page.selected_id, page.selected_folder, page.folder_cards = None, 'root|안쪽', [{'id': 'root|안쪽'}]
    assert json.loads(bridge.clearSelection()) == {'selectedId': None, 'selectedFolder': 'root|안쪽'}
    page.folder_cards = []
    assert json.loads(bridge.clearSelection()) == {'selectedId': None, 'selectedFolder': None}
    assert (page.selected_id, page.selected_folder) == (None, None)


def test_details_include_external_tracks_partial_success_and_failure(bridge, monkeypatch):
    bridge, page, app = bridge
    core = page.core
    video = core.videos()[0]
    path = video.locations[0].path
    assert json.loads(bridge.details(video.id))['externalSubtitles'] == []
    path.with_suffix('.smi').write_text(
        '<SYNC Start=1000><P Class=KRCC>한국어<P Class=ENCC>English', encoding='utf-8')
    path.with_suffix('.srt').write_text(
        '1\n00:00:01,000 --> 00:00:02,000\n부분 성공\n\n깨진 블록', encoding='utf-8')
    path.with_suffix('.broken.vtt').write_bytes(b'\xff\xfeX')
    scan = core.scan()
    monkeypatch.setattr(core, 'external_subtitles', lambda *_: pytest.fail('본문 조회는 불필요'))
    data = json.loads(bridge.details(video.id))
    files = {file['name']: file for file in data['externalSubtitles']}
    assert len(files) == 3
    tracks = files[path.with_suffix('.smi').name]['subtitles']
    assert [(s['language'], s['languageLabel'], s['lineCount']) for s in tracks] == [
        ('ko', '한국어', 1), ('en', '영어', 1)]
    assert all(s['languageClass'] == '' for s in tracks)
    partial = files[path.with_suffix('.srt').name]
    assert partial['warning'] == '1개 블록을 건너뜀'
    assert any(issue.message == '외부 자막: 1개 블록을 건너뜀' for issue in scan.issues)
    assert partial['subtitles'][0]['languageLabel'] == '언어 모름'
    assert partial['subtitles'][0]['lineCount'] == 1
    failure = files[path.with_suffix('.broken.vtt').name]
    assert failure['warning'] and failure['subtitles'] == []
    assert str(path.parent) not in json.dumps(data)
    assert data['original_lines'] == data['translated_lines'] == 0


def test_duplicate_file_names_and_same_language_tracks_are_distinguishable(bridge):
    bridge, page, app = bridge
    core = page.core
    video = core.videos()[0]
    path = video.locations[0].path
    copies = []
    for folder in ('원본', '복사본'):
        copy = path.parent / folder / path.name
        copy.parent.mkdir()
        copy.write_bytes(path.read_bytes())
        copy.with_suffix('.smi').write_text(
            '<STYLE>.KRCC {lang:ko;} .COMMENT {lang:ko;} .ENCC {lang:en;}</STYLE>'
            '<SYNC Start=1000><P Class=KRCC>대사<P Class=COMMENT>해설<P Class=ENCC>English',
            encoding='utf-8')
        core.add_file(copy)
        copies.append(copy)
    files = json.loads(bridge.details(video.id))['externalSubtitles']
    assert {f['name'] for f in files} == {path.with_suffix('.smi').name}
    assert {f['folderLabel'] for f in files} == {'원본', '복사본'}
    for file in files:
        assert [(t['languageLabel'], t['languageClass']) for t in file['subtitles']] == [
            ('한국어', 'KRCC'), ('한국어', 'COMMENT'), ('영어', '')]
    assert str(path.parent) not in json.dumps(files)
    assert all(t.language_class in ('krcc', 'comment', 'encc')
               for f in core.external_subtitles(video.id) for t in f.subtitles)
    copies[0].with_suffix('.smi').unlink()
    core.scan()
    remaining, = json.loads(bridge.details(video.id))['externalSubtitles']
    assert remaining['name'] == path.with_suffix('.smi').name


def test_action_rejects_arbitrary_methods_and_missing_ids(bridge):
    bridge, page, app = bridge
    video_id = page.selected_id
    # 추천 재생·관심 없음은 추천 탭의 작업이다. 라이브러리 작업 이름으로는 받지 않는다.
    for name, target in [('delete_file', video_id), ('play', 999999), ('playGem', video_id), ('dismiss', video_id)]:
        assert 'error' in json.loads(bridge.action(name, target))
    assert page.played == []
    assert len(page.core.videos()) == 3


def test_play_is_queued_and_duplicate_request_cannot_reenter(bridge):
    bridge, page, app = bridge
    video_id = page.selected_id
    assert json.loads(bridge.action('play', video_id)) == {'ok': True}
    assert page.played == []
    assert 'error' in json.loads(bridge.action('play', video_id))
    app.processEvents()
    assert page.played == [video_id]
    assert not bridge.busy


def test_scanning_rejects_library_mutation(bridge):
    bridge, page, app = bridge
    page.worker = object()
    for action in ('rename', 'reconnect', 'exclude'):
        assert 'error' in json.loads(bridge.action(action, page.selected_id))



def test_random_play_picks_from_current_results_and_queues_existing_play(bridge):
    bridge, page, app = bridge
    json.loads(bridge.filter('python', 0))
    results = set(page.visible_ids)
    assert len(results) == 2
    picked = []
    for _ in range(4):
        reply = json.loads(bridge.randomPlay())
        assert set(reply) == {'videoId'} and reply['videoId'] in results
        assert page.selected_id == reply['videoId']
        assert 'error' in json.loads(bridge.randomPlay())
        app.processEvents()
        picked.append(reply['videoId'])
    assert page.played == picked
    assert all(scope.kind == 'list' and set(scope.video_ids) == results for scope in page.played_scopes)
    # 후보가 둘이면 직전 영상을 다시 고르지 않는다.
    assert all(a != b for a, b in zip(picked, picked[1:]))
    assert not bridge.busy


def test_random_play_inside_folder_picks_from_whole_folder_and_names_the_list(bridge):
    # 폴더 카드를 보이는 폴더 안에서는 화면에 보이는 영상이 아니라 페이지가 알려 준 "이 폴더"(하위 폴더까지)에서 고른다.
    bridge, page, app = bridge
    inside = tuple(sorted(page.video_ids)[:2])
    page.visible_ids = []
    page.random_list = (inside, '이 폴더')
    reply = json.loads(bridge.randomPlay())
    assert reply['videoId'] in inside
    app.processEvents()
    assert page.played == [reply['videoId']] and page.played_names == ['이 폴더']
    assert page.played_scopes[0].kind == 'list' and page.played_scopes[0].video_ids == inside


def test_random_play_without_candidates_is_info_not_error(bridge):
    bridge, page, app = bridge
    json.loads(bridge.filter('없는 제목', 0))
    assert page.visible_ids == []
    assert json.loads(bridge.randomPlay()) == {'videoId': None, 'message': '재생할 영상이 없습니다.'}
    for video_id in page.video_ids:
        page.core.exclude_video(video_id)
    json.loads(bridge.filter('', 0))
    assert json.loads(bridge.randomPlay())['videoId'] is None
    app.processEvents()
    assert page.played == [] and not bridge.busy


def test_whole_library_random_play_ignores_current_results_and_uses_whole_playlist(bridge):
    bridge, page, app = bridge
    json.loads(bridge.filter('없는 제목', 0))
    assert page.visible_ids == []
    reply = json.loads(bridge.randomPlayAll())
    assert reply['videoId'] in page.video_ids and page.selected_id == reply['videoId']
    assert 'error' in json.loads(bridge.randomPlayAll())
    app.processEvents()
    assert page.played_all == [reply['videoId']] and page.played == [] and not bridge.busy
    for video_id in page.video_ids:
        page.core.exclude_video(video_id)
    assert json.loads(bridge.randomPlayAll()) == {'videoId': None, 'message': '재생할 영상이 없습니다.'}
    app.processEvents()
    assert page.played_all == [reply['videoId']] and not bridge.busy


def test_empty_random_scope_passes_all_videos_scope_to_playback(bridge):
    from my_video_manager.random_continuous_play import RandomPlayScope

    bridge, page, app = bridge
    json.loads(bridge.filter('없는 제목', 0))
    assert page.visible_ids == []
    reply = json.loads(bridge.random_play(lambda: {}))
    assert reply['videoId'] in page.video_ids
    app.processEvents()
    assert page.played == [reply['videoId']]
    assert page.played_scopes == [RandomPlayScope()]
    assert not bridge.busy


def test_random_play_is_not_locked_during_scan(bridge):
    bridge, page, app = bridge
    page.worker = object()
    video_id = json.loads(bridge.randomPlay())['videoId']
    app.processEvents()
    assert page.played == [video_id]


def test_tag_random_play_uses_or_scope_beyond_current_results(bridge):
    bridge, page, app = bridge
    a, b, c = sorted(page.video_ids)[:3]
    red = page.core.add_video_tag(a, 'red')
    blue = page.core.add_video_tag(b, 'blue')
    page.core.add_video_tag(c, 'green')
    page.snapshot = page.core.library_snapshot()
    json.loads(bridge.filter('없는 제목', 0))
    assert page.visible_ids == []
    candidates = {tag['id']: set(tag['videoIds']) for tag in json.loads(bridge.randomTagCandidates())['tags']}
    assert candidates[red.id] == {a} and candidates[blue.id] == {b}
    picked = []
    for _ in range(3):
        reply = json.loads(bridge.randomPlayTags(json.dumps([red.id, blue.id])))
        assert reply['videoId'] in {a, b} and page.selected_id == reply['videoId']
        app.processEvents()
        picked.append(reply['videoId'])
    assert page.played == picked and all(x != y for x, y in zip(picked, picked[1:]))
    assert all(scope.kind == 'tags' and scope.tag_ids == (red.id, blue.id) for scope in page.played_scopes)
    assert not bridge.busy


def test_tag_candidates_come_from_page_snapshot_without_rereading(bridge, monkeypatch):
    bridge, page, app = bridge
    video_id = sorted(page.video_ids)[0]
    tag = page.core.add_video_tag(video_id, 'snap')
    page.snapshot = page.core.library_snapshot()
    monkeypatch.setattr(page.core, 'videos', lambda: pytest.fail('스냅숏이 있으면 영상을 다시 읽지 않는다'))
    monkeypatch.setattr(page.core, 'video_tags_map', lambda: pytest.fail('스냅숏이 있으면 태그를 다시 읽지 않는다'))
    tags = json.loads(bridge.randomTagCandidates())['tags']
    assert {'id': tag.id, 'videoIds': [video_id]} in tags
    page.snapshot = None
    assert json.loads(bridge.randomTagCandidates()) == {'tags': []}


def test_tag_candidates_failure_is_error_reply(bridge, monkeypatch):
    bridge, page, app = bridge

    def fail(snapshot):
        raise OSError('읽기 실패')
    monkeypatch.setattr(page.core, 'random_tag_candidates', fail)
    assert json.loads(bridge.randomTagCandidates()) == {'error': '읽기 실패'}


@pytest.mark.parametrize('tag_ids', ['[]', '[999999]'])
def test_tag_random_play_without_candidates_is_info(bridge, tag_ids):
    bridge, page, app = bridge
    assert json.loads(bridge.randomPlayTags(tag_ids)) == {'videoId': None, 'message': '재생할 영상이 없습니다.'}
    app.processEvents()
    assert page.played == [] and not bridge.busy


@pytest.mark.parametrize('tag_ids', ['', '{"a": 1}', '[1, "2"]', '[true]', '[1.5]', 'null'])
def test_tag_random_play_rejects_malformed_tag_lists(bridge, tag_ids):
    bridge, page, app = bridge
    assert 'error' in json.loads(bridge.randomPlayTags(tag_ids))
    app.processEvents()
    assert page.played == [] and not bridge.busy


def test_tag_random_play_waits_for_busy_bridge(bridge):
    bridge, page, app = bridge
    tag = page.core.add_video_tag(sorted(page.video_ids)[0], 'busy')
    bridge.busy = True
    assert 'error' in json.loads(bridge.randomPlayTags(json.dumps([tag.id])))
    bridge.busy = False
    app.processEvents()
    assert page.played == []


def add_highlight(core, video_id):
    core.playback.start(video_id, 12.125)
    core.execute_highlight_command(core.command_for_key('Insert'))
    core.playback.end()
    highlight, = core.highlights(video_id)
    core.update_highlight(highlight.id, start=12.125, end=20.5, note='다시 볼 장면')
    core.add_highlight_tag(highlight.id, '중요')
    return highlight.id


def test_highlight_list_serializes_times_note_and_tags_and_validates_owner(bridge):
    bridge, page, app = bridge
    video_id = page.selected_id
    assert json.loads(bridge.highlights(video_id)) == []
    hid = add_highlight(page.core, video_id)
    entry, = json.loads(bridge.highlights(video_id))
    assert (entry['id'], entry['start'], entry['end'], entry['note']) == (hid, 12.125, 20.5, '다시 볼 장면')
    assert entry['tags'][0]['name'] == '중요'
    other = next(vid for vid in page.video_ids if vid != video_id)
    for method in (bridge.playHighlight, bridge.editHighlight):
        assert 'error' in json.loads(method(other, hid))
        assert 'error' in json.loads(method(video_id, 999999))
    assert 'error' in json.loads(bridge.highlights(999999))


def test_highlight_play_uses_existing_entry_at_exact_time_and_preserves_playlist(bridge):
    bridge, page, app = bridge
    video_id = page.selected_id
    hid = add_highlight(page.core, video_id)
    page.window.play_video = lambda vid, **kwargs: page.played.append((vid, kwargs))
    page.window.set_playback_list = lambda ids, name=None: vars(page.window).update(
        playback_list=ids, playback_list_name=name)
    assert json.loads(bridge.playHighlight(video_id, hid)) == {'ok': True}
    assert not page.played
    assert 'error' in json.loads(bridge.playHighlight(video_id, hid))
    app.processEvents()
    assert page.played == [(video_id, {'start': 12.125})]
    assert page.window.playback_list == tuple(page.visible_ids)
    assert page.window.playback_list_name == '현재 결과'
    assert not bridge.busy


def test_deleted_highlight_is_revalidated_before_queued_play(bridge):
    bridge, page, app = bridge
    hid = add_highlight(page.core, page.selected_id)
    errors = []
    bridge.libraryError.connect(errors.append)
    bridge.playHighlight(page.selected_id, hid)
    page.core.delete_highlight(hid)
    app.processEvents()
    assert errors and page.played == [] and not bridge.busy


def test_highlight_edit_opens_existing_editor_and_refreshes_details(bridge, monkeypatch):
    from my_video_manager.web_dialogs_entries import HighlightEditor
    bridge, page, app = bridge
    hid = add_highlight(page.core, page.selected_id)
    refreshed = []
    page.refresh_details = refreshed.append

    def save(dialog):
        assert dialog.highlight.id == hid
        dialog.core.update_highlight(hid, start=dialog.highlight.start,
                                     end=dialog.highlight.end, note='수정한 메모')

    monkeypatch.setattr(HighlightEditor, 'exec', save)
    assert json.loads(bridge.editHighlight(page.selected_id, hid)) == {'ok': True}
    app.processEvents()
    assert json.loads(bridge.highlights(page.selected_id))[0]['note'] == '수정한 메모'
    assert refreshed == [page.selected_id] and not bridge.busy


@pytest.mark.parametrize('folders,expected', [
    (('원본/영화', '백업/영화', '기타'), ('원본/영화', '백업/영화', '기타')),
    (('원본/한국/영화', '백업/한국/영화', '기타/외국/영화'),
     ('원본/한국/영화', '백업/한국/영화', '외국/영화')),
])
def test_mirror_copies_use_minimal_parent_suffix(bridge, folders, expected):
    bridge, page, app = bridge
    core = page.core
    video = core.videos()[0]
    path = video.locations[0].path
    for folder in folders:
        copy = path.parent / folder / path.name
        copy.parent.mkdir(parents=True)
        copy.write_bytes(path.read_bytes())
        copy.with_suffix('.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\n대사', encoding='utf-8')
        core.add_file(copy)
    files = json.loads(bridge.details(video.id))['externalSubtitles']
    assert {f['folderLabel'] for f in files} == {str(Path(p)) for p in expected}
    assert {f['name'] for f in files} == {path.with_suffix('.srt').name}
    assert all(summary.name == path.with_suffix('.srt').name
               for summary in core.external_subtitle_summaries(video.id))
    assert str(path.parent) not in json.dumps(files)


@pytest.mark.skipif(os.name != 'nt', reason='Windows 드라이브 및 UNC anchor')
@pytest.mark.parametrize('parents', [('D:/', 'E:/'), ('//server/one/', '//server/two/'),
                                    ('D:/영화', 'E:/영화')])
def test_root_copies_keep_drive_or_share_anchor(bridge, parents):
    bridge, page, app = bridge
    core = page.core
    video = core.videos()[0]
    # 루트에 파일을 쓰지 않고 이미 수집된 파일 경로를 재현한다.
    with sqlite3.connect(core.database) as db:
        for parent in parents:
            db.execute("INSERT INTO external_subtitle_files(video_id,path,size,mtime_ns) VALUES(?,?,0,0)",
                       (video.id, str(Path(parent) / 'lesson.srt')))
    files = json.loads(bridge.details(video.id))['externalSubtitles']
    assert {f['folderLabel'] for f in files} == {str(Path(p)) for p in parents}
    assert {f['name'] for f in files} == {'lesson.srt'}


class FolderPage(LibraryOperations, Page):
    """폴더 작업을 실제 구현(LibraryOperations)으로 돌린다. 검사만 작업자 스레드 없이 그 자리에서 돌려 결과를 적는다."""

    def __init__(self, core):
        super().__init__(core)
        self.index = core.library_view_index(self.snapshot)
        self.statuses, self.scans = [], []
        self.window.show_status = self.statuses.append

    def scan(self, *, operation):
        if self.worker is not None:
            raise ValueError('진행 중인 검사가 끝난 뒤 다시 시도하세요.')
        self.scans.append(operation())


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """감시 폴더 아래 애니/a.mkv와 영화/b.mkv, 감시 폴더 밖에서 직접 추가한 c.mkv. 반환은 (bridge, page, 감시 폴더)."""
    QApplication.instance() or QApplication([])
    core = AppCore(media=Media(), clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc), database=tmp_path / 'data/library.sqlite3')
    watched = tmp_path / '감시'
    for path in (watched / '애니' / 'a.mkv', watched / '영화' / 'b.mkv', tmp_path / '따로' / 'c.mkv'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(path.name.encode())
        core.add_file(path)
    core.add_watched_folder(watched)
    page = FolderPage(core)
    return LibraryBridge(page), page, watched


def folder_id(page, path):
    return next(node['id'] for node in page.index.folders if node['path'] == str(path))


def test_video_folders_lists_where_the_video_sits(folders):
    bridge, page, watched = folders
    by_name = {video.locations[0].path.name: video.id for video in page.core.videos()}
    assert [node['path'] for node in json.loads(bridge.videoFolders(by_name['a.mkv']))['folders']] == [str(watched / '애니')]
    # 감시 폴더 밖의 영상은 직접 추가 묶음으로 간다.
    assert [node['id'] for node in json.loads(bridge.videoFolders(by_name['c.mkv']))['folders']] == ['direct']
    assert '없는 영상' in json.loads(bridge.videoFolders(999))['error']


def test_folder_action_opens_the_folder_and_reports_failure(folders, monkeypatch):
    bridge, page, watched = folders
    anime = folder_id(page, watched / '애니')
    opened = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(Path(url.toLocalFile())) or True)
    assert json.loads(bridge.folderAction('open', anime)) == {'ok': True}
    assert opened == [watched / '애니']
    # 폴더가 옮겨졌거나 드라이브가 끊겨 열지 못하면 그 위치를 넣어 알린다.
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: False)
    error = json.loads(bridge.folderAction('open', anime))['error']
    assert '열지 못했습니다' in error and str(watched / '애니') in error


def test_folder_action_copies_the_location(folders):
    bridge, page, watched = folders
    assert json.loads(bridge.folderAction('copy', folder_id(page, watched / '영화'))) == {'ok': True}
    assert QApplication.clipboard().text() == str(watched / '영화')
    assert page.statuses == [f"위치를 복사했습니다: {watched / '영화'}"]


def test_folder_action_rescans_only_that_folder(folders):
    bridge, page, watched = folders
    for folder in ('애니', '영화'):
        (watched / folder / 'new.mkv').write_bytes(f'new in {folder}'.encode())
    assert json.loads(bridge.folderAction('rescan', folder_id(page, watched / '애니'))) == {'ok': True}
    assert [result.added for result in page.scans] == [1]
    assert {path.name for video in page.core.videos() for path in (location.path for location in video.locations)} == {'a.mkv', 'b.mkv', 'c.mkv', 'new.mkv'}
    assert sum(location.path == watched / '영화' / 'new.mkv' for video in page.core.videos() for location in video.locations) == 0
    # 검사나 다른 작업이 진행 중이면 거절한다.
    page.worker = object()
    assert '검사가 끝난 뒤' in json.loads(bridge.folderAction('rescan', folder_id(page, watched / '영화')))['error']
    page.worker, bridge.busy = None, True
    assert '작업이 끝난 뒤' in json.loads(bridge.folderAction('rescan', folder_id(page, watched / '영화')))['error']
    assert len(page.scans) == 1


@pytest.mark.parametrize('action, folder', [('open', 'direct'), ('rescan', 'direct'), ('copy', 'missing'), ('open', ''), ('open', 'nowhere'), ('delete', None)])
def test_folder_action_refuses_groups_unknown_folders_and_unknown_actions(folders, monkeypatch, action, folder):
    bridge, page, watched = folders
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: pytest.fail('열지 않아야 한다'))
    target = folder_id(page, watched / '애니') if folder is None else folder
    assert '지원하지 않는' in json.loads(bridge.folderAction(action, target))['error']
    assert not page.scans and not page.statuses

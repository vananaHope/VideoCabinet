"""라이브러리 전용 QWebChannel 객체. 웹에는 JSON 값과 제한된 작업 이름만 공개한다."""

from PySide6.QtCore import QObject, QTimer
import json
from pathlib import Path
import sqlite3

from .web_library_data import details_data, highlights_data, tag_candidates_data
from .web_library_contract import FOLDER_ACTIONS, MENU_ACTIONS, SCAN_LOCKED_ACTIONS, LIBRARY
from .web_json import encode
from .random_play import NO_CANDIDATE_MESSAGE


class LibraryBridge(QObject):
    thumbnailsChanged = LIBRARY.signal('thumbnailsChanged')
    libraryChanged = LIBRARY.signal('libraryChanged')
    libraryDetailsChanged = LIBRARY.signal('libraryDetailsChanged')
    libraryFocusRequested = LIBRARY.signal('libraryFocusRequested')
    libraryError = LIBRARY.signal('libraryError')
    libraryKeyBindingsChanged = LIBRARY.signal('libraryKeyBindingsChanged')
    librarySuggestionChanged = LIBRARY.signal('librarySuggestionChanged')

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.busy = False

    @LIBRARY.slot('snapshot')
    def snapshot(self):
        return self.page.stamp(self.page.snapshot_payload())

    @LIBRARY.slot('videos')
    def videos(self, ids):
        # 화면을 그린 뒤 나머지 카드를 나눠 받는다(#267). 라이브러리에 없는 영상은 빼고 돌려준다.
        # 세대를 붙여, 이 응답보다 뒤에 보낸 갱신의 카드를 늦게 도착한 이 응답이 덮지 않게 한다.
        try:
            requested = json.loads(ids)
            if not isinstance(requested, list) or not all(type(video_id) is int for video_id in requested):
                raise ValueError('영상 목록이 올바르지 않습니다.')
        except ValueError as error:
            return encode({'error': str(error)})
        cards = self.page.card_index
        return self.page.stamp({'videos': [cards[video_id] for video_id in requested if video_id in cards]})

    @LIBRARY.slot('ready')
    def ready(self):
        self.page.frontend_ready()
        return encode({'ok': True})

    @LIBRARY.slot('filter')
    def filter(self, query, tag_id):
        self.page.query, self.page.tag_id = query, tag_id if tag_id > 0 else None
        self.page.apply_filters()
        return self.page.stamp({'visibleIds': self.page.visible_ids, 'selectedId': self.page.selected_id})

    @LIBRARY.slot('view')
    def view(self, options):
        try:
            self.page.set_view(json.loads(options))
            return self.page.stamp(self.page.view_payload())
        except (ValueError, TypeError, OSError) as error:
            return encode({'error': str(error)})

    @LIBRARY.slot('select')
    def select(self, video_id):
        # 보기 요청은 응답 전에 코어의 결과를 새 조건으로 바꾼다. 웹은 그 응답을 기다리는 동안 이전 결과를 그대로 두고
        # 그 카드도 고르게 하므로, 지금 조건의 결과가 아니라 라이브러리에 있는지로 받는다(#266).
        # 새 결과를 반영할 때 그 선택이 결과에 없으면 웹이 결과의 선택을 다시 알린다.
        if video_id not in self.page.video_ids:
            return encode({'error': '현재 라이브러리에 없는 영상입니다.'})
        self.page.selected_id = video_id
        return encode({'selectedId': video_id})

    @LIBRARY.slot('selectFolder')
    def selectFolder(self, folder_id):
        # 폴더 카드를 고른다. 영상 선택과 같은 까닭(#266)으로 지금 결과의 카드인지가 아니라 라이브러리에 있는 폴더인지로 받는다.
        if self.page.index is None or folder_id not in self.page.index.members:
            return encode({'error': '현재 라이브러리에 없는 폴더입니다.'})
        self.page.select_folder(folder_id)
        return encode({'selectedFolder': folder_id})

    @LIBRARY.slot('clearSelection')
    def clearSelection(self):
        # 기다리는 동안 이전 결과에서 고른 카드가 0개가 된 마지막 결과에 없으면 웹은 선택을 비운다. 코어도 따라 비운다.
        # 늦게 도착해도 그사이 결과에 든 선택은 지우지 않는다(#266).
        page = self.page
        if page.selected_folder is not None:
            if not any(card['id'] == page.selected_folder for card in page.folder_cards):
                page.selected_id = page.selected_folder = None
        elif page.selected_id not in page.visible_ids:
            page.selected_id = None
        return encode({'selectedId': page.selected_id, 'selectedFolder': page.selected_folder})

    @LIBRARY.slot('details')
    def details(self, video_id):
        try:
            if video_id not in self.page.video_ids:
                raise ValueError('현재 라이브러리에 없는 영상입니다.')
            return encode(details_data(self.page.core.library_details(video_id),
                                       self.page.core.external_subtitle_summaries(video_id)))
        except (ValueError, OSError) as error:
            return encode({'error': str(error)})

    @LIBRARY.slot('action')
    def action(self, action, video_id):
        if action not in MENU_ACTIONS or video_id not in self.page.video_ids:
            return encode({'error': '지원하지 않는 작업 또는 영상입니다.'})
        if self.busy or (self.page.worker is not None and action in SCAN_LOCKED_ACTIONS):
            return encode({'error': '진행 중인 작업이 끝난 뒤 다시 시도하세요.'})
        self.busy = True
        # WebChannel 응답을 먼저 돌려주고 Qt 대화상자의 중첩 이벤트 루프를 연다.
        QTimer.singleShot(0, lambda: self.perform(action, video_id))
        return encode({'ok': True})

    @LIBRARY.slot('suggestSimilar')
    def suggestSimilar(self, tag_id):
        if not any(tag.id == tag_id for tag in self.page.core.tags()):
            return encode({'error': '없는 태그입니다.'})
        if self.busy:
            return encode({'error': '진행 중인 작업이 끝난 뒤 다시 시도하세요.'})
        self.busy = True
        QTimer.singleShot(0, lambda: self.perform_suggestions(tag_id))
        return encode({'ok': True})

    @LIBRARY.slot('closeSuggestion')
    def closeSuggestion(self, tag_id):
        try:
            self.page.suggestion_banner.close(tag_id)
        except (ValueError, OSError, sqlite3.Error) as error:
            return encode({'error': str(error)})
        return encode({'ok': True})

    def perform_suggestions(self, tag_id):
        page = self.page
        try:
            page.suggest_similar(tag_id)
        except (ValueError, OSError, RuntimeError) as error:
            self.libraryError.emit(str(error))
        finally:
            self.busy = False
            if page.is_active():
                page.focus_content()

    @LIBRARY.slot('videoFolders')
    def videoFolders(self, video_id):
        # "폴더에서 보기"가 갈 곳. 고르는 것은 웹이 한다(하나면 바로 가고 여럿이면 묻는다).
        index = self.page.index
        if index is None or video_id not in self.page.video_ids:
            return encode({'error': '현재 라이브러리에 없는 영상입니다.'})
        return encode({'folders': index.holding_folders(video_id)})

    @LIBRARY.slot('folderAction')
    def folderAction(self, action, folder_id):
        page = self.page
        # 위치로 만든 폴더만 받는다. 직접 추가·파일 없음은 열 곳도 다시 검사할 곳도 없다.
        folder = next((node for node in page.index.folders if node['id'] == folder_id and node['kind'] == 'folder'), None) if page.index else None
        if action not in FOLDER_ACTIONS or folder is None:
            return encode({'error': '지원하지 않는 작업 또는 폴더입니다.'})
        try:
            if action == 'rescan' and self.busy:
                raise ValueError('진행 중인 작업이 끝난 뒤 다시 시도하세요.')
            {'open': page.open_folder, 'copy': page.copy_folder_location, 'rescan': page.rescan_folder}[action](Path(folder['path']))
        except (ValueError, OSError) as error:
            return encode({'error': str(error)})
        return encode({'ok': True})

    @LIBRARY.slot('resumeFolder')
    def resumeFolder(self, folder_id, shown_video_id, shown_kind):
        try:
            self.page.reject_stale_folder_resume(folder_id, shown_video_id, shown_kind)
        except ValueError as error:
            return encode({'error': str(error)})
        if self.busy:
            return encode({'error': '진행 중인 작업이 끝난 뒤 다시 시도하세요.'})
        self.busy = True
        QTimer.singleShot(0, lambda: self.perform_folder_resume(folder_id, shown_video_id, shown_kind))
        return encode({'selectedFolder': self.page.select_folder_card(folder_id)})

    def perform_folder_resume(self, folder_id, shown_video_id, shown_kind):
        page = self.page
        try:
            page.resume_folder(folder_id, shown_video_id, shown_kind)
        except (ValueError, OSError, RuntimeError) as error:
            self.libraryError.emit(str(error))
        finally:
            self.busy = False
            if page.is_active():
                page.focus_content()

    @LIBRARY.slot('randomPlay')
    def randomPlay(self):
        # 범위는 페이지의 현재 결과다. 조건이 없으면 현재 결과가 곧 영상 전체다.
        # 폴더 카드를 보이는 폴더 안에서는 "이 폴더"(하위 폴더의 영상까지)다. 화면에 폴더 카드만 있어도 고를 영상이 있다.
        def scope():
            video_ids, name = self.page.random_play_list()
            return {'video_ids': video_ids, 'source_name': name}
        return self.random_play(scope)

    @LIBRARY.slot('randomPlayAll')
    def randomPlayAll(self):
        # 검색 조건과 상관없이 영상 전체에서 고른다. 무작위 재생 키·트레이와 같은 범위와 재생 목록이다.
        return self.random_play(lambda: {}, action='play_all')

    @LIBRARY.slot('randomTagCandidates')
    def randomTagCandidates(self):
        # 태그 고르기 창이 열릴 때 한 번 받아 후보 수(합집합 크기)를 화면에서 센다.
        # 페이지가 가진 스냅숏으로 계산해 DB를 다시 읽지 않는다.
        if self.page.snapshot is None:
            return encode({'tags': []})
        try:
            return encode({'tags': tag_candidates_data(self.page.core.random_tag_candidates(self.page.snapshot))})
        except (ValueError, OSError) as error:
            return encode({'error': str(error)})

    @LIBRARY.slot('randomPlayTags')
    def randomPlayTags(self, tag_ids):
        # 고른 태그 중 하나라도 붙은 영상(OR)에서 고른다. 후보는 코어가 최신 DB로 다시 정한다.
        def scope():
            ids = json.loads(tag_ids)
            if not isinstance(ids, list) or not all(type(tag_id) is int for tag_id in ids):
                raise ValueError('태그 목록이 올바르지 않습니다.')
            return {'tag_ids': ids}
        return self.random_play(scope)

    def random_play(self, scope, action='play'):
        # 재생은 상태를 바꾸지 않는 작업이라 검사 중에도 막지 않는다.
        if self.busy:
            return encode({'error': '진행 중인 작업이 끝난 뒤 다시 시도하세요.'})
        try:
            from .random_continuous_play import RandomPlayScope
            selected_scope = scope()
            source_name = selected_scope.pop('source_name', '현재 결과')
            video_id = self.page.core.pick_random_video(**selected_scope)
            if 'tag_ids' in selected_scope:
                random_scope = RandomPlayScope("tags", tag_ids=tuple(selected_scope['tag_ids']))
            elif 'video_ids' in selected_scope:
                random_scope = RandomPlayScope("list", video_ids=tuple(selected_scope['video_ids']))
            else:
                random_scope = RandomPlayScope()
        except (ValueError, OSError) as error:
            return encode({'error': str(error)})
        if video_id is None:
            return encode({'videoId': None, 'message': NO_CANDIDATE_MESSAGE})
        self.busy = True
        self.page.selected_id = video_id
        QTimer.singleShot(0, lambda: self.perform(action, video_id, random_scope=random_scope, source_name=source_name))
        return encode({'videoId': video_id})

    @LIBRARY.slot('highlights')
    def highlights(self, video_id):
        try:
            if video_id not in self.page.video_ids:
                raise ValueError('현재 라이브러리에 없는 영상입니다.')
            return encode(highlights_data(self.page.core, video_id))
        except (ValueError, OSError) as error:
            return encode({'error': str(error)})

    @LIBRARY.slot('playHighlight')
    def playHighlight(self, video_id, highlight_id):
        return self.queue_highlight(video_id, highlight_id, edit=False)

    @LIBRARY.slot('editHighlight')
    def editHighlight(self, video_id, highlight_id):
        return self.queue_highlight(video_id, highlight_id, edit=True)

    def require_highlight(self, video_id, highlight_id):
        if video_id not in self.page.video_ids:
            raise ValueError('현재 라이브러리에 없는 영상입니다.')
        highlight = next((h for h in self.page.core.highlights(video_id) if h.id == highlight_id), None)
        if highlight is None:
            raise ValueError('현재 영상에 없는 하이라이트입니다.')
        return highlight

    def queue_highlight(self, video_id, highlight_id, *, edit):
        try:
            self.require_highlight(video_id, highlight_id)
            if self.busy:
                raise ValueError('진행 중인 작업이 끝난 뒤 다시 시도하세요.')
        except (ValueError, OSError) as error:
            return encode({'error': str(error)})
        self.busy = True
        QTimer.singleShot(0, lambda: self.perform_highlight(video_id, highlight_id, edit=edit))
        return encode({'ok': True})

    def perform_highlight(self, video_id, highlight_id, *, edit):
        page = self.page
        try:
            highlight = self.require_highlight(video_id, highlight_id)
            page.selected_id = video_id
            if edit:
                from .web_dialogs_entries import HighlightEditor
                HighlightEditor(page.core, highlight, page.core.video(video_id).duration, page).exec()
                page.refresh_details(video_id)
            else:
                page.window.set_playback_list(page.visible_video_ids(), "현재 결과")
                page.window.play_video(video_id, start=highlight.start)
        except (ValueError, OSError, RuntimeError) as error:
            self.libraryError.emit(str(error))
        finally:
            self.busy = False
            if not edit and page.is_active():
                page.focus_content()

    def perform(self, action, video_id, *, random_scope=None, source_name='현재 결과'):
        page = self.page
        try:
            page.selected_id = video_id
            if action == 'play':
                if random_scope is None:
                    page.window.play(video_id)
                else:
                    page.window.play(video_id, random_scope=random_scope, source_name=source_name)
            elif action == 'play_all':
                page.window.play_random_video(video_id)
            else:
                callbacks = {
                    'tags': page.edit_video_tags, 'subtitles': page.request_subtitles,
                    'review': page.show_review, 'series': page.show_series,
                    'rename': page.library_controls.rename,
                    'reconnect': page.library_controls.reconnect,
                    'exclude': page.library_controls.exclude,
                    'scenes': page.library_controls.index_scenes,
                }
                callbacks[action]()
                page.refresh_details(video_id)
        except (ValueError, OSError, RuntimeError) as error:
            self.libraryError.emit(str(error))
        finally:
            self.busy = False
            if page.is_active():
                page.focus_content()

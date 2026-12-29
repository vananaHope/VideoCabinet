"""라이브러리 데이터·작업 컨트롤러. 웹 뷰의 소유와 탐색은 셸에 맡긴다."""

from dataclasses import dataclass

from PySide6.QtCore import Signal

from .library_controls import LibraryControls
from .library_operations import LibraryOperations
from .library_views import filter_chips, folder_trail, nearest_folder
from .suggestion_banner import SuggestionBanner
from .web_json import encode
from .web_library_bridge import LibraryBridge
from .web_library_data import (
    LibraryEntryData,
    key_bindings_data,
    snapshot_data,
    tag_usage_data,
)
from .web_page import WebPageController

# 한 번에 담는 카드 수(#267). 큰 창의 작은 카드로 보이는 줄과 위아래 여유 줄까지 덮는다.
# 스냅숏은 결과의 첫 화면을, 밀어 보내는 갱신은 바뀐 카드를 결과 앞쪽부터 이만큼만 담는다. 나머지는 웹이 화면을 그린 뒤 나눠 받는다.
SCREEN_VIDEOS = 60


@dataclass(frozen=True)
class CurrentFolder:
    """라이브러리에서 고른 폴더. video_ids는 하위 폴더까지 합친 영상이다."""
    name: str
    video_ids: set[int]


class WebLibraryPage(LibraryOperations, WebPageController):
    tab = 'library'
    default_focus = 'grid'
    scan_state_changed = Signal(bool)
    scan_message = Signal(object)
    refreshed = Signal()
    # 중복 정리의 결과(CleanupReport)
    cleaned = Signal(object)

    def __init__(self, host):
        super().__init__(host)
        window = self.window
        self.worker = None
        self.cleaning = False
        self.snapshot = None
        self.cards = []
        self.card_index = {}
        self.video_ids = set()
        # 웹에 아직 알리지 않은 바뀐 카드. 다음 전체 상태가 담거나 다시 받으라고 알린다.
        self.unsent = set()
        self.visible_ids = []
        # 격자에서 영상 앞에 놓이는 폴더 카드(고른 폴더의 하위 폴더).
        self.folder_cards = []
        self.folder_resumes = []
        # 고른 것은 영상 하나(selected_id)이거나 폴더 카드 하나(selected_folder)다. 둘 다 없을 수는 있어도 둘 다 있지는 않다.
        self._selected_id = None
        self.selected_folder = None
        # 코어가 바꾼 선택을 웹이 아직 받지 않았다. 다음 전체 상태는 웹의 이전 선택을 보존하지 않는다.
        self.selection_moved = False
        # 목록 데이터를 마지막으로 다시 만든 때의 호스트 변경 번호. 숨어 있던 동안 이미 만든 목록은 다시 만들지 않는다.
        self.built_change = None
        self.options = self.core.library_view_options()
        self.index = None
        self.tags = []
        self.pending_thumbnails = set()
        self.library_controls = LibraryControls(window)
        self.bridge = LibraryBridge(self)
        self.focus_requested = self.bridge.libraryFocusRequested
        self.suggestion_banner = SuggestionBanner(self)
        host.register_page(self)
        window.subtitles.video_changed.connect(self.refresh_subtitle_details)
        window.translations.video_changed.connect(self.refresh_subtitle_details)

    @property
    def selected_id(self):
        return self._selected_id

    @selected_id.setter
    def selected_id(self, video_id):
        # 영상을 고르면(재생·작업·웹의 선택) 폴더 카드 선택은 풀린다.
        self._selected_id = video_id
        self.selected_folder = None

    def select_folder(self, folder_id):
        self._selected_id = None
        self.selected_folder = folder_id

    def payload(self, *, preserve_selection=False, changed=None):
        """changed가 없으면 결과 첫 화면의 카드를, 있으면 그중 바뀐 카드를 담는다. 담지 못한 바뀐 카드는 staleIds로 알린다."""
        if changed is None:
            ids = dict.fromkeys([*self.visible_ids[:SCREEN_VIDEOS], self.selected_id])
            videos, stale = [self.card_index[vid] for vid in ids if vid in self.card_index], []
        else:
            videos, stale = self.changed_videos(changed)
        return dict(videos=videos, staleIds=stale, videoCount=len(self.cards), tags=self.tags, scanning=self.worker is not None,
                    folders=self.index.folders if self.index else [], keyBindings=key_bindings_data(self.core.key_bindings()),
                    suggestion=self.suggestion_banner.data(), preserveSelection=preserve_selection, **self.view_payload())

    def changed_videos(self, changed):
        # 선택한 카드와 결과 앞쪽의 카드가 먼저다. 결과 밖의 카드는 뒤로 간다.
        order = {vid: index for index, vid in enumerate(self.visible_ids)}
        ids = sorted((vid for vid in changed if vid in self.card_index),
                     key=lambda vid: (vid != self.selected_id, order.get(vid, len(order)), vid))
        return [self.card_index[vid] for vid in ids[:SCREEN_VIDEOS]], ids[SCREEN_VIDEOS:]

    def snapshot_payload(self):
        """새로 읽은 웹이 처음 받는 전체 상태. 그 뒤의 카드는 웹이 지금 상태로 받으므로 알리지 않은 변경을 비운다."""
        self.unsent.clear()
        return self.payload()

    def entry_data(self):
        """웹이 처음 그릴 때 쓰는 저장된 보기 조건(#267). 첫 데이터 전의 자리 표시가 같은 카드 크기·칩·폴더 패널로 그려진다."""
        names = ({t['id']: t['name'] for t in self.tags} if self.index
                 else {usage.tag.id: usage.tag.name for usage in self.core.tag_usage()})
        return LibraryEntryData(options=self.options, chips=filter_chips(self.options, names),
                                trail=folder_trail(self.options['folder'], self.core.watched_folders()))

    def view_payload(self):
        return {
            'visibleIds': self.visible_ids,
            'folderCards': self.folder_cards,
            'folderResumes': self.folder_resumes,
            'selectedId': self.selected_id,
            'selectedFolder': self.selected_folder,
            'options': self.options,
            'chips': filter_chips(self.options, {t['id']: t['name'] for t in self.tags}),
        }

    def current_folder(self) -> CurrentFolder | None:
        """고른 폴더. "영상 전체"면 None이다."""
        folder = next((node for node in self.index.folders if node['id'] == self.options['folder']), None) if self.index else None
        return CurrentFolder(folder['name'], self.index.members[folder['id']]) if folder else None

    def set_view(self, options):
        previous = self.options['folder']
        self.options = self.core.save_library_view_options(options)
        self.apply_filters()
        # 다른 폴더로 옮기면 맨 위에서 시작하도록 첫 카드를 고른다. 상위 폴더로 올라갔으면 방금 있던 폴더 쪽의 폴더 카드를 고른다.
        # 웹이 뒤로·앞으로에서 기록해 둔 카드를 되살릴 때는 그 뒤에 따로 고른다.
        if previous != self.options['folder']:
            came_from = self.child_toward(self.options['folder'], previous)
            if came_from in {card['id'] for card in self.folder_cards}:
                self.select_folder(came_from)
            else:
                self.select_first()

    def child_toward(self, folder, descendant):
        """folder 바로 아래 폴더 가운데 descendant로 가는 길에 있는 것. descendant가 folder 아래가 아니면 None이다."""
        parents = {node['id']: node['parent'] for node in self.index.folders} if self.index else {}
        while descendant in parents:
            if parents[descendant] == folder:
                return descendant
            descendant = parents[descendant]
        return None

    def select_first(self):
        """격자의 첫 카드를 고른다. 폴더 카드가 영상보다 앞이다."""
        if self.folder_cards:
            self.select_folder(self.folder_cards[0]['id'])
        else:
            self.selected_id = next(iter(self.visible_ids), None)

    # 이전 공개 filter 슬롯도 동일한 코어 판정으로 통한다.
    @property
    def query(self):
        return self.options['query']

    @query.setter
    def query(self, value):
        self.options['query'] = value

    @property
    def tag_id(self):
        return next(iter(self.options['tags']), None)

    @tag_id.setter
    def tag_id(self, value):
        self.options['tags'] = [value] if value is not None else []

    def refresh(self, *, focus=False, preserve_selection=False):
        # 라이브러리를 다시 읽는 변경(검사·태그·제목·제외 등)은 다른 탭이 보이는 내용도 바꾼다.
        self.host.content_changed()
        self.rebuild()
        self.publish_library(preserve_selection=preserve_selection)
        self.refreshed.emit()
        if focus and self.is_active():
            self.request_focus('grid')

    def reshown(self):
        # 숨어 있던 동안 바뀐 것이 있을 때만 보낸다. 그 변경으로 이미 다시 만든 목록이면 다시 만들지 않는다.
        # 사용자가 하지 않은 갱신이므로 웹의 선택과 보던 자리를 지킨다(코어가 바꾼 선택은 예외).
        if self.outdated:
            if self.built_change != self.host.change:
                self.rebuild()
            self.publish_library(preserve_selection=True)

    def rebuild(self):
        self.snapshot = self.core.library_snapshot()
        self.index = self.core.library_view_index(self.snapshot)
        previous = self.card_index
        self.cards = snapshot_data(self.snapshot, self.index.original)
        self.card_index = {card['id']: card for card in self.cards}
        self.video_ids = set(self.card_index)
        self.unsent.update(vid for vid, card in self.card_index.items() if previous.get(vid) != card)
        self.tags = tag_usage_data(self.core.tag_usage())
        self.options['tags'] = [tid for tid in self.options['tags'] if tid in {t['id'] for t in self.tags}]
        if self.options['folder'] and self.options['folder'] not in self.index.members:
            # 고른 폴더가 사라지면 영상 전체가 아니라 남아 있는 가장 가까운 상위 폴더로 간다.
            # 옮긴 자리를 저장해, 다음 실행의 첫 화면이 사라진 폴더의 위치를 잠깐 보였다가 바뀌지 않게 한다.
            self.options = self.core.save_library_view_options(
                {**self.options, 'folder': nearest_folder(self.options['folder'], self.index.members)})
        self.apply_filters()
        self.built_change = self.host.change

    def publish_library(self, *, preserve_selection=False):
        preserve = preserve_selection and not self.selection_moved
        if self.publish(self.bridge.libraryChanged, self.payload(preserve_selection=preserve, changed=self.unsent)):
            self.selection_moved = False
            self.unsent.clear()

    def move_selection(self, video_id):
        """코어가 웹 모르게 바꾼 선택(무작위 연속 재생의 마지막 영상 등). 보이면 지금, 숨었으면 다시 보일 때 알린다."""
        self.selected_id = video_id
        # 그 영상이 지금 폴더에 바로 들어 있지 않으면("이 폴더에서" 무작위 재생) 그 영상이 든 폴더 카드를 고른다.
        if video_id not in self.visible_ids and (holder := self.holding_card(video_id)) is not None:
            self.select_folder(holder)
        self.selection_moved = True
        self.publish_library()

    def apply_filters(self):
        self.visible_ids, self.folder_cards = self.core.library_view(self.options, index=self.index) if self.index else ([], [])
        self.folder_resumes = self.core.library_folder_resumes(self.options, index=self.index) if self.index else []
        if self.selected_folder is not None:
            if any(card['id'] == self.selected_folder for card in self.folder_cards):
                return
        elif self.selected_id in self.visible_ids:
            return
        # 고른 영상이 지금 폴더에 바로 들어 있지 않으면(재생하고 돌아왔거나 "하위 폴더 포함"을 껐을 때) 그 영상이 든 하위 폴더의 카드를 고른다.
        holder = self.holding_card(self.selected_id) if self.selected_folder is None else None
        if holder is not None:
            self.select_folder(holder)
        else:
            self.select_first()

    def holding_card(self, video_id):
        """그 영상이 (하위 어디에든) 든 폴더 카드의 폴더 ID. 없으면 None이다."""
        return next((card['id'] for card in self.folder_cards if video_id in self.index.members[card['id']]), None)

    def select_folder_card(self, folder_id):
        """그 폴더가 지금 격자의 폴더 카드면 그 카드를 고르고 그 ID를 돌려준다. 아니면 고른 카드를 그대로 두고 None을 돌려준다."""
        if not any(card['id'] == folder_id for card in self.folder_cards):
            return None
        self.select_folder(folder_id)
        return folder_id

    def reject_stale_folder_resume(self, folder_id, shown_video_id, shown_kind):
        """화면이 그 폴더에 보여 준 대상(영상과 종류)이 지금 대상이 아니면 ValueError를 낸다."""
        current = next((resume for resume in self.folder_resumes if resume['folder'] == folder_id), None)
        if current is None:
            raise ValueError('이 폴더에는 이어 볼 영상이 없습니다.')
        if (current['video'], current['kind']) != (shown_video_id, shown_kind):
            raise ValueError('이 폴더에서 볼 영상이 달라졌습니다. 바뀐 화면에서 다시 눌러 주세요.')

    def resume_folder(self, folder_id, shown_video_id, shown_kind):
        """화면이 그 폴더에 보여 준 대상을 재생한다. 지금 대상이 아니면 재생하지 않고 ValueError를 낸다."""
        self.reject_stale_folder_resume(folder_id, shown_video_id, shown_kind)
        name = next(node['name'] for node in self.index.folders if node['id'] == folder_id)
        self.window.set_playback_list(tuple(self.core.library_folder_scope({**self.options, 'folder': folder_id}, index=self.index)), name)
        self.window.play_video(shown_video_id)

    def return_from_playback(self):
        self.refresh(focus=True)

    def refresh_subtitle_details(self, video_id):
        # 완료 알림은 전송 중 사용자가 바꾼 선택을 되돌리지 않는다.
        # 전경 작업·재생 복귀의 명시적인 선택 변경과 구별한다.
        self.refresh_details(video_id, preserve_selection=True)

    def refresh_details(self, changed_video_id=None, *, preserve_selection=False):
        # 자막·번역·하이라이트 변경은 현재 조건의 결과에도 즉시 반영한다.
        if changed_video_id is not None and self.snapshot is not None:
            self.changed_here()
            self.index = self.core.library_view_index(self.snapshot)
            self.apply_filters()
            for card in self.cards:
                subtitled = card['id'] in self.index.original
                if card['hasSubtitles'] != subtitled:
                    card['hasSubtitles'] = subtitled
                    self.unsent.add(card['id'])
            self.publish_library(preserve_selection=preserve_selection)
        if self.selected_id is not None and (changed_video_id is None or changed_video_id == self.selected_id):
            self.bridge.libraryDetailsChanged.emit(self.selected_id)
        self.flush_thumbnails()

    def changed_here(self):
        """이 탭이 가진 목록을 그 자리에서 고쳐 반영하는 변경. 다른 탭만 다시 보일 때 갱신한다."""
        built = self.built_change == self.host.change
        self.host.content_changed(self)
        if built:
            self.built_change = self.host.change

    def refresh_key_bindings(self):
        # 키 배치를 저장하면 영상 목록을 다시 보내지 않고 키 표시만 바꾼다.
        self.bridge.libraryKeyBindingsChanged.emit(encode(key_bindings_data(self.core.key_bindings())))

    def refresh_thumbnails(self, video_ids):
        # 다른 탭의 카드 썸네일도 바뀐다. 이 탭은 아래 썸네일 신호로 따로 받는다.
        self.changed_here()
        for card in self.cards:
            if card['id'] in video_ids:
                card['thumbnail'] = f"mvm-thumb://video/{card['id']}?v=640"
        self.pending_thumbnails.update(video_ids)
        self.flush_thumbnails()

    def flush_thumbnails(self):
        if self.is_active() and self.pending_thumbnails:
            self.bridge.thumbnailsChanged.emit(encode(sorted(self.pending_thumbnails)))
            self.pending_thumbnails.clear()

    def activated(self):
        self.flush_thumbnails()

    def selection_changed(self):
        self.publish_library()

    def selected_video_id(self):
        # 폴더 카드를 골랐으면 고른 영상은 없다. 영상에 하는 작업(재생·태그·자막 등)은 아무것도 하지 않는다.
        return self.selected_id

    def visible_video_ids(self):
        return tuple(self.visible_ids)

    def random_play_list(self):
        """무작위 재생의 첫 범위와 그 이름. 폴더 카드를 보이는 폴더 안에서는 "이 폴더"(하위 폴더까지 합친 영상 중 조건에 맞는 것,
        지금 정렬 순서)이고, 그 밖에는 "현재 결과"(격자에 보이는 영상)다."""
        if self.index and self.index.shows_folder_cards(self.options):
            return tuple(self.core.library_folder_scope(self.options, index=self.index)), '이 폴더'
        return self.visible_video_ids(), '현재 결과'

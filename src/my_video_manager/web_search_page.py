"""검색 상태는 컨트롤러에 보존하고 색인 준비만 기존 작업자에 맡긴다.

장면 결과는 글자 결과 뒤에 따로 붙인다. 장면 색인 진행과 검색어 모델 준비는 보이는 동안 1초마다 확인한다.
"""
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, QTimer

from .scene_index import SCENE_PLAY_LEAD
from .search_preparation import SearchPreparation
from .search import SEARCH_LIMIT
from .web_search_contract import SEARCH
from .web_json import encode
from .web_page import WebPageController
from .web_search_data import result_data, scene_status_data


class SearchBridge(QObject):
    changed = SEARCH.signal('changed')
    focusRequested = SEARCH.signal('focusRequested')
    error = SEARCH.signal('error')

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.busy = False

    @SEARCH.slot('ready')
    def ready(self):
        self.page.frontend_ready()
        return encode({'ok': True})

    @SEARCH.slot('snapshot')
    def snapshot(self):
        return self.page.stamp(self.page.payload())

    @SEARCH.slot('find')
    def find(self, query):
        self.page.query = query
        self.page.results = []
        self.page.selected_index = -1
        self.page.dirty = True
        self.page.refresh()
        return encode({'ok': True})

    @SEARCH.slot('select')
    def select(self, index):
        if not 0 <= index < len(self.page.results):
            return encode({'error': '현재 목록에 없는 검색 결과입니다.'})
        self.page.selected_index = index
        return encode({'ok': True})

    @SEARCH.slot('stopScenes')
    def stopScenes(self):
        self.page.core.stop_scene_index()
        self.page.poll_scenes()
        return encode({'ok': True})

    @SEARCH.slot('play')
    def play(self, index):
        if self.busy or not 0 <= index < len(self.page.results):
            return encode({'error': '현재 목록에 없는 검색 결과입니다.'})
        result = self.page.results[index]
        if result.missing:
            return encode({'error': '파일 없음: 영상의 위치를 다시 연결한 뒤 재생하세요.'})
        self.page.selected_index = index
        self.busy = True
        QTimer.singleShot(0, lambda: self.perform_play(result))
        return encode({'ok': True})

    def perform_play(self, result):
        try:
            self.page.window.set_playback_list(tuple(dict.fromkeys(r.video_id for r in self.page.results)), "검색 결과")
            # 장면은 간격마다 한 장이라 실제 장면이 조금 앞에서 시작할 수 있다. 그만큼 앞에서 튼다.
            start = max(0.0, result.start - SCENE_PLAY_LEAD) if result.source == 'scene' else result.start
            self.page.window.play_video(result.video_id, start=start)
        finally:
            self.busy = False


class WebSearchPage(WebPageController):
    tab = 'search'
    default_focus = 'search-content'

    def __init__(self, host):
        super().__init__(host)
        self.query, self.results, self.selected_index = '', [], -1
        self.state, self.error, self.truncated, self.dirty = 'empty', '', False, True
        self.preparation = SearchPreparation(self.core, self)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self.refresh)
        # 장면: 글자 결과 수(그 뒤는 장면 결과), 마지막으로 찾은 때의 색인 버전, 검색어 모델 준비 작업.
        self.text_count, self.scene_version, self.scene_indexed = 0, None, None
        self.scene_preparation, self.scene_error = None, ''
        # 마지막으로 화면에 보낸 장면 상태. 받기 진행처럼 색인 버전이 그대로인 변화도 이것과 비교해 보낸다.
        self.sent_scenes = None
        self.scene_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='scene-query')
        executor = self.scene_executor
        self.destroyed.connect(lambda: executor.shutdown(wait=False))
        self.scene_timer = QTimer(self)
        self.scene_timer.setInterval(1000)
        self.scene_timer.timeout.connect(self.poll_scenes)
        self.bridge = SearchBridge(self)
        self.focus_requested = self.bridge.focusRequested
        host.register_page(self)

    def payload(self):
        self.sent_scenes = self.scene_payload()
        return dict(query=self.query, results=[result_data(r, self.query) for r in self.results],
                    selectedIndex=self.selected_index, state=self.state,
                    truncated=self.truncated, error=self.error, limit=SEARCH_LIMIT,
                    scenes=self.sent_scenes)

    def scene_payload(self):
        if self.scene_indexed is None:
            self.scene_indexed = self.core.scene_indexed_video_count()
        preparing = self.scene_preparation is not None and not self.scene_preparation.done()
        return scene_status_data(self.core.scene_index_status(), self.scene_indexed, preparing=preparing,
                                 error=self.scene_error)

    def find_scenes(self):
        """장면 결과. 색인된 영상이 없으면 찾지 않고, 검색어 모델이 아직이면 뒤에서 연 뒤 다음 확인 때 찾는다."""
        # 새 버전을 적기 전에 영상 수를 비운다. 옛 수(예: 0)를 남기면 다음 확인도 버전이 같아 다시 세지 않는다.
        version = self.core.scene_index_version
        if version != self.scene_version:
            self.scene_indexed = None
        self.scene_version = version
        if not self.query.strip() or self.scene_error:
            return []
        if self.scene_indexed is None:
            self.scene_indexed = self.core.scene_indexed_video_count()
        if not self.scene_indexed:
            return []
        if not self.core.scene_search_ready:
            if self.scene_preparation is None:
                self.scene_preparation = self.scene_executor.submit(self.core.prepare_scene_search)
            return []
        return list(self.core.scene_search(self.query))

    def poll_scenes(self):
        """보이는 동안 1초마다: 색인 진행을 보내고, 새 장면이 저장됐거나 검색어 모델이 준비되면 장면 결과를 다시 찾는다."""
        if not self.is_active():
            self.scene_timer.stop()
            return
        preparation = self.scene_preparation
        if preparation is not None and preparation.done():
            self.scene_preparation = None
            try:
                preparation.result()
            except Exception as error:  # noqa: BLE001 - 장면 검색만 못 할 뿐 글자 검색은 그대로 쓴다.
                self.scene_error = f'장면 검색을 준비하지 못했습니다: {error}'
            self.scene_version = None
        version = self.core.scene_index_version
        if version != self.scene_version:
            self.scene_indexed = None
            if self.state in ('results', 'no-results'):
                self.update_scenes()
                return
            self.scene_version = version
        if self.scene_payload() != self.sent_scenes:
            self.publish(self.bridge.changed, self.payload())

    def update_scenes(self):
        """글자 결과는 두고 장면 결과만 다시 찾는다. 고르던 결과가 남아 있으면 그대로 고른다."""
        kept = self.results[self.selected_index] if 0 <= self.selected_index < len(self.results) else None
        try:
            scenes = self.find_scenes()
        except Exception as error:  # noqa: BLE001
            self.scene_error, scenes = f'장면을 찾지 못했습니다: {error}', []
        self.results = self.results[:self.text_count] + scenes
        self.select_kept(kept)
        self.state = 'results' if self.results else 'no-results' if self.query.strip() else 'empty'
        self.publish(self.bridge.changed, self.payload())

    def select_kept(self, kept):
        self.selected_index = next((i for i, result in enumerate(self.results) if kept is not None
                                    and (result.video_id, result.source, result.start) == (kept.video_id, kept.source, kept.start)),
                                   0 if self.results else -1)

    def refresh(self):
        # 검색어가 바뀌었거나, 숨어 있던 동안 제목·태그·자막처럼 찾는 내용이 바뀌었을 때만 다시 찾는다(#265).
        if not self.dirty and not self.outdated:
            return
        # 같은 검색어를 다시 찾으면 고르던 결과를 지킨다. 검색어가 바뀌면 첫 결과부터다.
        kept = None if self.dirty or not 0 <= self.selected_index < len(self.results) else self.results[self.selected_index]
        self.timer.stop()
        self.truncated, self.error = False, ''
        try:
            if not self.preparation.ready():
                self.state = 'preparing'
                if self.is_active():
                    self.timer.start()
            else:
                response = self.core.search(self.query)
                self.text_count, self.truncated = len(response.results), response.truncated
                try:
                    scenes = self.find_scenes()
                except Exception as error:  # noqa: BLE001 - 장면 검색이 실패해도 글자 결과는 보인다.
                    self.scene_error, scenes = f'장면을 찾지 못했습니다: {error}', []
                self.results = list(response.results) + scenes
                self.select_kept(kept)
                self.state = 'results' if self.results else 'no-results' if self.query.strip() else 'empty'
                self.dirty = False
        except Exception as error:
            self.error, self.state = str(error), 'error'
        self.publish(self.bridge.changed, self.payload())
        if self.state in ('preparing', 'error'):
            # 준비 중이거나 실패한 검색은 다시 보일 때 다시 시도한다.
            self.synced_change = None

    def activated(self):
        self.scene_indexed, self.scene_error = None, ''
        self.scene_timer.start()

    def deactivated(self):
        self.timer.stop()
        self.scene_timer.stop()

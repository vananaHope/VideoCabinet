"""검색 상태는 컨트롤러에 보존하고 색인 준비만 기존 작업자에 맡긴다."""
from dataclasses import replace

from PySide6.QtCore import QObject, QTimer

from .scene_index import SCENE_PLAY_LEAD, SceneIndexStatus
from .search_preparation import SearchPreparation
from .search import SEARCH_LIMIT, SceneSearch
from .web_search_contract import SEARCH
from .web_json import encode
from .web_page import WebPageController
from .web_search_data import result_data, result_key, scene_status_data

UNKNOWN_RESULT = '현재 목록에 없는 검색 결과입니다.'
CHANGED_RESULTS = '검색 결과가 바뀌었습니다. 다시 선택해 주세요.'
SCENE_WAIT_MS = 50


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
        self.page.text_results, self.page.scene_results = [], []
        self.page.compose()
        self.page.dirty = True
        self.page.refresh()
        return encode({'ok': True})

    def listed(self, index, key):
        results = self.page.results
        return 0 <= index < len(results) and result_key(results[index]) == key

    @SEARCH.slot('select')
    def select(self, index, token, key):
        if token != self.page.results_token:
            return encode({'stale': True})
        if not self.listed(index, key):
            return encode({'error': UNKNOWN_RESULT})
        self.page.selected_index = index
        return encode({'ok': True})

    @SEARCH.slot('stopScenes')
    def stopScenes(self):
        self.page.core.stop_scene_index()
        self.page.poll_scenes()
        return encode({'ok': True})

    @SEARCH.slot('play')
    def play(self, index, token, key):
        if token != self.page.results_token:
            return encode({'error': CHANGED_RESULTS})
        if self.busy or not self.listed(index, key):
            return encode({'error': UNKNOWN_RESULT})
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
        self.query, self.selected_index = '', -1
        self.state, self.error, self.truncated, self.dirty = 'empty', '', False, True
        self.text_results, self.scene_results = [], []
        self.results, self.sent_result_keys, self.results_token = [], (), 0
        self.preparation = SearchPreparation(self.core, self)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self.refresh)
        self.scene, self.scene_status = SceneSearch(), SceneIndexStatus()
        self.scene_request_error, self.scene_read_error = '', ''
        self.shell_change_at_the_reread_of_this_showing = None
        self.sent_scenes, self.sent_scene_results = None, None
        self.scene_timer = QTimer(self)
        self.scene_timer.setInterval(1000)
        self.scene_timer.timeout.connect(self.poll_scenes)
        self.scene_wait = QTimer(self)
        self.scene_wait.setSingleShot(True)
        self.scene_wait.setInterval(SCENE_WAIT_MS)
        self.scene_wait.timeout.connect(self.sync_scenes)
        self.bridge = SearchBridge(self)
        self.focus_requested = self.bridge.focusRequested
        host.register_page(self)

    def payload(self):
        self.renew_token_if_the_sent_list_changes()
        return dict(query=self.query, results=[result_data(r, self.query) for r in self.results],
                    resultsToken=self.results_token, selectedIndex=self.selected_index, state=self.state,
                    truncated=self.truncated, error=self.error, limit=SEARCH_LIMIT,
                    scenes=self.scene_payload())

    def renew_token_if_the_sent_list_changes(self):
        keys = tuple(result_key(result) for result in self.results)
        if keys != self.sent_result_keys:
            self.sent_result_keys, self.results_token = keys, self.results_token + 1

    def send(self):
        data = self.payload()
        self.sent_scenes, self.sent_scene_results = data['scenes'], list(self.scene_results)
        self.publish(self.bridge.changed, data)

    def listing(self):
        return self.state in ('results', 'no-results')

    def scene_payload(self):
        answered = self.scene.query == self.query
        scene = self.scene if answered else replace(self.scene, results=(), truncated=False, error='')
        error = self.scene_request_error or self.scene_read_error or scene.error
        known_to_have_no_scenes = scene.model_ready is not None and scene.indexed == 0
        preparing = self.listing() and not answered and not error and not known_to_have_no_scenes
        return scene_status_data(self.scene_status, scene, preparing=preparing, error=error)

    def compose(self, kept=None):
        self.results = self.text_results + self.scene_results
        keys = tuple(result_key(result) for result in self.results)
        wanted = None if kept is None else result_key(kept)
        if not (0 <= self.selected_index < len(keys) and keys[self.selected_index] == wanted):
            self.selected_index = next((i for i, key in enumerate(keys) if key == wanted), 0 if keys else -1)

    def selected(self):
        return self.results[self.selected_index] if 0 <= self.selected_index < len(self.results) else None

    def scenes_reread_in_this_showing_at_the_current_shell_change(self):
        return self.shell_change_at_the_reread_of_this_showing == self.host.change

    def let_scenes_be_reread(self):
        self.shell_change_at_the_reread_of_this_showing = None

    def request_scenes(self, *, refresh=False):
        reread = refresh and not self.scenes_reread_in_this_showing_at_the_current_shell_change()
        try:
            self.core.request_scene_search(self.query, refresh=reread)
            self.scene_request_error = ''
            if reread:
                self.shell_change_at_the_reread_of_this_showing = self.host.change
        except Exception as error:
            self.scene_request_error = f'장면 상태를 읽지 못했습니다: {error}'

    def read_scenes(self):
        try:
            self.scene, self.scene_status = self.core.scene_search_state(), self.core.scene_index_status()
            self.scene_read_error = ''
            if self.scene.error and not self.scene.searching:
                self.let_scenes_be_reread()
        except Exception as error:
            self.scene, self.scene_status = SceneSearch(), SceneIndexStatus()
            self.scene_read_error = f'장면 상태를 읽지 못했습니다: {error}'

    def take_scenes(self):
        self.read_scenes()
        if not self.listing() or self.scene.query != self.query:
            return
        scenes = list(self.scene.results)
        if scenes != self.scene_results:
            kept = self.selected()
            self.scene_results = scenes
            self.compose(kept)
            self.state = 'results' if self.results else 'no-results'

    def sync_scenes(self):
        self.take_scenes()
        if self.scene_results != self.sent_scene_results or self.scene_payload() != self.sent_scenes:
            self.send()
        self.follow_scenes()

    def follow_scenes(self):
        if self.scene.searching and self.is_active():
            self.scene_wait.start()

    def poll_scenes(self):
        if not self.is_active():
            self.scene_timer.stop()
            return
        self.request_scenes()
        self.sync_scenes()

    def refresh(self):
        # 검색어가 바뀌었거나, 숨어 있던 동안 제목·태그·자막처럼 찾는 내용이 바뀌었을 때만 다시 찾는다(#265).
        if not self.dirty and not self.outdated:
            return
        # 같은 검색어를 다시 찾으면 고르던 결과를 지킨다. 검색어가 바뀌면 첫 결과부터다.
        kept = None if self.dirty else self.selected()
        self.timer.stop()
        self.truncated, self.error = False, ''
        try:
            if not self.preparation.ready():
                self.state = 'preparing'
                if self.is_active():
                    self.timer.start()
            else:
                response = self.core.search(self.query)
                self.text_results, self.truncated = list(response.results), response.truncated
                self.request_scenes(refresh=self.outdated or bool(self.scene.error))
                self.read_scenes()
                self.scene_results = list(self.scene.results) if self.scene.query == self.query else []
                self.compose(kept)
                self.state = 'results' if self.results else 'no-results' if self.query.strip() else 'empty'
                self.dirty = False
        except Exception as error:
            self.error, self.state = str(error), 'error'
        self.send()
        self.follow_scenes()
        if self.state in ('preparing', 'error'):
            # 준비 중이거나 실패한 검색은 다시 보일 때 다시 시도한다.
            self.synced_change = None

    def activated(self):
        self.request_scenes(refresh=True)
        self.scene_timer.start()
        self.scene_wait.start()

    def deactivated(self):
        self.let_scenes_be_reread()
        self.timer.stop()
        self.scene_timer.stop()
        self.scene_wait.stop()

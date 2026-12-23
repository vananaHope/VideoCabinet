"""검색 상태는 컨트롤러에 보존하고 색인 준비만 기존 작업자에 맡긴다.

장면 결과는 글자 결과 뒤에 따로 붙인다. 장면은 코어의 뒤 작업자가 찾고, 이 화면은 코어가 기억해 둔 상태만 읽는다.
화면 스레드에서는 장면 DB·모델 파일·검색어 모델을 건드리지 않는다. 보이는 동안 1초마다 색인 진행을 확인하고,
장면을 찾는 동안에는 더 자주 확인한다.
"""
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
            # 화면이 본 목록이 그 사이 바뀌었다. 새 목록이 고른 결과와 함께 이미 가고 있으므로 옛 순번은 버린다.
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
            # 옛 순번은 지금 목록에서 다른 영상·시각일 수 있다. 틀지 않고 다시 고르게 한다.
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
        # 결과 목록은 글자 결과 뒤에 장면 결과다. 토큰은 목록(결과 키의 차례)이 바뀔 때만 오른다.
        self.text_results, self.scene_results = [], []
        self.results, self.result_keys, self.results_token = [], (), 0
        self.preparation = SearchPreparation(self.core, self)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self.refresh)
        # 코어에서 마지막으로 읽은 장면 찾기 상태와 색인 진행. 요청하거나 읽지 못했으면 그 까닭.
        self.scene, self.scene_status = SceneSearch(), SceneIndexStatus()
        self.scene_request_error, self.scene_read_error = '', ''
        # 마지막으로 화면에 밀어 보낸 장면 상태. 받기 진행처럼 목록이 그대로인 변화도 이것과 비교해 보낸다.
        self.sent_scenes = None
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
        # 색인한 영상 수와 모델을 받았는지를 뒤에서 읽어 둔다. 색인 확인 창도 이 상태를 쓴다.
        self.request_scenes()

    def payload(self):
        return dict(query=self.query, results=[result_data(r, self.query) for r in self.results],
                    resultsToken=self.results_token, selectedIndex=self.selected_index, state=self.state,
                    truncated=self.truncated, error=self.error, limit=SEARCH_LIMIT,
                    scenes=self.scene_payload())

    def send(self):
        data = self.payload()
        self.sent_scenes = data['scenes']
        self.publish(self.bridge.changed, data)

    def listing(self):
        return self.state in ('results', 'no-results')

    def scene_payload(self):
        answered = self.scene.query == self.query
        # 앞 검색어의 잘림·오류를 새 검색어 아래에 보이지 않는다.
        scene = self.scene if answered else replace(self.scene, results=(), truncated=False, error='')
        error = self.scene_request_error or self.scene_read_error or scene.error
        # 색인한 영상이 없다고 이미 알면 장면 답을 기다린다고 하지 않는다. 답은 곧 빈 채로 온다.
        preparing = (self.listing() and not answered and not error
                     and (scene.model_ready is None or scene.indexed > 0))
        return scene_status_data(self.scene_status, scene, preparing=preparing, error=error)

    def compose(self, kept=None):
        """글자 결과 뒤에 장면 결과를 붙인다. kept가 남아 있으면 그대로 고르고, 없으면 첫 결과다."""
        self.results = self.text_results + self.scene_results
        keys = tuple(result_key(result) for result in self.results)
        if keys != self.result_keys:
            self.result_keys, self.results_token = keys, self.results_token + 1
        wanted = None if kept is None else result_key(kept)
        if not (0 <= self.selected_index < len(keys) and keys[self.selected_index] == wanted):
            self.selected_index = next((i for i, key in enumerate(keys) if key == wanted), 0 if keys else -1)

    def selected(self):
        return self.results[self.selected_index] if 0 <= self.selected_index < len(self.results) else None

    def request_scenes(self, *, refresh=False):
        """지금 검색어의 장면을 코어의 뒤 작업자가 찾게 한다. 바로 돌아오고, 같은 답이 이미 있으면 아무 일도 없다."""
        try:
            self.core.request_scene_search(self.query, refresh=refresh)
            self.scene_request_error = ''
        except Exception as error:  # noqa: BLE001 - 장면 쪽이 실패해도 글자 검색은 그대로 쓴다.
            self.scene_request_error = f'장면 상태를 읽지 못했습니다: {error}'

    def read_scenes(self):
        try:
            self.scene, self.scene_status = self.core.scene_search_state(), self.core.scene_index_status()
            self.scene_read_error = ''
        except Exception as error:  # noqa: BLE001 - 장면 쪽이 실패해도 글자 검색은 그대로 쓴다.
            self.scene, self.scene_status = SceneSearch(), SceneIndexStatus()
            self.scene_read_error = f'장면 상태를 읽지 못했습니다: {error}'

    def take_scenes(self):
        """코어가 기억해 둔 장면 상태를 읽고, 지금 검색어의 답이면 글자 결과는 둔 채 장면 결과만 바꾼다."""
        self.read_scenes()
        if not self.listing() or self.scene.query != self.query:
            return
        scenes = list(self.scene.results)
        if [result_key(result) for result in scenes] != [result_key(result) for result in self.scene_results]:
            kept = self.selected()
            self.scene_results = scenes
            self.compose(kept)
            self.state = 'results' if self.results else 'no-results'
        else:
            # 목록은 그대로여도 제목·파일 없음 같은 내용은 새 답의 것을 쓴다.
            self.scene_results = scenes
            self.results = self.text_results + self.scene_results

    def sync_scenes(self):
        """장면 찾기와 색인 진행을 읽어 바뀐 것만 화면에 보낸다. 장면을 찾는 동안에는 곧 다시 본다."""
        token = self.results_token
        self.take_scenes()
        if token != self.results_token or self.scene_payload() != self.sent_scenes:
            self.send()
        self.follow_scenes()

    def follow_scenes(self):
        if self.scene.searching and self.is_active():
            self.scene_wait.start()

    def poll_scenes(self):
        """보이는 동안 1초마다: 새 장면이 저장됐으면 다시 찾게 하고, 색인 진행과 그사이 끝난 장면 찾기를 보낸다."""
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
                # 장면은 뒤에서 찾는다. 이 검색어의 답이 이미 있으면 그대로 붙이고, 없으면 올 때까지 글자 결과만 보인다.
                # 숨어 있던 동안 라이브러리가 바뀌었거나 지난번에 실패했으면 답이 있어도 다시 찾는다.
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
        # 다시 보일 때 실패했던 장면 찾기를 다시 해 보고, 숨어 있던 동안 바뀐 라이브러리를 반영한다.
        self.request_scenes(refresh=True)
        self.scene_timer.start()
        self.scene_wait.start()

    def deactivated(self):
        self.timer.stop()
        self.scene_timer.stop()
        self.scene_wait.stop()

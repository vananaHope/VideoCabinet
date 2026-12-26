"""비슷한 영상 제안 창: 뒤에서 찾고, 고른 영상에만 태그를 붙인다. 계산은 화면 스레드에서 하지 않는다."""
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

from .similar_videos import SIMILAR_MIN_EXAMPLES
from .web_dialogs_data import SuggestionsData, suggested_video

SEARCHING = '비슷한 영상을 찾는 중…'
NOT_FOUND = '비슷한 영상을 찾지 못했습니다.'
RULE_NOTE = '일괄 태깅에서는 자동 자막이 자동 실행되지 않습니다.'


class _Search(QObject):
    """찾기 한 번. 화면 스레드에 살며 작업자의 진행·결과를 받아 창에 넘긴다. 창이 닫히거나 새로 찾으면 취소되고,
    그 뒤에 온 결과는 버린다. 부모(대화상자 층)가 소유해 작업자 스레드에서 지워지지 않는다."""
    progressed = Signal(int, int)
    completed = Signal(object, str)

    def __init__(self, parent, suggestions):
        super().__init__(parent)
        self.suggestions = suggestions
        self.stop = Event()
        self.progressed.connect(self._progressed)
        self.completed.connect(self._completed)

    @Slot(int, int)
    def _progressed(self, done, total):
        if not self.stop.is_set():
            self.suggestions.progressed(done, total)

    @Slot(object, str)
    def _completed(self, result, message):
        if not self.stop.is_set():
            self.suggestions.completed(result, message)
        self.deleteLater()


class _Calculation(QRunnable):
    def __init__(self, core, tag_id, search):
        super().__init__()
        self.core, self.tag_id, self.search = core, tag_id, search

    def run(self):
        search = self.search
        try:
            result = self.core.similar_videos(self.tag_id, progress=self.progress, cancelled=search.stop.is_set)
        except Exception as error:
            result, message = None, str(error) or type(error).__name__
        else:
            message = ''
        try:
            search.completed.emit(result, message)
        except RuntimeError:
            # 종료는 DB를 닫기 전에 이 계산이 끝나기를 기다린다(MainWindow.wait_for_database_workers).
            # 그 사이 받을 객체가 먼저 지워졌으면 결과를 버린다.
            pass

    def progress(self, done, total):
        try:
            self.search.progressed.emit(done, total)
        except RuntimeError:
            pass


class TagSuggestions:
    """한 태그의 비슷한 영상 제안 상태. result는 마지막으로 받은 SimilarVideos, handled는 그 결과에서 이 창이 이미 붙이거나 제안 거절한 영상이다."""

    def __init__(self, model, tag_id):
        self.model, self.core, self.tag_id = model, model.core, tag_id
        tag = next((t for t in self.core.tags() if t.id == tag_id), None)
        if tag is None:
            raise ValueError('태그가 바뀌었습니다. 모든 태그 관리를 다시 여세요.')
        self.name = tag.name
        self.rule = any(rule.tag_id == tag_id for rule in self.core.auto_subtitle_rules())
        self.result = None
        self.handled = frozenset()
        self.search = None
        self.progress = SEARCHING
        self.failure = ''
        self.start()

    def start(self):
        self.cancel()
        self.progress, self.failure = SEARCHING, ''
        self.search = _Search(self.model.owner, self)
        QThreadPool.globalInstance().start(_Calculation(self.core, self.tag_id, self.search))

    def cancel(self):
        if self.search is not None:
            self.search.stop.set()
            self.search = None

    def progressed(self, done, total):
        # 영상마다 불린다. 화면에는 대화상자 갱신 타이머가 보낸다.
        self.progress = f'처음 한 번 장면 요약을 만드는 중… {done}/{total}편'

    def completed(self, result, message):
        self.search = None
        if result is None:
            self.failure = f'비슷한 영상을 찾지 못했습니다: {message}'
        else:
            self.result, self.handled = result, frozenset()
        self.model.owner.publish()

    def shown(self):
        if self.result is None:
            return []
        return [video for video in self.result.candidates if video.video_id not in self.handled]

    def description(self):
        text = f'‘{self.name}’ 태그가 붙은 영상과 화면이 비슷한 영상입니다.'
        return text if self.result is None else f'{text} 장면 색인 완료된 {self.result.indexed}편 기준'

    def data(self) -> SuggestionsData:
        videos, result = self.shown(), self.result
        if result is None or videos:
            empty = ''
        elif result.examples < SIMILAR_MIN_EXAMPLES:
            empty = (f'장면 색인이 끝난 ‘{self.name}’ 영상이 {SIMILAR_MIN_EXAMPLES}편 이상 있어야 제안할 수 있습니다. '
                     f'지금은 {result.examples}편입니다. 라이브러리에서 영상을 우클릭해 ‘장면 색인 만들기’를 고르세요.')
        else:
            empty = NOT_FOUND
        return SuggestionsData(pending=self.search is not None, progress=self.progress,
                               videos=[suggested_video(video) for video in videos], empty=empty,
                               rule_note=RULE_NOTE if self.rule else '')

    def shown_by_id(self):
        return {str(video.video_id): video.video_id for video in self.shown()}

    def attach(self, members):
        """고른 영상에 태그를 붙인다. 브리지 경계라 지금 보인 후보만 받는다. 붙인 영상은 목록에서 바로 빼고,
        예시가 늘었으니 뒤에서 다시 찾는다(그동안 남은 목록은 그대로 보인다). 새로 붙은 영상은 잠시 되돌릴 수 있다."""
        shown = self.shown_by_id()
        if not isinstance(members, list) or not members or not all(isinstance(m, str) and m in shown for m in members):
            raise ValueError('지금 목록에 있는 영상을 하나 이상 고르세요.')
        chosen = {shown[m] for m in members}
        undo = self.model.owner.tag_undo
        undo.clear()
        attached = self.core.attach_tag_to_videos(self.tag_id, tuple(sorted(chosen)))
        self.handled |= chosen
        if attached:
            undo.offer(self.tag_id, attached)
        self.model.information = '' if attached else '고른 영상에 이미 태그가 붙어 있습니다.'
        self.start()

    def dismiss(self, member):
        """지금 보인 후보 하나를 제안 거절한다. 바로 빼고, 빈자리에 다음 후보가 들도록 뒤에서 다시 찾는다."""
        video_id = self.shown_by_id().get(member) if isinstance(member, str) else None
        if video_id is None:
            raise ValueError('지금 목록에 있는 영상만 거절할 수 있습니다.')
        self.core.dismiss_suggestion(self.tag_id, video_id)
        self.handled |= {video_id}
        self.model.information = ''
        self.start()

    def undone(self, batch):
        """일괄 부착을 되돌렸다. 뗀 영상을 다시 후보로 보이고, 예시가 줄었으니 뒤에서 다시 찾는다."""
        if batch.tag_id == self.tag_id:
            self.handled -= set(batch.video_ids)
            self.start()

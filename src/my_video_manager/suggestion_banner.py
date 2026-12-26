"""라이브러리의 비슷한 영상 제안 배너. 영상에 태그를 직접 붙인 뒤 한 번 알리고, 창을 열거나 닫으면 거둔다."""
from PySide6.QtCore import QObject

from .suggestion_search import SuggestionSearch
from .web_json import encode
from .web_library_data import SuggestionOfferData


class SuggestionBanner(QObject):
    """offer는 지금 보이는 제안(없으면 None), attached는 붙인 뒤 아직 찾아보지 않은 태그이고 나중에 붙인 것이 앞이다.

    태그 편집은 대화상자를 닫은 뒤 라이브러리를 새로 고친다. 그때 한 번만 찾으므로 한 창에서 태그를 여럿 붙여도 계산은 하나다.
    보이는 제안도 새로 고칠 때마다 다시 세어, 태그를 떼거나 지우거나 영상을 제외하면 편수가 바뀌거나 사라진다.
    """

    def __init__(self, page):
        super().__init__(page)
        self.page, self.core = page, page.core
        self.offer = None
        self.attached = []
        self.search = None
        page.refreshed.connect(self.check)

    def data(self) -> SuggestionOfferData | None:
        if self.offer is None:
            return None
        return SuggestionOfferData(tag=self.offer.tag.id, name=self.offer.tag.name, count=self.offer.count)

    def tag_attached(self, tag_id):
        self.cancel()
        self.attached = [tag_id, *(tag for tag in self.attached if tag != tag_id)]

    def tag_detached(self, tag_id):
        self.cancel()
        self.attached = [tag for tag in self.attached if tag != tag_id]

    def panel_opened(self, tag_id):
        """그 태그의 제안 창을 열었으니 배너로 알릴 것이 없다."""
        self.tag_detached(tag_id)
        if self.offer is not None and self.offer.tag.id == tag_id:
            self.show(None)

    def close(self, tag_id):
        if self.offer is None or self.offer.tag.id != tag_id:
            return
        self.core.close_suggestion_offer(self.offer)
        self.show(None)
        # 찾던 것은 닫기 전의 기록을 읽었을 수 있다.
        self.check()

    def check(self):
        self.cancel()
        tags = list(self.attached)
        if self.offer is not None and self.offer.tag.id not in tags:
            tags.append(self.offer.tag.id)
        if tags:
            self.search = SuggestionSearch(self, self, lambda progress, cancelled: self.core.suggestion_offer(tags, cancelled=cancelled))

    def cancel(self):
        if self.search is not None:
            self.search.cancel()
            self.search = None

    def progressed(self, done, total):
        """배너는 진행을 보이지 않는다."""

    def completed(self, offer, message):
        # 찾지 못한 까닭은 제안 창이 보인다. 시키지 않은 배너는 조용히 거둔다.
        self.search = None
        self.attached = []
        self.show(offer)

    def show(self, offer):
        self.offer = offer
        self.page.bridge.librarySuggestionChanged.emit(encode(self.data()))

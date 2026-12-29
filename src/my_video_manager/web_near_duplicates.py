from PySide6.QtCore import QObject

from .suggestion_search import SuggestionSearch
from .web_near_duplicates_data import near_duplicates_data


class NearDuplicateSearch(QObject):
    def __init__(self, page, bridge):
        super().__init__(page)
        self.page, self.bridge = page, bridge
        self.running = None
        self.library_change = None
        self.waiting = False

    def find(self, library_change):
        if self.running is None or self.library_change != library_change:
            self.library_change = library_change
            self.restart()

    def restart(self):
        self.stop()
        if self.page.is_active():
            self.running = SuggestionSearch(self, self, lambda progress, cancelled: self.page.core.near_duplicates(cancelled=cancelled))
            self.bridge.foldersNearDuplicatesSearching.emit(True)
        else:
            self.waiting = True

    def stop(self):
        self.waiting = False
        if self.running is not None:
            self.running.cancel()
            self.running = None

    def pause(self):
        waiting = self.waiting or self.running is not None
        self.stop()
        self.waiting = waiting

    def resume(self):
        # 떠난 사이 라이브러리가 바뀌었으면 곧 새 상태를 받을 웹이 찾기를 다시 부탁한다. 여기서도 찾으면 두 번이 된다.
        web_will_ask = self.page.outdated and self.library_change != self.page.host.change
        if self.waiting and not web_will_ask:
            self.restart()

    def progressed(self, done, total):
        pass

    def completed(self, result, message):
        self.running = None
        self.bridge.foldersNearDuplicatesSearching.emit(False)
        self.bridge.foldersNearDuplicatesFound.emit(self.page.stamp(dict(
            found=None if result is None else near_duplicates_data(result), error=message)))

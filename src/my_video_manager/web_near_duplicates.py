from PySide6.QtCore import QObject

from .suggestion_search import SuggestionSearch
from .web_near_duplicates_data import near_duplicates_data


class NearDuplicateSearch(QObject):
    def __init__(self, page, found):
        super().__init__(page)
        self.page, self.found = page, found
        self.running = None
        self.searched_change = None
        self.interrupted = False

    def find(self):
        if self.running is None or self.searched_change != self.page.host.change:
            self.restart()

    def restart(self):
        self.stop()
        self.searched_change = self.page.host.change
        self.running = SuggestionSearch(self, self, lambda progress, cancelled: self.page.core.near_duplicates(cancelled=cancelled))

    def stop(self):
        self.interrupted = False
        if self.running is not None:
            self.running.cancel()
            self.running = None

    def pause(self):
        searching = self.running is not None
        self.stop()
        self.interrupted = searching

    def resume(self):
        if self.interrupted:
            self.restart()

    def progressed(self, done, total):
        pass

    def completed(self, result, message):
        self.running = None
        self.found.emit(self.page.stamp(dict(
            found=None if result is None else near_duplicates_data(result), error=message)))

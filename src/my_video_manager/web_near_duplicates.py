from PySide6.QtCore import QObject

from .suggestion_search import SuggestionSearch
from .web_json import encode
from .web_near_duplicates_data import cleanup_preview_data, near_duplicates_data


class NearDuplicateSearch(QObject):
    def __init__(self, page, bridge):
        super().__init__(page)
        self.page, self.bridge = page, bridge
        self.running = None
        self.library_change = None
        self.waiting = False
        self.indexes_finished = None

    def find(self, library_change):
        if self.running is None or self.library_change != library_change:
            self.library_change = library_change
            self.restart()

    def restart(self):
        self.stop()
        if self.page.is_active():
            self.indexes_finished = self.page.core.scene_index_finished_count
            self.running = SuggestionSearch(self, self, lambda progress, cancelled: self.page.core.near_duplicates(cancelled=cancelled))
            self.bridge.foldersNearDuplicatesSearching.emit(True)
        else:
            self.waiting = True

    def stop(self):
        self.waiting = False
        self.indexes_finished = None
        self.cancel()

    def cancel(self):
        if self.running is not None:
            self.running.cancel()
            self.running = None

    def pause(self):
        self.waiting = self.waiting or self.running is not None
        self.cancel()

    def resume(self):
        refresh_will_ask_again = self.page.outdated and self.library_change != self.page.host.change
        if not refresh_will_ask_again:
            self.catch_up()

    def catch_up(self):
        indexed = self.indexes_finished not in (None, self.page.core.scene_index_finished_count)
        web_will_ask = self.library_change != self.page.told_library_change
        if self.running is None and (self.waiting or indexed) and not web_will_ask:
            self.restart()

    def progressed(self, done, total):
        pass

    def completed(self, result, message):
        self.running = None
        self.bridge.foldersNearDuplicatesSearching.emit(False)
        self.bridge.foldersNearDuplicatesFound.emit(self.page.stamp(dict(
            found=None if result is None else near_duplicates_data(result), error=message)))


class NearCleanupPreviews(QObject):
    """확인 창에 보일 미리보기. 마지막에 물은 것만 답한다."""

    def __init__(self, page, bridge):
        super().__init__(page)
        self.core, self.bridge = page.core, bridge
        self.running = self.choice = None

    def ask(self, choice):
        self.stop()
        self.choice = choice
        self.running = SuggestionSearch(self, self, lambda progress, cancelled: self.core.preview_near_duplicate_cleanup(choice))

    def stop(self):
        if self.running is not None:
            self.running.cancel()
            self.running = None

    def progressed(self, done, total):
        pass

    def completed(self, preview, message):
        self.running = None
        self.bridge.foldersNearCleanupPreviewed.emit(encode(dict(
            videoIds=list(self.choice.video_ids), keep=self.choice.keep,
            preview=None if preview is None else cleanup_preview_data(preview), error=message)))

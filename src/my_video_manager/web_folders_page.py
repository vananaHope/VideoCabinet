"""폴더 관리 웹 페이지. 검사 작업자와 대화상자는 기존 라이브러리 진입점을 쓴다."""
import math
import sqlite3

from PySide6.QtCore import QObject, QTimer

from .library_operations import ScanReport
from .web_duplicate_codecs import CodecReader
from .web_duplicates_data import cleanup_request, group_data
from .web_folders_contract import FOLDERS
from .web_folders_data import SCAN_NOTICE_GROUPS, cleanup_report_data, scan_report_data
from .web_json import encode
from .web_near_duplicates import NearCleanupPreviews, NearDuplicateSearch
from .web_near_duplicates_data import cleanup_choice, dismissal_request, near_cleanup_request, video_ids
from .web_page import WebPageController


class FoldersBridge(QObject):
    foldersChanged = FOLDERS.signal('foldersChanged')
    foldersFocusRequested = FOLDERS.signal('foldersFocusRequested')
    foldersError = FOLDERS.signal('foldersError')
    foldersCodecRead = FOLDERS.signal('foldersCodecRead')
    foldersNearDuplicatesFound = FOLDERS.signal('foldersNearDuplicatesFound')
    foldersNearDuplicatesSearching = FOLDERS.signal('foldersNearDuplicatesSearching')
    foldersNearCleanupPreviewed = FOLDERS.signal('foldersNearCleanupPreviewed')
    scan_locked = {'addFolder', 'removeFolder', 'scan', 'addFile', 'restoreExcluded'}

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.busy = False

    @FOLDERS.slot('ready')
    def ready(self):
        self.page.frontend_ready()
        return encode({'ok': True})

    @FOLDERS.slot('snapshot')
    def snapshot(self):
        return self.page.stamp(self.page.payload())

    @FOLDERS.slot('dismissReport')
    def dismissReport(self, revision, group):
        if group not in SCAN_NOTICE_GROUPS:
            return encode({'error': '없는 검사 안내입니다.'})
        self.page.dismiss_report(revision, group)
        # 바뀐 상태는 foldersChanged로만 보낸다. 늦게 도착한 응답이 그사이 온 새 결과를 덮지 않게 데이터를 싣지 않는다.
        return encode({'ok': True})

    @FOLDERS.slot('duplicates')
    def duplicates(self):
        try:
            return self.page.stamp(dict(groups=[group_data(group) for group in self.page.core.duplicate_groups()]))
        except sqlite3.Error as error:
            return encode({'error': str(error)})

    @FOLDERS.slot('findNearDuplicates')
    def findNearDuplicates(self, library_change):
        self.page.near_duplicates.find(library_change)
        return encode({'ok': True})

    @FOLDERS.slot('stopNearDuplicates')
    def stopNearDuplicates(self):
        self.page.near_duplicates.stop()
        return encode({'ok': True})

    @FOLDERS.slot('dismissNearDuplicates')
    def dismissNearDuplicates(self, request):
        return self._change_dismissals(lambda: self.page.core.dismiss_near_duplicates(dismissal_request(request)))

    @FOLDERS.slot('restoreNearDuplicates')
    def restoreNearDuplicates(self, dismissed_at):
        return self._change_dismissals(lambda: self.page.core.restore_near_duplicates(dismissed_at))

    def _change_dismissals(self, change):
        try:
            change()
        except (ValueError, sqlite3.Error) as error:
            return encode({'error': str(error)})
        self.page.near_duplicates.restart()
        return encode({'ok': True})

    @FOLDERS.slot('expandDuplicate')
    def expandDuplicate(self, video_id):
        return self._read_codecs(lambda: (video_id,))

    @FOLDERS.slot('expandNearDuplicate')
    def expandNearDuplicate(self, ids):
        return self._read_codecs(lambda: video_ids(ids))

    def _read_codecs(self, ids):
        try:
            self.page.codecs.start(*ids())
        except (ValueError, sqlite3.Error) as error:
            return encode({'error': str(error)})
        return encode({'ok': True})

    @FOLDERS.slot('collapseDuplicate')
    def collapseDuplicate(self):
        self.page.codecs.stop()
        return encode({'ok': True})

    @FOLDERS.slot('cleanDuplicate')
    def cleanDuplicate(self, request):
        return self._clean(lambda: self.page.library.clean_duplicates(cleanup_request(request)))

    @FOLDERS.slot('previewNearCleanup')
    def previewNearCleanup(self, choice):
        try:
            self.page.near_previews.ask(cleanup_choice(choice))
        except ValueError as error:
            return encode({'error': str(error)})
        return encode({'ok': True})

    @FOLDERS.slot('stopNearCleanupPreview')
    def stopNearCleanupPreview(self):
        self.page.near_previews.stop()
        return encode({'ok': True})

    @FOLDERS.slot('cleanNearDuplicates')
    def cleanNearDuplicates(self, request):
        return self._clean(lambda: self.page.library.clean_near_duplicates(near_cleanup_request(request)))

    def _clean(self, start):
        try:
            self.page.clean(start)
        except ValueError as error:
            return encode({'error': str(error)})
        return encode({'ok': True})

    @FOLDERS.slot('dismissCleanup')
    def dismissCleanup(self, revision):
        self.page.dismiss_cleanup(revision)
        return encode({'ok': True})

    @FOLDERS.slot('setMinimum')
    def setMinimum(self, seconds):
        try:
            if self.page.library.worker is not None:
                raise ValueError('검사가 끝난 뒤 최소 길이를 바꿔 주세요.')
            if not math.isfinite(seconds) or not 0 <= seconds <= 86400 * 365:
                raise ValueError('최소 길이는 0~31536000초 사이로 입력하세요.')
            self.page.core.set_minimum_duration(seconds)
            self.page.library.refresh()
            return self.snapshot()
        except (ValueError, OSError, sqlite3.Error) as error:
            return encode({'error': str(error)})

    @FOLDERS.slot('action')
    def action(self, name, target):
        if name not in self.scan_locked | {'restoreDismissed', 'manageTags'}:
            return encode({'error': '지원하지 않는 작업입니다.'})
        if self.busy or (name in self.scan_locked and self.page.library.worker is not None):
            return encode({'error': '진행 중인 검사가 끝난 뒤 다시 시도하세요.'})
        self.busy = True
        QTimer.singleShot(0, lambda: self.perform(name, target))
        return encode({'ok': True})

    def perform(self, name, target):
        library, core = self.page.library, self.page.core
        try:
            # 응답 이후 검사 시작과 경합해도 코어 잠금을 기다리며 UI를 멈추지 않는다.
            if name in self.scan_locked and library.worker is not None:
                raise ValueError('진행 중인 검사가 끝난 뒤 다시 시도하세요.')
            if name == 'addFolder':
                library.add_folder()
            elif name == 'addFile':
                library.library_controls.add_file()
            elif name == 'scan':
                library.scan()
            elif name == 'manageTags':
                library.manage_tags()
            elif name == 'removeFolder':
                if target not in {str(folder.path) for folder in core.watched_folders()}:
                    raise ValueError('현재 감시 목록에 없는 폴더입니다.')
                core.remove_watched_folder(target)
                library.refresh()
            else:
                videos = core.excluded_videos() if name == 'restoreExcluded' else core.dismissed_videos()
                video_id = int(target)
                if video_id not in {video.id for video in videos}:
                    raise ValueError('현재 되돌리기 목록에 없는 영상입니다.')
                if name == 'restoreExcluded':
                    core.restore_video(video_id)
                else:
                    core.restore_dismissed_video(video_id)
                library.refresh()
        except Exception as error:
            self.foldersError.emit(str(error))
        finally:
            self.busy = False
            self.page.refresh()


class WebFoldersPage(WebPageController):
    tab = 'folders'
    default_focus = 'folders-add'

    def __init__(self, host):
        super().__init__(host)
        self.library = host.controllers['library']
        self.report = ScanReport('폴더를 추가하면 자동으로 검사합니다.')
        self.report_revision = 0
        self.cleanup, self.cleanup_revision = None, 0
        self.bridge = FoldersBridge(self)
        self.codecs = CodecReader(self.core, self.bridge.foldersCodecRead, self)
        self.near_duplicates = NearDuplicateSearch(self, self.bridge)
        self.near_previews = NearCleanupPreviews(self, self.bridge)
        self.unwatched = ()
        self.told_library_change = None
        # 감시 실패와 끝난 장면 색인은 신호 없이 바뀌므로 보이는 동안만 가볍게 확인한다.
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.poll_unwatched)
        self.timer.timeout.connect(self.near_duplicates.catch_up)
        self.focus_requested = self.bridge.foldersFocusRequested
        self.library.scan_state_changed.connect(lambda _: self.refresh())
        self.library.scan_message.connect(self.report_scan)
        self.library.cleaned.connect(self.report_cleanup)
        self.library.refreshed.connect(self.refresh)
        host.register_page(self)

    def activated(self):
        self.timer.start()
        self.codecs.resume()
        self.near_duplicates.resume()

    def reshown(self):
        # 감시 실패는 알림 없이 바뀌므로 숨어 있던 동안 바뀌었는지 함께 본다.
        if self.outdated or tuple(map(str, self.window.folder_watch.unwatched_folders())) != self.unwatched:
            self.refresh()

    def deactivated(self):
        self.timer.stop()
        self.codecs.pause()
        self.near_duplicates.pause()

    def cancel_work(self):
        self.codecs.stop()
        self.near_duplicates.stop()
        self.near_previews.stop()

    def poll_unwatched(self):
        if tuple(map(str, self.window.folder_watch.unwatched_folders())) != self.unwatched:
            self.refresh()

    def open_section(self, section):
        if section not in ('folders', 'excluded', 'dismissed', 'duplicates'):
            raise ValueError('없는 폴더 관리 구역입니다.')
        self.window.navigate_web_tab('folders')
        self.host.request_focus('folders-' + section)

    def report_scan(self, report):
        self.report = report
        self.report_revision += 1
        self.refresh()

    def dismiss_report(self, revision, group):
        # 응답 전에 새 결과가 왔으면 사용자가 보지 못한 새 결과를 닫지 않는다.
        if revision == self.report_revision and self.report.finished:
            self.report = self.report.dismiss(group)
            self.refresh()

    def clean(self, start):
        previous, self.cleanup = self.cleanup, None
        try:
            start()
        except ValueError:
            self.cleanup = previous
            raise

    def report_cleanup(self, report):
        self.cleanup = report
        self.cleanup_revision += 1
        self.refresh()

    def dismiss_cleanup(self, revision):
        if revision == self.cleanup_revision:
            self.cleanup = None
            self.refresh()

    def payload(self):
        def rows(videos):
            return [dict(id=video.id, title=video.title, missing=video.missing,
                         excluded=video.excluded) for video in videos]
        watch = self.window.folder_watch
        self.unwatched = tuple(map(str, watch.unwatched_folders()))
        data = dict(folders=[str(folder.path) for folder in self.core.watched_folders()],
                    excluded=rows(self.core.excluded_videos()), dismissed=rows(self.core.dismissed_videos()),
                    minimum=self.core.minimum_duration, scanning=self.library.worker is not None,
                    report=scan_report_data(self.report, self.report_revision), automaticDetection=watch.enabled,
                    unwatched=list(self.unwatched), watchStartFailed=watch.enabled and watch.start_failed,
                    duplicateCount=self.core.duplicate_video_count(), libraryChange=self.host.change,
                    cleaning=self.library.cleaning,
                    cleanup=cleanup_report_data(self.cleanup, self.cleanup_revision) if self.cleanup else None)
        self.told_library_change = data['libraryChange']
        return data

    def refresh(self):
        if self.is_active():
            self.publish(self.bridge.foldersChanged, self.payload())
        else:
            self.synced_change = None

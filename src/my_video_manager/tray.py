"""트레이 어댑터와 창 숨기기·완전 종료 연결."""

from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from .app_version import DISPLAY_NAME
from .core import CommandType
from .key_display import display_keys
from . import last_screen
from .playback_icons import menu_icon

# scripts/app_icon.py가 손본 원본에서 만든 16·20·24·32px 커밋 산출물. 화면 배율에 맞는 크기를 Windows가 고른다.
# 테마나 작업 상태에 따라 바꾸지 않는다(긴급 탈출로 숨겼을 때도 같다).
TRAY_ICON = Path(__file__).with_name('tray.ico')


# 아직 끝나지 않은 자막 대기열 상태(자막 대기열 페이지의 대기·받아쓰는 중·읽는 중·자막 처리 중·보류).
PENDING_STATES = frozenset({'queued', 'transcribing', 'reading', 'translating', 'held'})


def queue_status(items):
    """트레이 메뉴 '자막 대기열' 오른쪽 칸. 남은 작업이 있으면 남은 수, 없고 실패만 있으면 실패 수, 둘 다 없으면 빈 문자열."""
    states = [item.state for item in items]
    pending = sum(state in PENDING_STATES for state in states)
    failed = states.count('failed')
    return f"{pending}개 남음" if pending else f"실패 {failed}개" if failed else ""


class TrayControls(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window, self.core = window, window.core
        self.instance = None
        self.quitting = False
        self._confirmed = False
        self._emergency_hidden = False
        self._emergency_focus = None
        self.icon = QSystemTrayIcon(QIcon(str(TRAY_ICON)), self)
        self.icon.setToolTip(f"{DISPLAY_NAME} · 자막 대기열")
        self.menu = menu = QMenu(window)
        menu.setObjectName('trayMenu')
        # 둥근 모서리 밖을 비우고, 둥근 판과 어긋나는 네모 창 그림자를 끈다. 판은 테두리로 작업 표시줄과 구별된다.
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        menu.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint)
        # 창 묶음, 바로 할 일 묶음, 끝내기 순서다. 아이콘을 두 번 누르는 동작과 같은 '열기'가 굵은 기본 항목이다(Windows 관례).
        self.open_action = menu.addAction(menu_icon('app-window'), f"{DISPLAY_NAME} 열기", self.open)
        menu.setDefaultAction(self.open_action)
        self.hide_action = menu.addAction(menu_icon('eye-off'), "창 숨기기", self.hide_window)
        menu.addSeparator()
        self.random_action = menu.addAction(menu_icon('dices'), "무작위 재생", self.random_play)
        self.queue_action = menu.addAction(menu_icon('list-video'), "자막 대기열", self.show_queue)
        menu.addSeparator()
        self.quit_action = menu.addAction(menu_icon('power'), "완전 종료", self.quit)
        menu.aboutToShow.connect(self.refresh_menu)
        self.refresh_menu()
        self.icon.setContextMenu(menu)
        self.icon.activated.connect(self.activated)
        self.icon.messageClicked.connect(self.show_queue)
        self.icon.show()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.notify_completion)
        self.timer.start(750)

    def open(self):
        was_hidden = not self.window.isVisible()
        emergency = was_hidden and self._emergency_hidden
        self._emergency_hidden = False
        if emergency:
            # 긴급 탈출 전 화면을 그대로 보인다. 최대화 상태와 선택·스크롤·초점을 지킨다.
            self.window.show()
        else:
            self.window.showNormal()
        if was_hidden:
            # 숨어 있던 동안 바뀐 것(닫을 때 저장한 시청 상태·코어가 바꾼 선택, 긴급 탈출 중 끝난 검사·자막 등)만
            # 지금 탭에 반영한다(#265). 바뀐 것이 없으면 아무것도 보내지 않는다.
            self.window.web_host.reshow_active()
        self.window.raise_()
        self.window.activateWindow()
        if emergency:
            # 창과 함께 감춘 대화상자를 입력 내용 그대로 다시 보인다.
            self.window.web_host.dialogs.show_container()
        focus, self._emergency_focus = self._emergency_focus, None
        if emergency and focus is not None:
            from shiboken6 import isValid
            # 전체 화면 풀기와 숨기기로 옮겨 간 초점을 숨기기 전 위젯으로 되돌린다.
            if isValid(focus) and focus.isVisible() and focus.window() in (self.window, self.window.web_host.dialogs.container):
                focus.setFocus()
        if emergency:
            # 설정 메뉴처럼 창과 함께 닫힌 Qt 메뉴를 같은 자리에 다시 연다.
            self.window.reopen_emergency_popups()

    def refresh_menu(self):
        """메뉴를 열 때 지금 키 배치, 창 상태, 자막 대기열 상태를 반영한다.

        오른쪽 칸(항목 글자의 탭 문자 뒤)은 Windows 메뉴의 단축키 칸이다. 키와 대기열 상태를 항목 이름과 나눠 줄을 맞춘다.
        """
        keys = {row.command.kind: row.keys for row in self.core.key_bindings()}
        for action, label, kind in ((self.hide_action, "창 숨기기", CommandType.EMERGENCY_HIDE),
                                    (self.random_action, "무작위 재생", CommandType.RANDOM_PLAY)):
            action.setText(f"{label}\t{display_keys(keys[kind])}" if keys.get(kind) else label)
        # 숨은 창은 숨길 것이 없다. 흐린 항목으로 두지 않고 빼서 메뉴를 짧게 한다.
        visible = self.window.isVisible()
        self.hide_action.setEnabled(visible)
        self.hide_action.setVisible(visible)
        status = queue_status(self.core.subtitle_queue_items())
        self.queue_action.setText(f"자막 대기열\t{status}" if status else "자막 대기열")

    def hide_window(self):
        """트레이의 창 숨기기. 긴급 탈출 키와 같은 결과를 낸다."""
        if self.window.isVisible():
            self.window.emergency_hide()

    def activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.open()

    def show_queue(self):
        self.window.navigate_web_tab('queue')
        self.open()
        self.window.web_host.controllers['queue'].refresh()

    def random_play(self):
        self.open()
        # 긴급 탈출 복귀도 열기와 같은 경로를 쓴다. 열린 대화상자를 재생 화면으로 덮지 않는다.
        modal = QApplication.activeModalWidget()
        if self.window.web_host.dialogs.blocks_shell_actions or modal is not None:
            if modal is not None:
                modal.raise_()
                modal.activateWindow()
            return
        self.window.random_play()

    def hide_for_emergency(self, focus=None):
        """긴급 탈출. 창 X와 달리 재생 세션과 화면을 그대로 두고 첫 트레이 안내도 쓰지 않는다.

        focus는 복귀 때 되돌릴 숨기기 전 초점 위젯이다.
        """
        if not QSystemTrayIcon.isSystemTrayAvailable():
            # 트레이가 없으면 숨긴 창을 다시 열 곳이 없으므로 작업표시줄로 내린다.
            # 창 모달 대화상자는 운영체제가 소유 창과 함께 내리고 복원한다.
            self.window.showMinimized()
        else:
            self._emergency_hidden = True
            self._emergency_focus = focus
            # 재생 중 옮겨 띄운 대화상자는 별도 창이므로 함께 감추고, 열기에서 다시 보인다.
            self.window.web_host.dialogs.hide_for_emergency()
            self.window.hide()
        # 파일 잠금 때문에 그림 삭제가 늦어져도 창은 즉시 감춘다.
        last_screen.forget_shown(self.window)

    def notify(self, message):
        """창이 숨었을 때 알릴 일. 트레이 풍선으로 보인다."""
        self.icon.showMessage(DISPLAY_NAME, message)

    def notify_completion(self):
        counts = self.core.take_subtitle_queue_completion()
        if counts is not None:
            no_speech = f" · 말소리 없음 {counts.no_speech}개" if counts.no_speech else ""
            no_text = f" · 읽은 글자 없음 {counts.no_text}개" if counts.no_text else ""
            self.icon.showMessage(DISPLAY_NAME, "자막 대기열 처리를 마쳤습니다. "
                                  f"이번 처리: 완료 {counts.completed}개{no_speech}{no_text} · 실패 {counts.failed}개")

    def resume(self):
        if self.instance is not None:
            self.instance.resume_answering()
        self.window.subtitles.stopping = False
        self.window.onscreen_subtitles.stopping = False
        self.core.resume_subtitle_processing()
        self.window.subtitles.timer.start(500)
        self.window.onscreen_subtitles.timer.start(500)
        self.window.translations.timer.start(500)
        # 종료를 취소하면 종료 확인 중 미뤄 둔 감시 묶음을 이어서 검사한다.
        self.window.folder_watch.flush()

    def quit(self, *, confirmed=False):
        """완전 종료. confirmed면 받아쓰기 중 종료 확인을 다시 묻지 않는다(업데이트 설치 전에 이미 물었다)."""
        self.quitting = True
        self._confirmed = confirmed
        try:
            self.window.close()
        finally:
            self._confirmed = False

    def quit_blocker(self):
        """완전 종료를 막는 작업의 안내. 막는 작업이 없으면 빈 문자열."""
        settings = self.window.web_host.controllers['settings']
        if settings.backups.busy:
            return "백업 작업이 끝난 뒤 완전 종료해 주세요."
        if settings.storage.cleaning:
            return "저장 공간 정리가 끝난 뒤 완전 종료해 주세요."
        if self.window.worker and self.window.worker.isRunning():
            return f"{'중복 정리가' if self.window.library_page.cleaning else '검사가'} 끝난 뒤 완전 종료해 주세요."
        return ""

    def restart(self):
        self.quit()
        if self.quitting:
            QApplication.instance().setProperty('backupRestartRequested', True)

    def close_window(self, event):
        window = self.window
        was_playing = window.logical_page() is window.playback_page
        try:
            if self.quitting:
                # 종료 확인과 mpv 해제 대기 중에도 중첩 이벤트 루프가 IPC를 처리한다.
                if self.instance is not None:
                    self.instance.pause_answering()
                if blocker := self.quit_blocker():
                    raise RuntimeError(blocker)
                # 업데이트 설치 전 확인에서 이미 물었으면 받아쓰기 중 종료를 다시 묻지 않는다.
                stopped = window.subtitles.shutdown(confirm=False) if self._confirmed else window.subtitles.shutdown()
                if not stopped:
                    event.ignore()
                    self.quitting = False
                    self.resume()
                    return
                window.onscreen_subtitles.shutdown()
                window.translations.shutdown()
            elif not QSystemTrayIcon.isSystemTrayAvailable():
                raise RuntimeError("시스템 트레이를 사용할 수 없습니다. 설정(Ctrl+8)의 완전 종료를 이용하세요.")
            window.end_playback()
            window.web_host.controllers['search'].preview.release()
            window.web_host.cancel_return()
            window.player_shutdown.release()
            if self.quitting:
                window.player_shutdown.finish()
        except Exception as error:
            self.quitting = False
            self.resume()
            QMessageBox.warning(window, DISPLAY_NAME, f"창 닫기를 취소했습니다.\n{error}")
            event.ignore()
            return
        if self.quitting:
            # 다음 시작 때 먼저 보일 지난 화면과 창 위치(#518). 그림은 창이 보일 때 찍고, 파일은 숨긴 뒤 쓴다.
            screen = last_screen.snapshot(window)
            # 끊긴 드라이브에서 감시 정지가 잠시 기다려도 보이지 않게 창과 아이콘을 먼저 숨긴다.
            window.hide()
            self.icon.hide()
            if screen is not None:
                screen.write()
            # 감시를 먼저 멈춘 뒤 미룬 검사 요청을 정리한다. 검사 작업자는 위에서 끝난 것을 확인했다.
            window.folder_watch.stop()
            # 새 업데이트 확인을 막고 진행 중인 확인을 취소한다. aboutToQuit은 DB를 닫기 전에 그 작업자를
            # 짧은 상한까지만 기다린다(UpdateControls.wait_for_check).
            window.updates.shutdown()
            window.clis.shutdown()
            window.gemma.shutdown()
            window.resolutions.shutdown()
            window.thumbnails.shutdown()
            self.timer.stop()
            QApplication.instance().removeEventFilter(window)
            window.native_dialogs.uninstall()
            event.accept()
            QApplication.instance().quit()
        else:
            self._emergency_hidden = False
            # 숨긴 뒤 page_changed가 showNormal()로 창을 다시 띄우지 않게 한다.
            window.set_playback_fullscreen(False)
            screen = last_screen.snapshot(window)
            window.hide()
            if screen is not None:
                screen.write()
            if was_playing:
                window.web_host.set_tab(window.web_host.close_return_tab())
                window.web_host.focus_content()
            window.pages.setCurrentIndex(0)
            event.ignore()
            if self.core.acknowledge_tray_notice():
                self.icon.showMessage(DISPLAY_NAME, "트레이에서 계속 처리합니다. 트레이 메뉴에서 열거나 완전 종료할 수 있습니다.")

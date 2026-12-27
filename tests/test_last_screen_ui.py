"""지난 화면 먼저 보이기(#518): 실제 창으로 닫을 때 저장하고, 다음 시작 그림 창이 같은 자리에 떴다가 걷힌다."""

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QMoveEvent, QResizeEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from my_video_manager import last_screen, startup_timing
from qt_wait import wait_for
from test_emergency_hide_ui import app, key, play_to_twenty_seconds, window  # noqa: F401


@pytest.fixture(autouse=True)
def startup(monkeypatch):
    # __main__을 거치지 않는 이 테스트도 프로세스 생성 시각이 없는 Linux에서 시작점을 갖는다.
    monkeypatch.setattr(startup_timing, '_marks', {})
    monkeypatch.setattr(startup_timing, '_first_list_listeners', [])
    monkeypatch.setattr(startup_timing, 'last_report', None)
    startup_timing.mark('python')


def data(window):
    return window.core.database.parent


def host_rect(window):
    host = window.web_host
    return QRect(host.mapToGlobal(QPoint(0, 0)), host.size())


def close_on_library(window):
    wait_for(lambda: window.loaded)
    # 준비 알림 직후에는 웹 셸 표면이 아직 비어 있을 수 있다. 사용자가 닫을 때처럼 목록이 그려진 뒤 닫는다.
    wait_for(lambda: window.web_host.current_frame() is not None)
    expected = host_rect(window)
    window.close()
    assert not window.isVisible()
    return expected


def test_closing_on_library_saves_picture_at_web_shell_place(window):
    expected = close_on_library(window)

    saved = last_screen.read(data(window))

    assert saved.picture is not None
    assert QRect(*saved.rect) == expected
    assert saved.ratio == window.devicePixelRatioF()


def test_cover_shows_saved_picture_and_leaves_on_input(window):
    expected = close_on_library(window)
    cover = last_screen.show_cover(data(window))
    assert cover is not None and cover.surface.isVisible() and cover.surface.geometry() == expected
    window.tray.open()
    wait_for(window.isVisible)

    cover.follow(window)
    assert not cover.done
    QTest.keyClick(window, Qt.Key.Key_Down)

    assert cover.done and not cover.surface.isVisible()


def test_cover_leaves_on_first_list(window):
    close_on_library(window)
    cover = last_screen.show_cover(data(window))
    window.tray.open()
    wait_for(window.isVisible)
    cover.follow(window)

    startup_timing.finish({})

    assert cover.done and not cover.surface.isVisible()


def test_cover_is_dismissible_before_main_window_is_ready(window):
    close_on_library(window)
    cover = last_screen.show_cover(data(window))
    try:
        assert cover.surface.isVisible()
        assert not cover.surface.flags() & Qt.WindowType.WindowStaysOnTopHint
        QTest.keyClick(window, Qt.Key.Key_Down)
        assert cover.done
    finally:
        cover.finish()


def test_cover_leaves_when_main_window_moves_away(window):
    close_on_library(window)
    cover = last_screen.show_cover(data(window))
    window.tray.open()
    wait_for(window.isVisible)
    cover.follow(window)

    window.move(window.pos() + QPoint(40, 30))
    QApplication.processEvents()

    assert cover.done


@pytest.mark.filterwarnings('error::RuntimeWarning')
def test_cover_rejects_misaligned_normal_window_without_disconnect_warning(window):
    close_on_library(window)
    cover = last_screen.show_cover(data(window))
    window.tray.open()
    wait_for(window.isVisible)
    window.move(window.pos() + QPoint(40, 30))

    try:
        cover.follow(window)
        assert cover.done and not cover.surface.isVisible()
    finally:
        cover.finish()


@pytest.mark.parametrize('cause', ['first_list', 'restore', 'move', 'minimize', 'hide', 'deactivate'])
def test_cover_during_maximized_restore(window, monkeypatch, cause):
    window.showMaximized()
    wait_for(lambda: host_rect(window) == window.windowHandle().geometry())
    expected = host_rect(window)
    cover = last_screen.StartupCover(window.grab(), expected)
    cover.start()
    try:
        # Windows에서는 네이티브 창이 최대화된 뒤에도 웹 셸은 잠시 일반 크기다.
        window.web_host.resize(expected.width() - 100, expected.height() - 80)
        assert window.isMaximized() and host_rect(window) != expected
        cover.follow(window)
        QApplication.sendEvent(window, QMoveEvent(window.pos(), QPoint()))
        assert not cover.done and cover.surface.geometry() == expected

        old_size = window.web_host.size()
        window.web_host.resize(expected.size())
        QApplication.sendEvent(window, QResizeEvent(expected.size(), old_size))
        assert host_rect(window) == expected and not cover.done
        if cause == 'first_list':
            startup_timing.finish({})
        elif cause == 'restore':
            window.showNormal()
        elif cause == 'move':
            # offscreen은 최대화된 창의 move()를 무시하므로 셸의 화면 좌표를 옮긴다.
            window.web_host.move(40, 30)
            assert host_rect(window) != expected
            QApplication.sendEvent(window, QMoveEvent(window.pos() + QPoint(40, 30), window.pos()))
        elif cause == 'minimize':
            window.showMinimized()
        elif cause == 'hide':
            window.hide()
        else:
            monkeypatch.setattr(QApplication, 'applicationState',
                                staticmethod(lambda: Qt.ApplicationState.ApplicationInactive))
            QApplication.instance().applicationStateChanged.emit(Qt.ApplicationState.ApplicationInactive)
        assert cover.done
    finally:
        cover.finish()


def test_cover_leaves_soon_when_app_is_not_active(window, monkeypatch):
    """켜자마자 다른 창을 눌러 앱이 활성이 되지 못하면 그림이 다른 앱 위에 남지 않는다."""
    close_on_library(window)
    cover = last_screen.show_cover(data(window))
    window.tray.open()
    wait_for(window.isVisible)
    monkeypatch.setattr(QApplication, 'applicationState',
                        staticmethod(lambda: Qt.ApplicationState.ApplicationInactive))

    cover.follow(window)
    assert not cover.done

    wait_for(lambda: cover.done, timeout=5)


def test_full_quit_on_library_saves_picture(window):
    wait_for(lambda: window.loaded)
    wait_for(lambda: window.web_host.current_frame() is not None)

    window.tray.quit()

    assert last_screen.read(data(window)).picture is not None


def test_quit_with_backup_restore_pending_drops_picture(window, monkeypatch):
    close_on_library(window)
    window.tray.open()
    wait_for(window.isVisible)
    from my_video_manager import backup
    backup.pending_backup_restore_path(window.core.database).write_bytes(b'pending')
    inspected = []
    monkeypatch.setattr(backup, 'inspect_backup', lambda path: inspected.append(path) or object())

    window.tray.quit()

    saved = last_screen.read(data(window))
    assert saved is not None and saved.picture is None
    assert not inspected


@pytest.mark.parametrize('cause', ['fullscreen', 'capture_error'])
def test_visible_quit_discards_stale_picture(window, monkeypatch, cause):
    close_on_library(window)
    saved = last_screen.read(data(window))
    assert saved.picture is not None
    staged = data(window) / 'last-screen.png.tmp'
    staged.write_bytes(b'partial')
    window.tray.open()
    wait_for(window.isVisible)
    if cause == 'fullscreen':
        play_to_twenty_seconds(window)
        key(window, Qt.Key.Key_Apostrophe)
        assert window.isFullScreen()
    else:
        def fail():
            raise RuntimeError('capture failed')
        monkeypatch.setattr(window.web_host, 'current_frame', fail)

    window.tray.quit()

    assert last_screen.read(data(window)).picture is None
    assert not saved.picture.exists() and not staged.exists()


def test_closing_on_other_tab_keeps_place_without_picture(window):
    close_on_library(window)
    window.tray.open()
    wait_for(window.isVisible)
    window.web_host.set_tab('settings')

    window.close()

    saved = last_screen.read(data(window))
    assert saved is not None and saved.picture is None
    assert last_screen.show_cover(data(window)) is None


def test_emergency_hide_forgets_picture_even_after_quit(window, monkeypatch):
    close_on_library(window)
    window.tray.open()
    wait_for(window.isVisible)

    visible = []
    forget = last_screen.forget_picture
    def record(directory):
        visible.append(window.isVisible())
        forget(directory)
    monkeypatch.setattr(last_screen, 'forget_picture', record)
    window.tray.hide_for_emergency()
    assert visible == [False]
    assert not window.isVisible()
    window.tray.quit()

    assert last_screen.read(data(window)).picture is None


def test_quit_while_hidden_keeps_picture(window):
    close_on_library(window)

    window.tray.quit()

    assert last_screen.read(data(window)).picture is not None


def test_cover_is_not_shown_off_screen(tmp_path, app):  # noqa: F811
    last_screen.Snapshot(tmp_path, b'', _picture(), (-100000, -100000, 200, 100), 1.0).write()

    assert last_screen.show_cover(tmp_path) is None


def test_saved_geometry_restores_window_place(window):
    close_on_library(window)
    window.tray.open()
    wait_for(window.isVisible)
    # offscreen 화면(800×600) 안에 들어가는 크기라야 복원 때 화면에 맞춰 줄지 않는다.
    window.resize(700, 500)
    QApplication.processEvents()
    size = window.size()
    window.close()
    window.resize(500, 380)

    last_screen.restore_geometry(window, data(window))

    assert window.size() == size


def _picture():
    from PySide6.QtGui import QImage
    image = QImage(200, 100, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.darkCyan)
    return image

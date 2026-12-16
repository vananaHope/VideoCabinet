"""지난 화면 먼저 보이기(#518): 실제 창으로 닫을 때 저장하고, 다음 시작 그림 창이 같은 자리에 떴다가 걷힌다."""

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from my_video_manager import last_screen, startup_timing
from qt_wait import wait_for
from test_emergency_hide_ui import app, emergency_key, window  # noqa: F401


def data(window):
    return window.core.database.parent


def host_rect(window):
    host = window.web_host
    return QRect(host.mapToGlobal(QPoint(0, 0)), host.size())


def close_on_library(window):
    wait_for(lambda: window.loaded)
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


def test_cover_leaves_when_main_window_moves_away(window):
    close_on_library(window)
    cover = last_screen.show_cover(data(window))
    window.tray.open()
    wait_for(window.isVisible)
    cover.follow(window)

    window.move(window.pos() + QPoint(40, 30))
    QApplication.processEvents()

    assert cover.done


def test_closing_on_other_tab_keeps_place_without_picture(window):
    close_on_library(window)
    window.tray.open()
    wait_for(window.isVisible)
    window.web_host.set_tab('settings')

    window.close()

    saved = last_screen.read(data(window))
    assert saved is not None and saved.picture is None
    assert last_screen.show_cover(data(window)) is None


def test_emergency_hide_forgets_picture_even_after_quit(window):
    close_on_library(window)
    window.tray.open()
    wait_for(window.isVisible)

    emergency_key(window)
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
    window.resize(900, 640)
    QApplication.processEvents()
    size = window.size()
    window.close()
    window.resize(500, 400)

    last_screen.restore_geometry(window, data(window))

    assert window.size() == size


def _picture():
    from PySide6.QtGui import QImage
    image = QImage(200, 100, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.darkCyan)
    return image

"""기본 진입점과 데이터 폴더별 중복 실행의 웹 셸 복원."""
import os
from wait_helpers import CHILD_READY_TIMEOUT

import subprocess
import sys
import time

from PySide6.QtCore import QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from my_video_manager.single_instance import SingleInstance
from test_web_library_data import core  # noqa: F401
from test_web_library_page import window_factory  # noqa: F401


def test_second_default_process_activates_existing_web_window(window_factory, core):
    window = window_factory()
    instance = SingleInstance(core.database.parent)
    assert instance.start()
    instance.activated.connect(window.tray.open)
    activated = []
    instance.activated.connect(lambda: activated.append(True))
    window.hide()
    try:
        process = subprocess.Popen([sys.executable, '-m', 'my_video_manager', '--data-dir', str(core.database.parent)],
                                   env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
        # 실행 중인 앱은 이벤트 루프에서 두 번째 실행에 응답한다. 응답을 받아야 두 번째 실행이 끝난다.
        deadline = time.monotonic() + CHILD_READY_TIMEOUT
        while process.poll() is None and time.monotonic() < deadline:
            QTest.qWait(20)
        if process.poll() is None:
            process.kill()
        assert process.wait() == 0, process.stderr.read()
        for _ in range(100):
            if activated:
                break
            QTest.qWait(20)
        assert activated and window.isVisible()
        assert window.pages.currentWidget() is window.web_host
        assert window.web_host.active_tab == 'library'
    finally:
        instance.close()
        instance.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

import ast
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic

import pytest
from PySide6.QtCore import QTimer

from wait_helpers import UI_READY_TIMEOUT

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


@pytest.fixture
def wait_for(qapp, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from qt_check_wait import wait_for
    return wait_for


def test_wait_processes_qt_events_and_background_work(wait_for):
    ready = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(ready.wait, UI_READY_TIMEOUT)
        try:
            QTimer.singleShot(1, ready.set)
            assert wait_for(work.done, UI_READY_TIMEOUT)
            assert work.result()
        finally:
            ready.set()


def test_unmet_condition_times_out(wait_for):
    started = monotonic()
    assert not wait_for(lambda: False, timeout=0.03, interval_ms=10)
    assert monotonic() - started >= 0.03


@pytest.mark.parametrize('script', [
    'check_web_similar_videos.py', 'check_search_preview.py',
    'check_web_duplicates.py', 'check_web_storage.py', 'qt_check_wait.py',
])
def test_condition_waits_do_not_block_python_workers(script):
    tree = ast.parse((SCRIPTS / script).read_text(encoding='utf-8'))
    waits = [tree] if script == 'qt_check_wait.py' else [
        node for node in ast.walk(tree) if isinstance(node, ast.While)
    ]
    for wait in waits:
        for call in ast.walk(wait):
            if isinstance(call, ast.Call) and ast.unparse(call.func) == 'QTest.qWait':
                pytest.fail(f'scripts/{script}:{call.lineno} 조건 대기의 QTest.qWait가 배경 스레드를 막습니다. '
                            'qt_check_wait.wait_for를 사용하세요.')

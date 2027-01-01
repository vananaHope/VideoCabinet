from collections.abc import Callable
from time import monotonic

from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer


def process_for(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_for(predicate: Callable[[], object], timeout: float, *, interval_ms: int = 20) -> bool:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        process_for(interval_ms)
    return False

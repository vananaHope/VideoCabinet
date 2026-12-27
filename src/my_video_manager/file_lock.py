"""여러 프로세스에서 쓰는 파일의 잠금과 Windows의 일시적인 공유 위반 처리."""

from contextlib import contextmanager
import errno
from pathlib import Path
import sys
from threading import Event
import time
from typing import Callable


def retry_windows_lock(operation: Callable[[], object]) -> None:
    """Windows에서 잠깐 막힐 수 있는 교체·삭제만 30ms 간격으로 최대 5회 더 시도한다."""
    for attempt in range(6):
        try:
            operation()
            return
        except OSError as error:
            if attempt == 5 or getattr(error, 'winerror', None) not in (5, 32, 33):
                raise
            time.sleep(0.03)


@contextmanager
def exclusive_file_lock(path: Path, cancellation: Event, check_cancelled: Callable[[], None]):
    """잠금을 얻을 때까지 0.1초마다 다시 시도한다. 기다리는 동안 check_cancelled가 예외를 내면 멈춘다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        while True:
            check_cancelled()
            lock.seek(0)
            try:
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                cancellation.wait(0.1)
        try:
            yield
        finally:
            lock.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

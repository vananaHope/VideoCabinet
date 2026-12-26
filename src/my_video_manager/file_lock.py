"""여러 프로세스가 같은 폴더를 동시에 바꾸지 않도록 잠그는 공용 파일 잠금."""

from contextlib import contextmanager
import errno
from pathlib import Path
import sys
from threading import Event
from typing import Callable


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

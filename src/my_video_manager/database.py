"""라이브러리 DB 연결. 스레드마다 하나를 열어 두고 호출마다 다시 쓴다(ADR-0007)."""
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import sqlite3
from threading import Lock, RLock, local
from weakref import WeakSet

BUSY_TIMEOUT = 30
_busy_timeout = ContextVar("busy_timeout")
_entry_guard = ContextVar("entry_guard")
_registry_lock = Lock()
_registry: "WeakSet[ThreadConnections]" = WeakSet()


@contextmanager
def busy_timeout(seconds: float):
    """이 구간에서 시작하는 트랜잭션의 잠금 대기만 줄인다. 다른 스레드와 기존 트랜잭션은 그대로 둔다."""
    token = _busy_timeout.set(seconds)
    try:
        yield
    finally:
        _busy_timeout.reset(token)


@contextmanager
def entry_guard(refuse: Callable[[], None]):
    """이 구간에서 시작하는 트랜잭션은 연결을 잡기 직전에 refuse()를 부르고, refuse가 예외를 내면 연결을 열지 않는다.

    refuse는 `close()`가 연결을 닫을 때와 같은 잠금 안에서 불린다. 그래서 refuse가 보는 닫힘 표시를 먼저 세우고
    `close()`하면, 닫기 전에 시작한 트랜잭션은 끝난 뒤 닫히고 그 뒤로 이 구간은 연결을 다시 열지 못한다.
    """
    token = _entry_guard.set(refuse)
    try:
        yield
    finally:
        _entry_guard.reset(token)


def close_connections(database: Path) -> None:
    """이 프로세스가 database에 열어 둔 연결을 모두 닫는다. DB 파일을 바꾸거나 혼자 써야 할 때 먼저 부른다."""
    database = Path(database).resolve()
    with _registry_lock:
        owners = [owner for owner in _registry if owner.database == database]
    for owner in owners:
        owner.close()


class _Scope:
    """`with connect() as db:` 한 번이 트랜잭션 하나다. 같은 스레드에서 겹쳐 열면 바깥 트랜잭션에 합류한다."""

    def __init__(self, database):
        self.database = database
        self.connection = None
        self._lock = RLock()
        self._depth = 0
        self._close_on_exit = False

    def _open(self, timeout) -> sqlite3.Connection:
        # close()가 다른 스레드의 연결도 닫을 수 있게 스레드 검사를 끈다. 쓰는 스레드는 연결마다 하나뿐이다.
        connection = sqlite3.connect(self.database, timeout=timeout, check_same_thread=False)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            if connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                connection.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            connection.close()
            raise
        return connection

    def __enter__(self) -> sqlite3.Connection:
        self._lock.acquire()
        try:
            if not self._depth:
                refuse = _entry_guard.get(None)
                if refuse is not None:
                    refuse()
                timeout = _busy_timeout.get(BUSY_TIMEOUT)
                if self.connection is None:
                    self.connection = self._open(timeout)
                else:
                    self.connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
            self._depth += 1
            return self.connection
        except BaseException:
            self._lock.release()
            raise

    def __exit__(self, *error):
        try:
            self._depth -= 1
            if not self._depth:
                try:
                    return self.connection.__exit__(*error)
                finally:
                    if self._close_on_exit:
                        self.close()
        finally:
            self._lock.release()
            self._close_if_another_thread_left_it_to_us()

    def _close_if_another_thread_left_it_to_us(self) -> None:
        if self._close_on_exit:
            self.close()

    def _left_closing_to_the_transaction_owner(self) -> bool:
        self._close_on_exit = True
        transaction_ended_meanwhile = self._lock.acquire(blocking=False)
        return not transaction_ended_meanwhile

    def _outside_a_transaction(self) -> bool:
        if not self._lock.acquire(blocking=False):
            return False
        self._lock.release()
        return True

    def interrupt(self) -> None:
        if self._outside_a_transaction():
            # 쉬는 연결에 건 interrupt는 다음 문장이 시작될 때까지 남아, 그 연결을 닫을 때의 WAL 체크포인트를 끊는다.
            return
        connection = self.connection
        if connection is not None:
            self._interrupt_unless_closed_meanwhile(connection)

    @staticmethod
    def _interrupt_unless_closed_meanwhile(connection: sqlite3.Connection) -> None:
        try:
            connection.interrupt()
        except sqlite3.ProgrammingError as error:
            if 'closed' not in str(error):
                raise

    def close(self, wait: bool = True) -> None:
        if not self._lock.acquire(blocking=wait) and self._left_closing_to_the_transaction_owner():
            return
        try:
            if self._depth:
                # 자기 트랜잭션에서 요청한 닫기는 커밋·롤백 이후로 미룬다.
                self._close_on_exit = True
            else:
                self._close_on_exit = False
                if self.connection is not None:
                    self.connection.close()
                    self.connection = None
        finally:
            self._lock.release()

    def __del__(self):
        self.close()


class ThreadConnections:
    """부를 때마다 지금 스레드의 연결을 돌려준다. 연결은 `close()`나 스레드 종료 때까지 열려 있다."""

    def __init__(self, database: Path):
        self.database = Path(database).resolve()
        self._local = local()
        self._lock = Lock()
        self._scopes: WeakSet[_Scope] = WeakSet()
        with _registry_lock:
            _registry.add(self)

    def __call__(self) -> _Scope:
        scope = getattr(self._local, "scope", None)
        if scope is None:
            scope = self._local.scope = _Scope(self.database)
            with self._lock:
                self._scopes.add(scope)
        return scope

    def enable_wal(self) -> None:
        """DB를 WAL 방식으로 바꾼다. 이미 WAL이면 아무것도 하지 않는다.

        WAL에서는 커밋마다 디스크 동기화를 기다리지 않는다(synchronous=NORMAL). 앱이 죽어도 커밋은 남고,
        전원이 끊기면 마지막 체크포인트 뒤의 커밋만 잃을 수 있으며 DB가 깨지지는 않는다.
        """
        with self() as connection:
            if connection.in_transaction or connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                return
            try:
                connection.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                return  # 다른 연결이 쓰는 중이면 지금 방식으로 계속 쓰고 다음 시작 때 다시 바꾼다.
            if connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                connection.execute("PRAGMA synchronous = NORMAL")

    def interrupt(self) -> None:
        """다른 스레드가 트랜잭션 중인 연결에서 지금 실행 중인 SQL 문장을 끊는다. 끊긴 문장은 OperationalError('interrupted')로 끝난다.

        트랜잭션 밖의 연결과 그 사이 닫힌 연결에는 아무 일도 없다. 다른 연결의 잠금을 기다리는 문장은
        기다림이 끝난 뒤에야 끊기고, 잠금을 기다리는 BEGIN과 COMMIT은 끊기지 않는다.
        """
        with self._lock:
            scopes = tuple(self._scopes)
        for scope in scopes:
            scope.interrupt()

    def close(self, *, wait: bool = True) -> None:
        """모든 스레드의 연결을 닫아 DB 파일을 놓는다. 그 뒤에 부르면 새로 연다.

        wait가 거짓이면 다른 스레드가 진행 중인 트랜잭션을 기다리지 않는다. 그 연결은 트랜잭션이 끝날 때 그 스레드가 닫는다.
        """
        with self._lock:
            scopes = tuple(self._scopes)
        for scope in scopes:
            scope.close(wait)

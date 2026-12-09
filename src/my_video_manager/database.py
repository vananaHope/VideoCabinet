"""라이브러리 DB 연결. 스레드마다 하나를 열어 두고 호출마다 다시 쓴다(ADR-0007)."""
from pathlib import Path
import sqlite3
from threading import Lock, local
from weakref import WeakSet

BUSY_TIMEOUT = 30
_registry_lock = Lock()
_registry: "WeakSet[ThreadConnections]" = WeakSet()


def close_connections(database: Path) -> None:
    """이 프로세스가 database에 열어 둔 연결을 모두 닫는다. DB 파일을 바꾸거나 혼자 써야 할 때 먼저 부른다."""
    database = Path(database).resolve()
    with _registry_lock:
        owners = [owner for owner in _registry if owner.database == database]
    for owner in owners:
        owner.close()


class _Scope:
    """`with connect() as db:` 한 번이 트랜잭션 하나다. 같은 스레드에서 겹쳐 열면 바깥 트랜잭션에 합류한다."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.closed = False
        self._depth = 0

    def __enter__(self) -> sqlite3.Connection:
        if not self._depth:
            # 직전 호출이 줄여 둔 대기 시간(유휴 채우기의 50ms 등)을 다음 호출이 물려받지 않는다.
            self.connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT * 1000}")
        self._depth += 1
        return self.connection

    def __exit__(self, *error):
        self._depth -= 1
        if self._depth:
            return False
        return self.connection.__exit__(*error)

    def close(self) -> None:
        self.closed = True
        self.connection.close()

    def __del__(self):
        # 스레드가 끝나면 바로 닫는다. 연결 객체가 GC를 기다리는 동안 DB 파일을 붙잡지 않게 한다.
        self.connection.close()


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
        if scope is None or scope.closed:
            scope = self._local.scope = _Scope(self._open())
            with self._lock:
                self._scopes.add(scope)
        return scope

    def _open(self) -> sqlite3.Connection:
        # close()가 다른 스레드의 연결도 닫을 수 있게 스레드 검사를 끈다. 쓰는 스레드는 연결마다 하나뿐이다.
        connection = sqlite3.connect(self.database, timeout=BUSY_TIMEOUT, check_same_thread=False)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            if connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                connection.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            connection.close()
            raise
        return connection

    def enable_wal(self) -> None:
        """DB를 WAL 방식으로 바꾼다. 이미 WAL이면 아무것도 하지 않는다.

        WAL에서는 커밋마다 디스크 동기화를 기다리지 않는다(synchronous=NORMAL). 앱이 죽어도 커밋은 남고,
        전원이 끊기면 마지막 체크포인트 뒤의 커밋만 잃을 수 있으며 DB가 깨지지는 않는다.
        """
        connection = self().connection
        if connection.in_transaction or connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            return
        try:
            connection.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            return  # 다른 연결이 쓰는 중이면 지금 방식으로 계속 쓰고 다음 시작 때 다시 바꾼다.
        if connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            connection.execute("PRAGMA synchronous = NORMAL")

    def close(self) -> None:
        """모든 스레드의 연결을 닫아 DB 파일을 놓는다. 그 뒤에 부르면 새로 연다."""
        with self._lock:
            scopes = tuple(self._scopes)
        for scope in scopes:
            scope.close()

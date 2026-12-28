"""앱이 켜져 있는 동안 지운 행의 번호를 새 행에 다시 주지 않는 번호 발급기."""

from threading import Lock


class FreshIds:
    def __init__(self, connect, table: str):
        self._table = table
        self._lock = Lock()
        with connect() as db:
            self._last = self._highest(db)

    def _highest(self, db) -> int:
        return db.execute(f"SELECT coalesce(max(id), 0) FROM {self._table}").fetchone()[0]

    def take(self, db) -> int:
        with self._lock:
            self._last = max(self._last, self._highest(db)) + 1
            return self._last

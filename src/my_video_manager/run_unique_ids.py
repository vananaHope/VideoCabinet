from threading import Lock


class RunUniqueIds:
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

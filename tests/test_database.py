from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gc
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.database import ThreadConnections, busy_timeout, close_connections
from legacy_schema import frozen_database


NOW = datetime(2026, 12, 9, tzinfo=timezone.utc)


class Media:
    def read(self, path):
        return MediaInfo(100, "matroska")

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


def open_core(database):
    return AppCore(media=Media(), clock=lambda: NOW, database=database)


@pytest.fixture
def connect(tmp_path):
    connect = ThreadConnections(tmp_path / "library.sqlite3")
    with connect() as db:
        db.execute("CREATE TABLE notes (text TEXT)")
    yield connect
    connect.close()


@pytest.fixture
def opened(monkeypatch):
    """sqlite3.connect로 연 DB 경로를 순서대로 모은다."""
    opened = []
    original = sqlite3.connect

    def counting(database, *args, **kwargs):
        opened.append(Path(database))
        return original(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting)
    return opened


def notes(connect):
    with connect() as db:
        return [row["text"] for row in db.execute("SELECT text FROM notes ORDER BY rowid")]


def test_calls_on_one_thread_share_one_connection(connect, opened):
    for text in ("a", "b", "c"):
        with connect() as db:
            db.execute("INSERT INTO notes VALUES (?)", (text,))
    assert notes(connect) == ["a", "b", "c"]
    assert opened == []


def test_each_thread_has_its_own_connection_and_sees_committed_writes(connect, opened):
    with connect() as db:
        db.execute("INSERT INTO notes VALUES ('main')")
    with ThreadPoolExecutor(max_workers=1) as worker:
        assert worker.submit(notes, connect).result(10) == ["main"]
        assert worker.submit(notes, connect).result(10) == ["main"]
    assert opened == [connect.database]


def test_failed_block_rolls_back_and_the_connection_stays_usable(connect):
    with pytest.raises(RuntimeError):
        with connect() as db:
            db.execute("INSERT INTO notes VALUES ('lost')")
            raise RuntimeError("실패")
    with connect() as db:
        db.execute("INSERT INTO notes VALUES ('kept')")
    assert notes(connect) == ["kept"]


def test_failed_commit_does_not_leave_its_writes_for_the_next_call(connect):
    with connect() as db:
        db.execute("CREATE TABLE owners (id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE pets (owner REFERENCES owners(id) DEFERRABLE INITIALLY DEFERRED)")
    with pytest.raises(sqlite3.IntegrityError):
        with connect() as db:
            db.execute("INSERT INTO notes VALUES ('lost')")
            db.execute("INSERT INTO pets VALUES (1)")  # 커밋할 때 외래 키 검사에 걸린다.
    with connect() as db:
        db.execute("INSERT INTO notes VALUES ('kept')")
    assert notes(connect) == ["kept"]


def test_nested_block_joins_the_outer_transaction(connect):
    def inner():
        with connect() as db:
            db.execute("INSERT INTO notes VALUES ('inner')")

    with pytest.raises(RuntimeError):
        with connect() as db:
            db.execute("INSERT INTO notes VALUES ('outer')")
            inner()
            raise RuntimeError("바깥 실패")
    assert notes(connect) == []
    with connect() as db:
        inner()
        with ThreadPoolExecutor(max_workers=1) as worker:
            # 안쪽 블록이 끝나도 바깥 블록이 끝나기 전에는 다른 스레드에 보이지 않는다.
            assert worker.submit(notes, connect).result(10) == []
    assert notes(connect) == ["inner"]


def test_shortened_lock_wait_does_not_leak_into_the_next_call(connect):
    with connect() as db:
        db.execute("PRAGMA busy_timeout = 50")
    with connect() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


def test_busy_timeout_is_local_to_new_transactions_and_resets_on_error(connect):
    def timeout():
        with connect() as db:
            return db.execute("PRAGMA busy_timeout").fetchone()[0]

    with connect(), busy_timeout(0.2):
        assert timeout() == 30000
    with pytest.raises(RuntimeError), busy_timeout(0.2):
        assert timeout() == 200
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(timeout).result(10) == 30000
        raise RuntimeError
    assert timeout() == 30000


def test_close_leaves_a_single_database_file_and_later_calls_reopen(connect, opened):
    connect.enable_wal()
    with connect() as db:
        db.execute("INSERT INTO notes VALUES ('saved')")
    wal = Path(str(connect.database) + "-wal")
    assert wal.exists()
    connect.close()
    assert not wal.exists()
    with sqlite3.connect(connect.database) as raw:
        assert raw.execute("SELECT text FROM notes").fetchall() == [("saved",)]
    raw.close()
    assert notes(connect) == ["saved"]
    assert opened.count(connect.database) == 2  # 직접 연 확인용 연결과 다시 연 연결


def test_close_requested_inside_a_scope_finishes_transaction_before_closing(connect):
    connect.enable_wal()
    with connect() as db:
        connect.close()
        db.execute("INSERT INTO notes VALUES ('saved')")
    assert not Path(str(connect.database) + "-wal").exists()
    assert notes(connect) == ["saved"]


def test_close_also_closes_connections_other_threads_opened(connect):
    connect.enable_wal()
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(notes, connect).result(10)
        connect.close()
        assert not Path(str(connect.database) + "-wal").exists()
        assert worker.submit(notes, connect).result(10) == []


def test_interrupt_cuts_the_statement_another_thread_is_running(connect):
    started, test_gave_up = Event(), Event()

    def count_until_cut():
        with connect() as db:
            db.set_trace_callback(lambda statement: started.set())
            db.set_progress_handler(test_gave_up.is_set, 1000)
            try:
                db.execute("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT count(*) FROM n").fetchall()
            finally:
                db.set_progress_handler(None, 0)

    with ThreadPoolExecutor(max_workers=1) as worker:
        counting = worker.submit(count_until_cut)
        try:
            assert started.wait(10)
            connect.interrupt()
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                counting.result(10)
        finally:
            test_gave_up.set()
        assert worker.submit(notes, connect).result(10) == []


def test_interrupt_leaves_connections_outside_a_transaction_alone(tmp_path):
    opened_only_by_the_worker = ThreadConnections(tmp_path / "idle.sqlite3")
    wal = Path(str(opened_only_by_the_worker.database) + "-wal")

    def save():
        opened_only_by_the_worker.enable_wal()
        with opened_only_by_the_worker() as db:
            db.execute("CREATE TABLE notes (text TEXT)")
            db.execute("INSERT INTO notes VALUES ('saved')")

    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(save).result(10)
        assert wal.exists()
        opened_only_by_the_worker.interrupt()
        opened_only_by_the_worker.close()
        assert not wal.exists(), "쉬는 연결에 건 interrupt가 닫을 때의 체크포인트를 끊었다"
        opened_only_by_the_worker.interrupt()
        assert worker.submit(notes, opened_only_by_the_worker).result(10) == ["saved"]
    opened_only_by_the_worker.close()


def test_connection_of_a_finished_thread_is_closed_without_waiting_for_gc(connect):
    connect.enable_wal()
    connect.close()  # 작업자만 WAL 연결을 갖게 한다.
    wal = Path(str(connect.database) + "-wal")
    gc.disable()
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            assert worker.submit(notes, connect).result(10) == []
            assert wal.exists()
        assert not wal.exists()
    finally:
        gc.enable()


def test_close_connections_releases_every_owner_of_that_database(tmp_path):
    first, second = ThreadConnections(tmp_path / "a.sqlite3"), ThreadConnections(tmp_path / "a.sqlite3")
    other = ThreadConnections(tmp_path / "b.sqlite3")
    for connect in (first, second, other):
        connect.enable_wal()
        with connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS notes (text TEXT)")
            db.execute("INSERT INTO notes VALUES ('x')")
    close_connections(tmp_path / "a.sqlite3")
    assert not (tmp_path / "a.sqlite3-wal").exists()
    assert (tmp_path / "b.sqlite3-wal").exists()
    other.close()


def test_new_library_uses_wal_and_keeps_it_after_reopening(tmp_path):
    core = open_core(tmp_path / "data/library.sqlite3")
    core.close()
    reopened = open_core(core.database)
    with reopened._connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 1
    reopened.close()


def test_older_library_switches_to_wal_only_after_migrating(tmp_path, monkeypatch):
    database = tmp_path / "data/library.sqlite3"
    database.parent.mkdir()
    frozen_database(database, 2)
    original = database.read_bytes()
    import my_video_manager.backup as backup

    def fail(*args):
        raise OSError("backup disk full")

    with monkeypatch.context() as patch:
        patch.setattr(backup, "backup_before_migration", fail)
        with pytest.raises(OSError, match="disk full") as failure:
            open_core(database)
    assert failure.traceback  # 실패한 코어를 참조하는 동안에도 파일을 옮길 수 있다.
    moved = database.rename(database.with_suffix(".moved"))
    moved.rename(database)
    assert database.read_bytes() == original
    core = open_core(database)
    with core._connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    core.close()


def test_core_reads_what_another_core_on_the_same_library_wrote(tmp_path):
    first = open_core(tmp_path / "data/library.sqlite3")
    second = open_core(first.database)
    first.create_tag("함께 보기")
    assert [tag.name for tag in second.tags()] == ["함께 보기"]
    first.close()
    second.close()


def test_close_during_sql_in_child_process(tmp_path):
    subprocess.run([sys.executable, __file__, str(tmp_path)], check=True, timeout=60)


def stress_close(directory):
    connect = ThreadConnections(directory / "library.sqlite3")
    connect.enable_wal()
    with ThreadPoolExecutor(max_workers=1) as worker:
        for _ in range(12):
            running = Event()

            def query():
                with connect() as db:
                    db.set_progress_handler(lambda: running.set() or 0, 1000)
                    for _ in range(4):
                        row = db.execute("WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL "
                                         "SELECT i+1 FROM seq WHERE i<20000) SELECT max(i) FROM seq").fetchone()
                        assert row[0] == 20000

            result = worker.submit(query)
            assert running.wait(5)
            connect.close()
            result.result(5)
            assert list(directory.iterdir()) == [connect.database]


if __name__ == "__main__":
    stress_close(Path(sys.argv[1]))

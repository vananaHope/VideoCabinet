"""자주 하는 조작의 작업량 예산(#488).

시간은 러너마다 흔들리므로 결정적인 작업량만 센다: 새로 연 DB 연결 수와 시청 표에서 읽은 행 수.
시청 기록이 10배로 늘어도 예산이 그대로여야 한다. 예산을 넘기는 변경은 여기서 실패한다.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3

import pytest

from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.viewing import ViewingSettings


VIDEOS = 12


@dataclass
class Work:
    connections: int = 0
    viewing_rows: int = 0


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 9, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


class Media:
    def read(self, path):
        return MediaInfo(1500, "matroska")

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


@pytest.fixture
def meter(monkeypatch):
    """`with meter() as work:` 안에서 연 연결과 시청 표에서 읽은 행을 센다."""
    connect = sqlite3.connect
    current: list[Work] = []

    class Cursor(sqlite3.Cursor):
        reads_viewings = False

        def execute(self, sql, *args):
            self.reads_viewings = bool(re.search(r"\b(?:from|join)\s+viewings\b", sql, re.I))
            return super().execute(sql, *args)

        def count(self, rows):
            if self.reads_viewings and current:
                current[-1].viewing_rows += rows

        def fetchall(self):
            rows = super().fetchall()
            self.count(len(rows))
            return rows

        def fetchmany(self, *args):
            rows = super().fetchmany(*args)
            self.count(len(rows))
            return rows

        def fetchone(self):
            row = super().fetchone()
            self.count(row is not None)
            return row

        def __next__(self):
            row = super().__next__()
            self.count(1)
            return row

    class Connection(sqlite3.Connection):
        def cursor(self, factory=Cursor):
            return super().cursor(factory)

        def execute(self, sql, *args):
            # Python 3.11부터 Connection.execute는 재정의한 cursor()를 거치지 않는다.
            return self.cursor().execute(sql, *args)

    def metered_connect(*args, **kwargs):
        if current:
            current[-1].connections += 1
        return connect(*args, **{"factory": Connection, **kwargs})

    monkeypatch.setattr(sqlite3, "connect", metered_connect)

    @contextmanager
    def measure():
        current.append(Work())
        try:
            yield current[-1]
        finally:
            current.pop()

    return measure


@pytest.fixture(params=[40, 400], ids=["시청 40건", "시청 400건"])
def library(request, tmp_path, meter):
    clock = Clock()
    core = AppCore(media=Media(), clock=clock, database=tmp_path / "data/library.sqlite3",
                   viewing_settings=ViewingSettings(save_interval=5))
    for index in range(VIDEOS):
        path = tmp_path / f"video{index:02d}.mkv"
        path.write_bytes(str(index).encode())
        core.add_file(path)
    ids = [video.id for video in core.videos()]
    # 마지막 영상은 시청 없이 남겨 "한 영상의 시청이 끝남"의 읽기를 한 줄로 고정한다.
    with closing(sqlite3.connect(core.database)) as db, db:
        for index in range(request.param):
            at = (clock.now - timedelta(hours=index + 1)).isoformat()
            db.execute("INSERT INTO viewings (video_id, duration, started_at, updated_at, ended_at, intervals, "
                       "last_position) VALUES (?, 1500, ?, ?, ?, ?, ?)",
                       (ids[index % (VIDEOS - 1)], at, at, at, json.dumps([[0, 60 + index]]), 60 + index))
    core.close()  # 재는 연결로 다시 열게 한다.
    core.library_snapshot()  # 켠 뒤 첫 목록. 여기서 시청 기록을 한 번 읽어 둔다.
    yield core, clock, ids
    core.close()


def test_refreshing_the_library_again_reads_no_viewings(library, meter):
    core, _, _ = library
    with meter() as work:
        core.library_snapshot()
        core.recommendations()
    assert work == Work(connections=0, viewing_rows=0)


def test_refreshing_after_tagging_reads_no_viewings(library, meter):
    core, _, ids = library
    with meter() as work:
        core.add_video_tag(ids[0], "다시 볼 것")
        core.library_snapshot()
    assert work == Work(connections=0, viewing_rows=0)


def test_refreshing_after_watching_reads_only_that_video(library, meter):
    core, clock, ids = library
    with meter() as work:
        core.playback.start(ids[-1], 0)
        clock.now += timedelta(seconds=1)
        core.playback.report(300)
        core.playback.end()
        snapshot = core.library_snapshot()
    assert snapshot.video_statistics[ids[-1]].watched_seconds == 300
    assert work == Work(connections=0, viewing_rows=1)


def test_statistics_read_no_viewings_again(library, meter):
    core, _, _ = library
    with meter() as work:
        dashboard = core.statistics_dashboard(30)
    assert dashboard.period.viewing_count > 0
    assert work == Work(connections=0, viewing_rows=0)


def test_small_reads_and_writes_reuse_the_open_connection(library, meter):
    core, _, ids = library
    with meter() as work:
        core.video(ids[0])
        core.library_details(ids[0])
        core.tags()
        core.watched_folders()
        core.add_video_tag(ids[1], "태그")
        core.rename_video(ids[1], "새 제목")
    assert work == Work(connections=0, viewing_rows=0)


def test_ten_minutes_of_playback_saves_without_reconnecting(library, meter):
    core, clock, ids = library
    with meter() as work:
        core.playback.start(ids[-1], 0)
        for second in range(1, 601):
            clock.now += timedelta(seconds=1)
            core.playback.report(second)
        core.playback.end()
    assert work == Work(connections=0, viewing_rows=0)
    assert core.viewing_status(ids[-1]).resume_point == 600

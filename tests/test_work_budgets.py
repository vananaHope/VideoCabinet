"""자주 하는 조작의 작업량 예산(#488, #496).

시간은 러너마다 흔들리므로 결정적인 작업량만 센다: 새로 연 DB 연결 수, 시청 표에서 읽은 행 수,
다시 들여다본 시청 기록 수, 다시 만든 영상 수.
시청 기록이나 영상이 10배로 늘어도 예산이 그대로여야 한다. 예산을 넘기는 변경은 여기서 실패한다.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
import subprocess
import sys

import pytest

from my_video_manager import viewing
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.library_views import default_options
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


@pytest.fixture
def examined(monkeypatch):
    """`with examined() as seen:` 안에서 다시 들여다본 시청 기록 수를 센다.

    기록을 들여다보는 길은 둘이다: 틀어보기인지 가리는 분류, 그리고 전체 기록 목록을 통째로 꺼내기.
    """
    classify, records = viewing.classify_viewing, viewing.ViewingSnapshot.records
    current: list[list[int]] = []

    def counting_classify(*args):
        for seen in current:
            seen[0] += 1
        return classify(*args)

    def counting_records(self):
        result = records(self)
        for seen in current:
            seen[0] += len(result)
        return result

    monkeypatch.setattr(viewing, "classify_viewing", counting_classify)
    monkeypatch.setattr(viewing.ViewingSnapshot, "records", counting_records)

    @contextmanager
    def measure():
        current.append([0])
        try:
            yield current[-1]
        finally:
            current.pop()

    return measure


def watched_seconds(index):
    return 60 + index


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
                       (ids[index % (VIDEOS - 1)], at, at, at, json.dumps([[0, watched_seconds(index)]]), watched_seconds(index)))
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


def test_showing_recommendations_and_statistics_again_examines_no_viewings(library, examined):
    core, _, _ = library
    first = core.recommendations(), core.statistics_dashboard(30)  # 켠 뒤 처음에만 기록을 영상별로 합쳐 둔다.
    with examined() as seen:
        core.library_snapshot()
        again = core.recommendations(), core.statistics_dashboard(30)
    assert again == first
    assert seen == [0]


def test_watching_one_video_reexamines_only_its_viewings(library, examined):
    core, clock, ids = library
    core.recommendations(), core.statistics_dashboard(30)
    before = core.statistics_dashboard(30).period.viewing_count
    with examined() as seen:
        core.playback.start(ids[-1], 0)
        clock.now += timedelta(seconds=1)
        core.playback.report(300)
        core.playback.end()
        core.recommendations()
        dashboard = core.statistics_dashboard(30)
    assert dashboard.period.viewing_count == before + 1
    # 그 영상의 기록 1건을 두 번 본다: 상태·수치 요약에 한 번, 추천과 통계가 함께 쓰는 값에 한 번.
    assert seen == [2]


def test_folder_resumes_come_from_the_snapshot_without_reading_or_examining_viewings(library, meter, examined, tmp_path):
    core, _, ids = library
    core.add_watched_folder(tmp_path)
    index = core.library_view_index()
    glance_below = core.videos()[0].duration * ViewingSettings().abandoned_ratio
    newest_counted = next(number for number in range(VIDEOS * 4) if watched_seconds(number) >= glance_below)
    with meter() as work, examined() as seen:
        resumes = core.library_folder_resumes(default_options(), index=index)
        core.library_folder_resumes({**default_options(), "query": "video", "viewing": "abandoned"}, index=index)
    assert [(resume["kind"], resume["video"]) for resume in resumes] == [("resume", ids[newest_counted % (VIDEOS - 1)])]
    assert work == Work(connections=0, viewing_rows=0)
    assert seen == [0]


def test_folder_resumes_after_watching_read_only_that_video(library, meter, tmp_path):
    core, clock, ids = library
    core.add_watched_folder(tmp_path)
    with meter() as work:
        core.playback.start(ids[-1], 0)
        clock.now += timedelta(seconds=1)
        core.playback.report(300)
        core.playback.end()
        resumes = core.library_folder_resumes(default_options(), index=core.library_view_index(core.library_snapshot()))
    assert [(resume["video"], resume["resume_point"]) for resume in resumes] == [(ids[-1], 300)]
    assert work == Work(connections=0, viewing_rows=1)


@pytest.mark.parametrize("count", [12, 120], ids=["영상 12개", "영상 120개"])
def test_refreshing_the_library_rebuilds_only_changed_videos(tmp_path, count):
    core = AppCore(media=Media(), clock=Clock(), database=tmp_path / "data/library.sqlite3")
    try:
        for index in range(count):
            path = tmp_path / f"video{index:03d}.mkv"
            path.write_bytes(str(index).encode())
            core.add_file(path)
        built = {video.id: video for video in core.library_snapshot().videos}

        def rebuilt():
            return [video.id for video in core.library_snapshot().videos if video is not built[video.id]]

        assert rebuilt() == []
        renamed = next(iter(built))
        core.rename_video(renamed, "새 제목")
        assert rebuilt() == [renamed]
        assert core.video(renamed).title == "새 제목"
        assert {video.id: video.title for video in core.library_snapshot().videos}[renamed] == "새 제목"
    finally:
        core.close()


def test_changes_made_by_another_process_show_on_the_next_refresh(library, examined):
    core, clock, ids = library
    core.recommendations(), core.statistics_dashboard(30)
    built = {video.id: video for video in core.library_snapshot().videos}
    before = core.statistics_dashboard(30).period
    at = (clock.now - timedelta(minutes=5)).isoformat()
    # 다른 프로세스가 영상 하나의 제목과 위치를 바꾸고, 아직 안 본 영상의 시청 하나를 남긴다.
    subprocess.run([sys.executable, "-c", """
import json, sqlite3, sys
database, renamed, moved, watched, at = sys.argv[1:]
db = sqlite3.connect(database, timeout=30)
with db:
    db.execute("UPDATE videos SET title = '밖에서 바꾼 제목' WHERE id = ?", (renamed,))
    db.execute("UPDATE locations SET mtime_ns = mtime_ns + 1 WHERE video_id = ?", (moved,))
    db.execute("INSERT INTO viewings (video_id, duration, started_at, updated_at, ended_at, intervals, last_position) "
               "VALUES (?, 1500, ?, ?, ?, ?, 1400)", (watched, at, at, at, json.dumps([[0, 1400]])))
db.close()
""", str(core.database), str(ids[0]), str(ids[1]), str(ids[-1]), at], check=True)
    with examined() as seen:
        snapshot = core.library_snapshot()
        period = core.statistics_dashboard(30).period
        core.recommendations()
    videos = {video.id: video for video in snapshot.videos}
    assert videos[ids[0]].title == "밖에서 바꾼 제목"
    assert videos[ids[1]].locations[0].mtime_ns == built[ids[1]].locations[0].mtime_ns + 1
    assert sorted(video.id for video in snapshot.videos if video is not built[video.id]) == sorted(ids[:2])
    assert snapshot.statuses[ids[-1]].finished
    assert period.viewing_count == before.viewing_count + 1
    assert period.watched_seconds == before.watched_seconds + 1400
    assert seen == [2]  # 새 시청 1건만 다시 본다.

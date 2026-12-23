"""자주 하는 조작이 코어에서 얼마나 걸리는지 잰다(#488).

가짜 미디어로 합성 라이브러리(영상·시청 기록 수 지정)를 만들고 조작마다 걸린 시간과 새로 연 DB 연결 수를 찍는다.
ffprobe·썸네일 캡처는 빠지므로 검사 시간은 DB와 파일 지문 읽기의 몫만 보여 준다. 화면(Qt·웹 셸)은 재지 않는다.

    .venv/Scripts/python.exe scripts/measure_core_latency.py --videos 5000 --viewings 50000
"""

import argparse
from datetime import datetime, timedelta, timezone
from itertools import cycle
import json
from pathlib import Path
import random
import shutil
import sqlite3
import sys
import tempfile
import time

from my_video_manager.core import AppCore, MediaInfo


class FakeMedia:
    def read(self, path):
        return MediaInfo(1500, "matroska")

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


class Meter:
    """sqlite3.connect를 감싸 새로 연 연결을 세고, 조작마다 한 줄씩 찍는다."""

    def __init__(self):
        self.connections = 0
        connect = sqlite3.connect

        def counting(*args, **kwargs):
            self.connections += 1
            return connect(*args, **kwargs)

        sqlite3.connect = counting

    def run(self, label, operation, *, repeat=1):
        self.connections = 0
        started = time.perf_counter()
        for _ in range(repeat):
            result = operation()
        elapsed = (time.perf_counter() - started) / repeat * 1000
        print(f"{label:<34}{elapsed:>10.1f} ms{self.connections / repeat:>10.1f}")
        return result


def make_files(folder: Path, count: int) -> None:
    for index in range(count):
        path = folder / f"series{index % 50:02d}" / f"Show {index % 50:02d} - {index:05d}.mkv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"video-{index}".encode() * 50)


def add_viewings(database: Path, video_ids, count: int, now: datetime) -> None:
    choose = random.Random(488)
    rows = []
    for _ in range(count):
        at = (now - timedelta(minutes=choose.randrange(1, 500_000))).isoformat()
        start = choose.uniform(0, 600)
        end = start + choose.uniform(10, 800)
        rows.append((choose.choice(video_ids), 1500.0, at, at, at, json.dumps([[start, end]]), end))
    db = sqlite3.connect(database)
    try:
        with db:
            db.executemany("INSERT INTO viewings (video_id, duration, started_at, updated_at, ended_at, intervals, "
                           "last_position) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    finally:
        db.close()


def main() -> None:
    sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--videos", type=int, default=2000)
    parser.add_argument("--viewings", type=int, default=50000)
    parser.add_argument("--root", type=Path, help="영상과 DB를 둘 폴더(기본: 임시 폴더). 끝나면 만든 하위 폴더를 지운다.")
    arguments = parser.parse_args()
    if arguments.videos < 1:
        parser.error("--videos는 1 이상이어야 합니다.")
    core = None
    root = Path(tempfile.mkdtemp(prefix="mvm-latency-", dir=arguments.root))
    now = [datetime(2026, 12, 9, tzinfo=timezone.utc)]
    database = root / "data" / "library.sqlite3"
    meter = Meter()

    def open_core():
        return AppCore(media=FakeMedia(), clock=lambda: now[0], database=database)

    try:
        make_files(root / "watched", arguments.videos)
        print(f"영상 {arguments.videos}개, 시청 기록 {arguments.viewings}건: {root}")
        print(f"{'조작':<34}{'시간':>13}{'새 연결':>8}")
        core = meter.run("새 라이브러리로 코어 준비", open_core)
        core.set_minimum_duration(0)
        core.add_watched_folder(root / "watched")
        meter.run("첫 검사", core.scan)
        meter.run("바뀐 것 없는 다시 검사", core.scan)
        video_ids = [video.id for video in core.videos()]
        core.close()
        add_viewings(database, video_ids, arguments.viewings, now[0])
        core = meter.run("기존 라이브러리로 코어 준비", open_core)
        meter.run("켠 뒤 첫 목록", core.library_snapshot)
        meter.run("목록 갱신", core.library_snapshot, repeat=5)
        taken = cycle(video_ids)

        def tag_and_refresh():
            core.add_video_tag(next(taken), "다시 볼 것")
            core.library_snapshot()

        def watch_and_refresh():
            core.playback.start(next(taken), 0)
            now[0] += timedelta(seconds=1)
            core.playback.report(400)
            core.playback.end()
            core.library_snapshot()

        def play_ten_minutes():
            core.playback.start(video_ids[-1], 0)
            for second in range(1, 601):
                now[0] += timedelta(seconds=1)
                core.playback.report(second)
            core.playback.end()

        meter.run("태그 붙이고 목록 갱신", tag_and_refresh, repeat=5)
        meter.run("시청 끝내고 목록 갱신", watch_and_refresh, repeat=5)
        # 추천과 통계는 켠 뒤 처음 한 번만 시청 기록 전체를 훑으므로 처음과 그 뒤를 따로 잰다(#496).
        meter.run("추천 줄(켠 뒤 처음)", core.recommendations)
        meter.run("추천 줄", core.recommendations, repeat=3)
        meter.run("통계 화면(30일, 켠 뒤 처음)", lambda: core.statistics_dashboard(30))
        meter.run("통계 화면(30일)", lambda: core.statistics_dashboard(30), repeat=3)
        meter.run("영상 하나 읽기", lambda: core.video(video_ids[0]), repeat=50)
        meter.run("상세 패널", lambda: core.library_details(video_ids[0]), repeat=50)
        meter.run("태그 목록", core.tags, repeat=50)
        meter.run("태그 붙이기", lambda: core.add_video_tag(next(taken), "태그"), repeat=50)
        meter.run("10분 재생의 위치 저장", play_ten_minutes)
        meter.run("제목 검색", lambda: core.search("show 03"), repeat=5)
    finally:
        if core is not None:
            core.close()
        shutil.rmtree(root)


if __name__ == "__main__":
    main()

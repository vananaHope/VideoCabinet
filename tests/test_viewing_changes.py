"""시청이 바뀐 영상만 다시 읽는 요약이 전체를 다시 계산한 것과 같은지 견준다."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import random
import sqlite3

import pytest

from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.statistics import video_viewing_statistics
from my_video_manager.viewing import ViewingSettings
from legacy_schema import replace_with_frozen


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 9, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


class Media:
    def read(self, path):
        return MediaInfo(100, "matroska")

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


SETTINGS = ViewingSettings(save_interval=3)


def open_core(database, clock):
    return AppCore(media=Media(), clock=clock, database=database, viewing_settings=SETTINGS)


@pytest.fixture
def library(tmp_path):
    clock = Clock()
    core = open_core(tmp_path / "data/library.sqlite3", clock)
    for index in range(6):
        path = tmp_path / f"video{index}.mkv"
        path.write_bytes(str(index).encode())
        core.add_file(path)
    yield core, clock, [video.id for video in core.videos()]
    core.close()


def watch(core, clock, video_id, seconds, *, start=0):
    core.playback.start(video_id, start)
    clock.now += timedelta(seconds=1)
    core.playback.report(start + seconds)
    core.playback.end()


def assert_matches_full_recalculation(core):
    """요약을 영상별 조회(읽어 둔 기록을 쓰지 않는 경로)로 다시 계산한 값과 견준다."""
    snapshot = core.library_snapshot()
    video_ids = [video.id for video in snapshot.videos]
    viewings = [viewing for video_id in video_ids for viewing in core.viewings(video_id)]
    assert snapshot.statuses == {video_id: core.viewing_status(video_id) for video_id in video_ids}
    assert snapshot.video_statistics == video_viewing_statistics(viewings, video_ids, SETTINGS)
    expected = sorted((viewing.id, viewing.video_id, viewing.played_seconds, viewing.counted_seconds,
                       viewing.last_position) for viewing in viewings)
    assert [(record.id, record.video_id, record.played_seconds, record.counted_seconds, record.last_position)
            for record in snapshot.viewing_records] == expected


def test_summary_follows_each_change_without_rereading_everything(library):
    core, clock, (a, b, c, *_) = library
    assert_matches_full_recalculation(core)
    watch(core, clock, a, 95)
    assert_matches_full_recalculation(core)
    assert core.library_snapshot().statuses[a].finished
    watch(core, clock, b, 30)
    watch(core, clock, a, 2)
    assert_matches_full_recalculation(core)
    assert core.library_snapshot().statuses[b].abandoned


def test_summary_includes_unsaved_progress_while_playing_and_the_saved_result_after(library):
    core, clock, (a, b, *_) = library
    watch(core, clock, a, 20)
    core.library_snapshot()
    core.playback.start(a, 0)
    clock.now += timedelta(seconds=1)
    core.playback.report(95)  # 저장 간격 전이라 DB에는 아직 없다.
    playing = core.library_snapshot()
    assert playing.statuses[a].finished and playing.video_statistics[a].watched_seconds == 115
    assert_matches_full_recalculation(core)
    core.playback.end()
    assert core.library_snapshot().video_statistics[a].watched_seconds == 115
    assert_matches_full_recalculation(core)


def test_summary_matches_full_recalculation_after_random_changes(library):
    core, clock, video_ids = library
    choose = random.Random(20261209)
    for step in range(120):
        action = choose.choice(["watch", "watch", "watch", "play", "report", "skip", "end", "edit", "move", "delete"])
        video_id = choose.choice(video_ids)
        clock.now += timedelta(seconds=choose.choice([1, 2, 5]))
        session = core.playback.session
        if action == "watch" and session is None:
            watch(core, clock, video_id, choose.uniform(1, 99), start=choose.uniform(0, 1))
        elif action == "play":
            core.playback.start(video_id, choose.uniform(0, 50))
        elif action == "report" and session is not None:
            core.playback.report(choose.uniform(0, 100), seeked=choose.random() < 0.3)
        elif action == "skip" and session is not None:
            core._viewings.skip(next(iter(core._viewings._active)), 0, choose.uniform(1, 30))
        elif action == "end":
            core.playback.end()
        elif core.playback.session is None:
            # 시청 저장소를 거치지 않고 다른 연결로 표를 직접 고친다.
            with closing(sqlite3.connect(core.database)) as db, db:
                row = db.execute("SELECT id FROM viewings ORDER BY random() LIMIT 1").fetchone()
                if row is None:
                    continue
                if action == "edit":
                    end = choose.uniform(1, 100)
                    db.execute("UPDATE viewings SET intervals=?, last_position=? WHERE id=?",
                               (json.dumps([[0, end]]), end, row[0]))
                elif action == "move":
                    db.execute("UPDATE viewings SET video_id=? WHERE id=?", (video_id, row[0]))
                else:
                    db.execute("DELETE FROM viewings WHERE id=?", (row[0],))
        if step % 3 == 0:
            assert_matches_full_recalculation(core)
    core.playback.end()
    assert_matches_full_recalculation(core)


@pytest.mark.parametrize("replace_row", [False, True])
def test_viewing_reinserted_under_a_reused_id_is_reread(library, replace_row):
    core, clock, (a, b, *_) = library
    watch(core, clock, a, 95)
    core.library_snapshot()
    with closing(sqlite3.connect(core.database)) as db, db:
        row = db.execute("SELECT * FROM viewings").fetchone()
        if not replace_row:
            db.execute("DELETE FROM viewings")
        # 같은 ID가 다른 영상의 짧은 시청으로 다시 쓰인다.
        db.execute("INSERT OR REPLACE INTO viewings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (row[0], b, row[2], row[3], row[4], row[5], "[[0, 3]]", 3.0, "[]"))
    snapshot = core.library_snapshot()
    assert not snapshot.statuses[a].finished and snapshot.video_statistics[a].viewing_count == 0
    assert [record.video_id for record in snapshot.viewing_records] == [b]
    assert_matches_full_recalculation(core)


def test_summary_sees_viewings_another_core_recorded(library):
    core, clock, (a, b, *_) = library
    core.library_snapshot()
    other = open_core(core.database, clock)
    watch(other, clock, b, 95)
    assert core.library_snapshot().statuses[b].finished
    assert_matches_full_recalculation(core)
    other.close()


def test_library_without_change_marks_gets_them_on_opening(library):
    core, clock, (a, b, *_) = library
    watch(core, clock, a, 95)
    replace_with_frozen(core.database, 17)  # 시청 변경 표식이 없던 버전의 DB
    with closing(sqlite3.connect(core.database)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='viewing_changes'").fetchone()
    reopened = open_core(core.database, clock)
    assert reopened.library_snapshot().statuses[a].finished
    watch(reopened, clock, b, 95)
    snapshot = reopened.library_snapshot()
    assert snapshot.statuses[a].finished and snapshot.statuses[b].finished
    assert_matches_full_recalculation(reopened)
    reopened.close()


def test_rolled_back_viewing_change_is_not_remembered(library):
    core, clock, (a, b, *_) = library
    watch(core, clock, a, 20)
    core.library_snapshot()
    with pytest.raises(RuntimeError):
        with core._connect() as db:
            db.execute("UPDATE viewings SET intervals='[[0, 99]]', last_position=99")
            assert core.viewing_status_map()[a].finished  # 같은 연결은 커밋 전 내용을 읽는다.
            raise RuntimeError("되돌리기")
    assert not core.library_snapshot().statuses[a].finished
    assert_matches_full_recalculation(core)


def test_changes_made_with_a_conflict_clause_are_still_noticed(library):
    core, clock, (a, b, *_) = library
    watch(core, clock, a, 20)
    core.library_snapshot()
    with closing(sqlite3.connect(core.database)) as db, db:
        db.execute("UPDATE OR IGNORE viewings SET intervals='[[0, 99]]', last_position=99")
        db.execute("INSERT OR IGNORE INTO viewings (video_id, duration, started_at, updated_at, ended_at, intervals, "
                   "last_position) SELECT ?, duration, started_at, updated_at, ended_at, intervals, last_position "
                   "FROM viewings", (b,))
    snapshot = core.library_snapshot()
    assert snapshot.statuses[a].finished and snapshot.statuses[b].finished
    assert_matches_full_recalculation(core)

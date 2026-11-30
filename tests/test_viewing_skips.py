"""건너뛴 구간과 다 본 영상(#444): 오프닝·엔딩 건너뛰기로 넘긴 구간은 다 봄 판정에 들어가고 시청 시간에는 들어가지 않는다.

주 이음새는 AppCore다. core.playback으로 재생을 흉내 내고 시청 상태·통계를 본다.
"""
import sqlite3
from contextlib import closing
from datetime import timezone

import pytest

from legacy_schema import replace_with_frozen
from my_video_manager.library import LIBRARY_DB_VERSION
from my_video_manager.segments import SegmentKind
from my_video_manager.series import next_episode
from test_backup import apply
from test_series_segments import series  # noqa: F401

OPENING, ENDING = SegmentKind.OPENING, SegmentKind.ENDING


def play(core, video_id, *, skip):
    """오프닝(0~90초)과 엔딩(1310~1400초)을 건너뛰기(skip) 또는 일반 탐색으로 넘기며 1400초짜리 화를 본다."""
    core.switch_to(video_id, start=0)
    core.playback.report(10)
    if skip:
        assert core.skip_segment().end == 90
    core.playback.report(90, seeked=True)
    for position in range(100, 1321, 10):
        core.playback.report(position)
    if skip:
        assert core.skip_segment().reaches_end
    core.playback.report(1400, seeked=True)
    core.end_playback()


@pytest.fixture
def marked(series):  # noqa: F811
    core, open_core, _, episodes, _ = series
    core.apply_series_segments(episodes[0], {OPENING: (0, 90), ENDING: (1310, 1400)})
    return core, open_core, episodes


def test_skipping_opening_and_ending_finishes_the_viewing_without_adding_watch_time(marked):
    core, _, (first, second, _) = marked
    play(core, first, skip=True)
    viewing, = core.viewings(first)
    assert viewing.played_seconds == 1240
    assert viewing.skipped == ((10, 90), (1320, 1400))
    assert core.viewing_status(first).finished
    assert next_episode(core.series_for_video(first).video_ids, core.viewing_status_map()) == second
    assert core.video_viewing_statistics()[first].watched_seconds == 1240
    period = core.viewing_statistics(7, tz=timezone.utc)
    assert (period.watched_seconds, period.viewing_count) == (1240, 1)


def test_passing_the_same_segments_by_ordinary_seeking_is_judged_as_before(marked):
    core, _, (first, _, _) = marked
    play(core, first, skip=False)
    viewing, = core.viewings(first)
    assert (viewing.played_seconds, viewing.skipped) == (1240, ())
    status = core.viewing_status(first)
    assert not status.finished and status.abandoned


def test_overlapping_skipped_and_played_ranges_never_count_past_the_whole_video(marked):
    core, _, (first, _, _) = marked
    core.switch_to(first, start=0)
    for position in range(10, 1401, 10):
        core.playback.report(position)
    core.playback.report(20, seeked=True)  # 다 본 뒤 오프닝 안으로 돌아가 건너뛴다.
    core.skip_segment()
    core.end_playback()
    viewing, = core.viewings(first)
    assert viewing.played_seconds == 1400 and viewing.skipped == ((20, 90),)
    assert viewing.counted_seconds == 1400 and viewing.played_ratio == 1


def test_skipped_ranges_survive_restart_and_backup_restore(marked, tmp_path):
    core, open_core, (first, second, _) = marked
    play(core, first, skip=True)
    archive = core.create_backup(tmp_path / "skips.zip")
    play(core, second, skip=False)
    reopened = open_core()
    assert reopened.viewings(first)[0].skipped == ((10, 90), (1320, 1400))
    reopened.request_backup_restore(archive.path)
    assert apply(reopened.database).status == "applied"
    restored = open_core()
    assert restored.viewings(first)[0].skipped == ((10, 90), (1320, 1400))
    assert restored.viewing_status(first).finished and restored.viewings(second) == ()


def test_backup_during_playback_keeps_the_unsaved_skipped_range(marked, tmp_path):
    core, open_core, (first, _, _) = marked
    core.switch_to(first, start=0)
    core.playback.report(10)
    core.skip_segment()  # 저장 주기 전이라 건너뛴 구간은 아직 메모리에만 있다.
    archive = core.create_backup(tmp_path / "playing.zip")
    core.end_playback()
    reopened = open_core()
    reopened.request_backup_restore(archive.path)
    assert apply(reopened.database).status == "applied"
    assert open_core().viewings(first)[0].skipped == ((10, 90),)


def test_v15_library_migrates_existing_viewings_without_skipped_ranges(marked):
    core, open_core, (first, second, _) = marked
    play(core, first, skip=False)
    replace_with_frozen(core.database, 15)
    with closing(sqlite3.connect(core.database)) as db:
        assert "skipped" not in [row[1] for row in db.execute("PRAGMA table_info(viewings)")]
    upgraded = open_core()
    assert upgraded.inspect_backup(upgraded.automatic_backups()[0]).db_version == 15
    assert upgraded.create_backup(core.database.parent / "now.zip").metadata.db_version == LIBRARY_DB_VERSION
    viewing, = upgraded.viewings(first)
    assert (viewing.played_seconds, viewing.skipped) == (1240, ())
    assert upgraded.viewing_status(first).abandoned
    play(upgraded, second, skip=True)
    assert upgraded.viewing_status(second).finished

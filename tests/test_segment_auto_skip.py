"""오프닝·엔딩 자동 건너뛰기(#445): 시리즈마다(시리즈 밖 영상은 영상마다) 켜면 재생으로 구간에 들어설 때 자동으로 넘기고,
직후 몇 초는 되돌리기를 받는다. 주 이음새는 AppCore다(선례: 모아보기 자동 전환 테스트처럼 위치 보고 뒤 판단을 부른다).
"""
import pytest

from legacy_schema import replace_with_frozen
from my_video_manager.core import Command, CommandType
from my_video_manager.library import LIBRARY_DB_VERSION
from my_video_manager.segments import SegmentKind
from test_backup import apply
from test_series_segments import series  # noqa: F401

OPENING, ENDING = SegmentKind.OPENING, SegmentKind.ENDING


@pytest.fixture
def auto(series):  # noqa: F811
    """1~3화에 오프닝 60~150초, 엔딩 1310~1400초(1·2화, 3화는 끝 기준)를 정하고 시리즈 자동 건너뛰기를 켠다."""
    core, open_core, _, episodes, other = series
    core.apply_series_segments(episodes[0], {OPENING: (60, 150), ENDING: (1310, 1400)})
    core.set_segment_auto_skip(episodes[0], True)
    return core, open_core, episodes, other


def report(core, *positions, seeked=False):
    """위치 보고와 그 뒤 자동 건너뛰기 판단(화면이 위치 동기화마다 하는 일)."""
    due = None
    for position in positions:
        core.playback.report(position, seeked=seeked)
        due = core.auto_skip_due() or due
    return due


def test_auto_skip_is_off_by_default_and_follows_the_series_setting(series):  # noqa: F811
    core, _, _, (first, second, third), other = series
    assert [core.segment_auto_skip(video) for video in (first, other)] == [False, False]
    core.set_segment_auto_skip(second, True)
    assert [core.segment_auto_skip(video) for video in (first, second, third, other)] == [True, True, True, False]
    core.set_segment_auto_skip(other, True)
    core.set_segment_auto_skip(third, False)
    assert [core.segment_auto_skip(video) for video in (first, other)] == [False, True]


def test_entering_a_segment_by_playback_skips_to_its_end_once(auto):
    core, _, (first, _, _), _ = auto
    core.switch_to(first, start=0)
    assert report(core, 30, 50) is None
    skip = report(core, 61)
    assert (skip.kind, skip.end, skip.action, skip.status) == (OPENING, 150, "auto", "오프닝 자동으로 건너뜀")
    assert report(core, 150, seeked=True) is None
    # 다시 오프닝 앞으로 돌아가 재생으로 들어서도 이번 재생에서는 다시 넘기지 않는다(단추만 보인다).
    assert report(core, 50, seeked=True) is None
    assert report(core, 70) is None and core.segment_skip().action == "skip"
    core.end_playback()
    assert core.viewings(first)[0].skipped == ((61, 150),)


def test_seeking_into_a_segment_does_not_auto_skip_until_it_is_left(auto):
    core, _, (first, _, _), _ = auto
    core.switch_to(first, start=200)
    assert report(core, 1320, seeked=True) is None
    assert report(core, 1330, 1340) is None
    assert core.segment_skip().kind == ENDING
    # 구간 밖으로 나갔다가 재생으로 다시 들어서면 넘긴다.
    report(core, 1300, seeked=True)
    skip = report(core, 1311)
    assert skip.kind == ENDING and skip.reaches_end


def test_starting_inside_the_opening_jumps_to_the_main_part(auto):
    core, _, (first, _, _), _ = auto
    core.switch_to(first, start=90)
    skip = core.auto_skip_due()
    assert (skip.kind, skip.end) == (OPENING, 150)
    # 이어볼 위치가 엔딩 안이면 넘기지 않는다(오프닝만 본편 시작으로 넘어간다).
    core.switch_to(first, start=1320)
    assert core.auto_skip_due() is None and report(core, 1330) is None


def test_the_engine_reporting_the_start_position_as_a_seek_keeps_the_opening_due(auto):
    core, _, (first, _, _), _ = auto
    # 엔진은 처음 불러온 자리를 탐색 보고로 한 번 더 보낸다. 그것은 사용자 탐색이 아니다.
    core.switch_to(first, start=90)
    skip = report(core, 90, seeked=True) or report(core, 91)
    assert (skip.kind, skip.end, skip.action) == (OPENING, 150, "auto")
    core.end_playback()
    core.switch_to(first, start=0)
    assert report(core, 0, seeked=True) is None and report(core, 30) is None
    assert report(core, 61).action == "auto"


def test_a_segment_skipped_by_hand_is_not_auto_skipped_again_in_the_same_playback(auto):
    core, _, (first, _, _), _ = auto
    core.switch_to(first, start=0)
    report(core, 30)
    report(core, 100, seeked=True)
    assert core.skip_segment().end == 150
    report(core, 150, seeked=True)
    assert report(core, 30, seeked=True) is None
    assert report(core, 50, 61, 70) is None and core.segment_skip().action == "skip"


def test_undo_right_after_an_auto_skip_returns_to_the_segment_start_and_keeps_it(auto):
    core, _, (first, _, _), _ = auto
    core.switch_to(first, start=0)
    report(core, 30, 61)
    report(core, 150, seeked=True)
    report(core, 152)
    button = core.segment_skip()
    assert (button.action, button.button_label, button.end) == ("undo", "오프닝 되돌리기", 60)
    skip = core.skip_segment()
    assert (skip.action, skip.end, skip.status) == ("undo", 60, "오프닝 되돌림")
    assert report(core, 60, seeked=True) is None
    assert report(core, 70, 80) is None
    assert core.segment_skip().action == "skip"
    core.end_playback()
    assert core.viewings(first)[0].skipped == ()


def test_undo_window_closes_after_a_few_seconds_of_playback(auto):
    core, _, (first, _, _), _ = auto
    core.switch_to(first, start=0)
    report(core, 30, 61)
    report(core, 150, seeked=True)
    report(core, 154)
    assert core.segment_skip().action == "undo"
    report(core, 156)
    assert core.segment_skip() is None and core.skip_segment() is None


def test_auto_skip_is_off_for_other_settings_reels_and_unrecorded_playback(auto):
    core, _, (first, _, _), other = auto
    core.set_segment(other, OPENING, 60, 150)
    core.switch_to(other, start=0)
    assert report(core, 30, 70) is None and core.segment_skip().action == "skip"
    core.end_playback()
    core.playback.start(first, 30, record_viewing=False)
    assert report(core, 70) is None and core.segment_skip() is None
    core.playback.end()


def test_auto_skip_setting_survives_backup_restore_and_migration(auto, tmp_path):
    core, open_core, (first, _, _), other = auto
    archive = core.create_backup(tmp_path / "auto.zip")
    core.set_segment_auto_skip(first, False)
    reopened = open_core()
    reopened.request_backup_restore(archive.path)
    assert apply(reopened.database).status == "applied"
    restored = open_core()
    assert restored.segment_auto_skip(first) and not restored.segment_auto_skip(other)
    replace_with_frozen(restored.database, 16)
    upgraded = open_core()
    assert upgraded.create_backup(core.database.parent / "now.zip").metadata.db_version == LIBRARY_DB_VERSION
    assert not upgraded.segment_auto_skip(first)


def test_range_repeat_holds_auto_skip_until_the_segment_is_left_after_it(auto):
    # 오프닝 안 장면을 구간으로 반복하는 동안 넘기면 반복 구간 밖으로 나가 반복이 꺼지므로 넘기지 않는다.
    core, _, (first, _, _), _ = auto
    core.switch_to(first, start=0)
    for position in (40, 100):
        core.playback.report(position, seeked=True)
        core.execute_highlight_command(Command(CommandType.RANGE_HIGHLIGHT))
    core.playback.report(45, seeked=True)
    assert core.toggle_highlight_repeat().target is None
    assert report(core, 50, 61, 70) is None
    assert core.highlight_repeat is not None
    core.toggle_highlight_repeat()
    assert report(core, 80, 90) is None  # 반복을 끈 자리에서 바로 넘기지 않는다.
    report(core, 50, seeked=True)
    assert report(core, 61).kind == OPENING  # 나갔다가 재생으로 다시 들어서면 넘긴다.

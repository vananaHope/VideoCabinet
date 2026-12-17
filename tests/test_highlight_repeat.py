"""구간 반복: 실제 DB에 만든 구간 하이라이트를 끝날 때마다 처음부터 다시 보는 AppCore의 공개 동작."""
import pytest

from my_video_manager.core import Command, CommandType
from test_line_navigation import REPEAT as LINE_REPEAT, at, setup, transcribe  # noqa: F401  (setup은 fixture)

RANGE = Command(CommandType.RANGE_HIGHLIGHT)
POINT = Command(CommandType.POINT_HIGHLIGHT)


@pytest.fixture
def ranges(setup):  # noqa: F811
    """a 영상에 구간 하이라이트 10~20초, 50~60초와 지점 하이라이트 35초가 있고 재생 중이다."""
    core, media, transcriber, (a, b) = setup
    core.switch_to(a.id, start=0)
    for start, end in ((50, 60), (10, 20)):
        at(core, start)
        core.execute_highlight_command(RANGE)
        at(core, end)
        core.execute_highlight_command(RANGE)
    at(core, 35)
    core.execute_highlight_command(POINT)
    return core, a, b


def toggle(core):
    move = core.toggle_highlight_repeat()
    return move.target, move.status


def test_repeat_returns_to_the_range_start_whenever_its_end_is_reached(ranges):
    core, _, _ = ranges
    at(core, 12)
    assert toggle(core) == (None, "구간 반복 켜짐 1/2")  # 구간 안이면 그 자리에서 이어 본다.
    repeat = core.highlight_repeat
    assert (repeat.index, repeat.total, repeat.start, repeat.end) == (1, 2, 10, 20)
    at(core, 19.9, seeked=False)
    assert core.highlight_repeat_due() is None
    at(core, 20, seeked=False)
    move = core.highlight_repeat_due()
    assert move.target == pytest.approx(10) and move.status is None
    assert core.highlight_repeat_due() is None
    at(core, 10)  # 돌아간 탐색은 구간 안이라 반복이 이어진다.
    at(core, 20.2, seeked=False)
    assert core.highlight_repeat_due().target == pytest.approx(10)
    assert toggle(core) == (None, "구간 반복 꺼짐")
    assert core.highlight_repeat is None
    at(core, 21, seeked=False)
    assert core.highlight_repeat_due() is None


@pytest.mark.parametrize("position, expected", [
    (40, (50, 2)),  # 구간 밖이면 가장 가까운 구간(지점 하이라이트는 대상이 아니다)
    (25, (10, 1)),
    (60, (50, 2)),  # 구간 끝 자리는 구간 밖으로 보고 처음부터 본다.
])
def test_outside_a_range_repeat_starts_at_the_nearest_range(ranges, position, expected):
    core, _, _ = ranges
    at(core, position)
    start, index = expected
    assert toggle(core) == (pytest.approx(start), f"구간 반복 켜짐 {index}/2")
    assert core.highlight_repeat.start == start


def test_seeking_out_of_the_range_turns_repeat_off_but_short_seeks_inside_keep_it(ranges):
    core, _, _ = ranges
    at(core, 15)
    toggle(core)
    at(core, 12)  # `,`처럼 구간 안 짧은 탐색
    assert core.highlight_repeat_due() is None and core.highlight_repeat is not None
    at(core, 80)
    move = core.highlight_repeat_due()
    assert move.target is None and move.status == "구간 반복 꺼짐"
    assert core.highlight_repeat is None
    assert core.highlight_repeat_due() is None


def test_videos_without_ranges_say_so(ranges):
    core, _, b = ranges
    core.switch_to(b.id, start=0)
    assert toggle(core) == (None, "구간 하이라이트가 없습니다")
    assert core.highlight_repeat is None
    at(core, 5)
    core.execute_highlight_command(POINT)
    assert toggle(core) == (None, "구간 하이라이트가 없습니다")


def test_repeat_keeps_its_span_when_the_highlight_is_edited_or_deleted(ranges):
    core, a, _ = ranges
    at(core, 15)
    toggle(core)
    highlight_id = core.highlight_repeat.highlight_id
    core.update_highlight(highlight_id, start=12, end=30, note="")
    at(core, 20, seeked=False)
    assert core.highlight_repeat_due().target == pytest.approx(10)
    core.delete_highlight(highlight_id)
    at(core, 10)
    at(core, 20, seeked=False)
    assert core.highlight_repeat_due().target == pytest.approx(10)


def test_repeat_wins_over_the_end_of_the_video(setup):  # noqa: F811
    core, media, transcriber, (a, _) = setup
    core.switch_to(a.id, start=0)
    at(core, 90)
    core.execute_highlight_command(RANGE)
    at(core, 100)
    core.execute_highlight_command(RANGE)
    at(core, 95)
    toggle(core)
    at(core, 99.95, seeked=False)  # 엔진이 끝을 보고하지 않아도 EOF로 돌아간다.
    assert core.highlight_repeat_due(eof=True).target == pytest.approx(90)
    assert core.highlight_repeat is not None
    toggle(core)
    assert core.highlight_repeat_due(eof=True) is None


def test_line_repeat_and_range_repeat_are_never_on_together(ranges, setup):  # noqa: F811
    core, a, _ = ranges
    transcribe(core, a, setup[2])
    core.switch_to(a.id, start=15)
    toggle(core)
    assert core.execute_line_command(LINE_REPEAT).status == "대사 반복 켜짐 2/4"
    assert core.line_repeat is not None and core.highlight_repeat is None
    assert core.highlight_repeat_due() is None  # 다른 반복이 켜서 끈 것이라 꺼짐 문구를 남기지 않는다.
    toggle(core)
    assert core.highlight_repeat is not None and core.line_repeat is None
    assert core.line_repeat_due() is None


def test_repeat_does_nothing_in_the_highlight_reel(ranges):
    core, _, _ = ranges
    core.start_reel()
    assert toggle(core) == (None, "모아보기에서는 모아보기 반복을 씁니다")
    assert core.highlight_repeat is None


def test_moving_to_another_video_or_ending_playback_turns_repeat_off(ranges):
    core, a, b = ranges
    at(core, 15)
    toggle(core)
    core.switch_to(b.id, start=0)
    assert core.highlight_repeat is None
    core.switch_to(a.id, start=15)
    assert core.highlight_repeat is None
    toggle(core)
    core.end_playback()
    assert core.highlight_repeat is None


def test_repeating_does_not_inflate_watched_time(ranges):
    core, a, _ = ranges
    core.end_playback()
    core.switch_to(a.id, start=10)
    toggle(core)
    for _ in range(5):
        at(core, 20, seeked=False)
        at(core, core.highlight_repeat_due().target)
    core.end_playback()
    viewing = core.viewings(a.id)[-1]
    assert viewing.played_seconds == pytest.approx(10)
    assert not core.viewing_status(a.id).finished


def make_range(core, start, end):
    at(core, start)
    core.execute_highlight_command(RANGE)
    at(core, end)
    core.execute_highlight_command(RANGE)


@pytest.mark.parametrize("position, expected", [
    (20, (20, 30)),  # 붙은 구간의 경계면 거기서 시작하는 구간이다(앞 구간 끝은 그 구간 밖).
    (45, (40, 50)),  # 큰 구간 안에 든 작은 구간에 서 있으면 작은 구간이다.
    (5, (0, 100)),
])
def test_the_innermost_range_holding_the_position_is_repeated(setup, position, expected):  # noqa: F811
    core, _, _, (a, _) = setup
    core.switch_to(a.id, start=0)
    for start, end in ((10, 20), (20, 30), (0, 100), (40, 50)):
        make_range(core, start, end)
    at(core, position)
    target, _ = toggle(core)
    repeat = core.highlight_repeat
    assert target is None and (repeat.start, repeat.end) == expected

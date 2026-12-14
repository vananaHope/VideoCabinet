"""대사 이동·대사 반복(#447): 실제 DB와 가짜 받아쓰기·가짜 OCR로 만든 자막 줄에서 AppCore의 공개 동작."""
from datetime import datetime, timezone

import pytest

from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.onscreen_subtitles import RegionRect
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from test_onscreen_subtitles import FakeMedia, FakeOcr

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
LINES = ((10, 12), (15, 18), (20, 25), (40, 42))
PREVIOUS, NEXT, REPEAT = (Command(CommandType.PREVIOUS_LINE), Command(CommandType.NEXT_LINE),
                          Command(CommandType.TOGGLE_LINE_REPEAT))
LOWER, UPPER = RegionRect(0.1, 0.75, 0.8, 0.2), RegionRect(0.1, 0.05, 0.8, 0.2)


class Transcriber:
    def __init__(self):
        self.lines = LINES

    def transcribe(self, path, language, **kwargs):
        return TranscriberResult("en", tuple(TranscriptSegment(start, end, f"줄 {start}")
                                             for start, end in self.lines), model="large-v3")


@pytest.fixture
def setup(tmp_path):
    folder = tmp_path / "영상"
    folder.mkdir()
    for name in ("a", "b"):
        (folder / f"{name}.mkv").write_bytes(name.encode())
    media, transcriber = FakeMedia(duration=100.0), Transcriber()
    core = AppCore(media=media, clock=lambda: NOW, transcriber=transcriber, ocr_engine=FakeOcr(),
                   database=tmp_path / "data/library.sqlite3")
    core.add_watched_folder(folder)
    core.scan()
    return core, media, transcriber, core.videos()


def transcribe(core, video, transcriber, lines=LINES):
    transcriber.lines = lines
    core.request_subtitles(video.id, "en")
    core.process_next_subtitle()


@pytest.fixture
def lines(setup):
    """a 영상에 받아쓰기 줄 LINES가 있고 15초에서 재생 중이다."""
    core, media, transcriber, (a, b) = setup
    transcribe(core, a, transcriber)
    core.switch_to(a.id, start=0)
    return core, a, b


def at(core, position, *, seeked=True):
    core.playback.report(position, seeked=seeked)


def run(core, command):
    move = core.execute_line_command(command)
    return move.target, move.status


def test_next_line_goes_to_the_first_line_starting_after_the_position_with_a_short_lead(lines):
    core, _, _ = lines
    at(core, 0)
    assert run(core, NEXT) == (pytest.approx(9.8), "다음 대사 ▶ 1/4")
    at(core, 16)
    assert run(core, NEXT) == (pytest.approx(19.8), "다음 대사 ▶ 3/4")


def test_lines_follow_the_subtitle_delay_set_for_the_video(lines):
    core, a, _ = lines
    for _ in range(20):
        core.execute_subtitle_delay_command(a.id, Command(CommandType.CHANGE_SUBTITLE_DELAY, 0.1))
    # 자막을 2초 늦췄으므로 화면에 보이는 대사는 12~14, 17~20, 22~27, 42~44초다. 대사 이동도 보이는 자막을 따른다.
    at(core, 0)
    assert run(core, NEXT) == (pytest.approx(11.8), "다음 대사 ▶ 1/4")
    at(core, 16)
    assert run(core, NEXT) == (pytest.approx(16.8), "다음 대사 ▶ 2/4")


def test_previous_line_follows_the_one_second_rule_of_highlight_navigation(lines):
    core, _, _ = lines
    at(core, 17)  # 대사 도중이면 그 대사 처음
    assert run(core, PREVIOUS) == (pytest.approx(14.8), "◀ 이전 대사 2/4")
    at(core, 15.5)  # 막 시작했으면 앞 대사
    assert run(core, PREVIOUS) == (pytest.approx(9.8), "◀ 이전 대사 1/4")
    at(core, 30)  # 빈 자리면 방금 끝난 대사
    assert run(core, PREVIOUS) == (pytest.approx(19.8), "◀ 이전 대사 3/4")


def test_pressing_again_right_after_a_move_keeps_walking_lines(lines):
    core, _, _ = lines
    at(core, 0)
    for expected in (9.8, 14.8, 19.8, 39.8):
        target, _ = run(core, NEXT)
        assert target == pytest.approx(expected)
        at(core, target)  # 엔진이 대사 앞 여유 자리에 도착했다.
    assert run(core, NEXT) == (None, "마지막 대사입니다")
    for expected in (19.8, 14.8, 9.8):
        target, _ = run(core, PREVIOUS)
        assert target == pytest.approx(expected)
        at(core, target)
    assert run(core, PREVIOUS) == (None, "첫 대사입니다")


def test_edges_and_videos_without_lines(lines):
    core, _, b = lines
    at(core, 5)
    assert run(core, PREVIOUS) == (None, "첫 대사입니다")
    at(core, 50)
    assert run(core, NEXT) == (None, "마지막 대사입니다")
    assert core.playback_has_lines()
    core.switch_to(b.id, start=0)
    assert not core.playback_has_lines()
    for command in (PREVIOUS, NEXT, REPEAT):
        assert run(core, command) == (None, "대사가 없습니다")
    assert core.line_repeat is None


def test_line_commands_are_recognised(lines):
    core, _, _ = lines
    assert all(core.is_line_command(command) for command in (PREVIOUS, NEXT, REPEAT))
    assert not core.is_line_command(Command(CommandType.NEXT_HIGHLIGHT))


def test_repeat_returns_to_the_line_start_whenever_its_end_is_reached(lines):
    core, _, _ = lines
    at(core, 21)
    assert run(core, REPEAT) == (None, "대사 반복 켜짐 3/4")
    assert (core.line_repeat.index, core.line_repeat.total) == (3, 4)
    at(core, 24, seeked=False)
    assert core.line_repeat_due() is None
    at(core, 25.3, seeked=False)  # 끝 뒤 짧은 여유까지 들은 뒤 돌아간다.
    move = core.line_repeat_due()
    assert move.target == pytest.approx(19.8) and move.status is None
    assert core.line_repeat_due() is None
    at(core, 19.8)
    at(core, 25.4, seeked=False)
    assert core.line_repeat_due().target == pytest.approx(19.8)
    assert run(core, REPEAT) == (None, "대사 반복 꺼짐")
    assert core.line_repeat is None
    at(core, 26, seeked=False)
    assert core.line_repeat_due() is None


@pytest.mark.parametrize("position, expected", [
    (30, (20, 3)),  # 빈 자리면 방금 끝난 대사
    (5, (10, 1)),   # 앞에 대사가 없으면 첫 대사
])
def test_repeat_target_between_lines(lines, position, expected):
    core, _, _ = lines
    at(core, position)
    start, index = expected
    assert run(core, REPEAT) == (None, f"대사 반복 켜짐 {index}/4")
    if position > start:
        at(core, position + 0.5, seeked=False)
        assert core.line_repeat_due().target == pytest.approx(start - 0.2)
    else:
        at(core, 12.3, seeked=False)
        assert core.line_repeat_due().target == pytest.approx(9.8)


def test_moving_while_repeating_moves_the_repeated_line(lines):
    core, _, _ = lines
    at(core, 16)
    run(core, REPEAT)
    target, status = run(core, NEXT)
    assert target == pytest.approx(19.8) and status == "다음 대사 ▶ 3/4"
    assert core.line_repeat.index == 3
    at(core, target)  # 이동 탐색은 새 반복 구간 안이라 반복이 이어진다.
    assert core.line_repeat_due() is None and core.line_repeat is not None
    at(core, 25.3, seeked=False)
    assert core.line_repeat_due().target == pytest.approx(19.8)
    at(core, 19.8)
    target, _ = run(core, PREVIOUS)
    assert target == pytest.approx(14.8) and core.line_repeat.index == 2
    at(core, target)
    at(core, 18.3, seeked=False)
    assert core.line_repeat_due().target == pytest.approx(14.8)


def test_seeking_out_of_the_repeated_line_turns_repeat_off_but_short_seeks_inside_keep_it(lines):
    core, _, _ = lines
    at(core, 22)
    run(core, REPEAT)
    at(core, 23, seeked=False)
    at(core, 20)  # `,`처럼 대사 안 짧은 탐색
    assert core.line_repeat_due() is None and core.line_repeat is not None
    at(core, 60)  # 진행 막대로 다른 장면
    move = core.line_repeat_due()
    assert move.target is None and move.status == "대사 반복 꺼짐"
    assert core.line_repeat is None
    assert core.line_repeat_due() is None
    at(core, 61, seeked=False)
    assert core.line_repeat_due() is None


def test_repeat_wins_over_the_end_of_the_video(setup):
    core, media, transcriber, (a, _) = setup
    transcribe(core, a, transcriber, lines=((10, 12), (95, 99.9)))
    core.switch_to(a.id, start=96)
    run(core, REPEAT)
    # 반복 구간 끝은 영상 길이로 자른다. 엔진이 끝을 보고하지 않아도 EOF로 돌아간다.
    at(core, 99.95, seeked=False)
    assert core.line_repeat_due(eof=True).target == pytest.approx(94.8)
    assert core.line_repeat is not None
    run(core, REPEAT)
    assert core.line_repeat_due(eof=True) is None


def test_onscreen_lines_are_used_when_there_is_no_transcript_and_regions_are_grouped(setup):
    core, media, _, (a, _) = setup
    media.captions_by_region = {
        LOWER: ((10, 12, "hello"), (20, 22, "bye")),
        UPPER: ((10, 13, "sign"), (30, 31, "title")),
    }
    core.set_onscreen_subtitle_regions(a.id, [(LOWER, "en"), (UPPER, "en")])
    core.process_next_onscreen_subtitle()
    core.switch_to(a.id, start=0)
    assert core.playback_has_lines()
    at(core, 0)
    target, status = run(core, NEXT)
    assert target == pytest.approx(9.8) and status == "다음 대사 ▶ 1/3"
    at(core, target)
    target, status = run(core, NEXT)  # 같은 시각의 두 영역 줄은 한 대사라 두 번 멈추지 않는다.
    assert target == pytest.approx(19.8) and status == "다음 대사 ▶ 2/3"
    at(core, 11)
    run(core, REPEAT)
    at(core, 13.3, seeked=False)  # 묶은 대사의 끝은 가장 늦은 줄의 끝이다.
    assert core.line_repeat_due().target == pytest.approx(9.8)


def test_transcript_lines_win_over_onscreen_lines(setup):
    core, media, transcriber, (a, _) = setup
    media.captions = ((50, 52, "sign"),)
    core.set_onscreen_subtitle_regions(a.id, [(LOWER, "en")])
    core.process_next_onscreen_subtitle()
    transcribe(core, a, transcriber)
    core.switch_to(a.id, start=45)
    assert run(core, NEXT) == (None, "마지막 대사입니다")


def test_navigation_follows_lines_changed_during_playback_but_repeat_keeps_its_span(lines, setup):
    core, a, _ = lines
    transcriber = setup[2]
    at(core, 21)
    run(core, REPEAT)
    transcribe(core, a, transcriber, lines=((10, 12), (30, 33)))  # 다시 받아쓴 줄에는 반복 중인 대사가 없다.
    assert core.line_repeat.index == 3
    at(core, 25.3, seeked=False)
    assert core.line_repeat_due().target == pytest.approx(19.8)
    at(core, 19.8)
    assert run(core, NEXT) == (pytest.approx(29.8), "다음 대사 ▶ 2/2")
    assert core.line_repeat.index == 2


def test_line_commands_do_nothing_in_the_highlight_reel(lines):
    core, a, _ = lines
    at(core, 30)
    core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
    core.start_reel()
    for command in (PREVIOUS, NEXT, REPEAT):
        assert run(core, command) == (None, "모아보기에서는 대사 이동을 쓸 수 없습니다")
    assert core.line_repeat is None


def test_moving_to_another_video_or_ending_playback_turns_repeat_off(lines):
    core, a, b = lines
    at(core, 21)
    run(core, REPEAT)
    core.switch_to(b.id, start=0)
    assert core.line_repeat is None
    core.switch_to(a.id, start=21)
    assert core.line_repeat is None
    run(core, REPEAT)
    core.end_playback()
    assert core.line_repeat is None


def test_repeating_does_not_inflate_watched_time(lines):
    core, a, _ = lines
    at(core, 20)
    run(core, REPEAT)
    for _ in range(5):
        at(core, 25.3, seeked=False)
        target = core.line_repeat_due().target
        at(core, target)
    core.end_playback()
    viewing = core.viewings(a.id)[-1]
    assert viewing.played_seconds == pytest.approx(25.3 - 19.8)
    assert not core.viewing_status(a.id).finished

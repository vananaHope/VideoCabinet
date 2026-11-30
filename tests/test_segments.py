"""오프닝·엔딩 구간: 한 화에서 정하고, 재생 위치에 따라 건너뛰기 단추와 넘어갈 자리를 정한다(#442).

주 이음새는 AppCore다. 실제 SQLite와 가짜 미디어로 라이브러리를 만들고 core.playback으로 재생을 흉내 낸다.
"""
from datetime import datetime, timezone

import pytest

from legacy_schema import replace_with_frozen
from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.library import LIBRARY_DB_VERSION
from my_video_manager.segments import SegmentKind, SegmentOrigin, resolve
from test_backup import apply

OPENING, ENDING = SegmentKind.OPENING, SegmentKind.ENDING


class Media:
    def read(self, path):
        return MediaInfo(1440 if "긴" in path.stem else 1400, "matroska")

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


@pytest.fixture
def library(tmp_path):
    database = tmp_path / "data/library.sqlite3"

    def open_core():
        return AppCore(media=Media(), clock=lambda: datetime(2026, 11, 30, tzinfo=timezone.utc), database=database)

    core = open_core()
    folder = tmp_path / "videos"
    folder.mkdir()
    for title in ("드라마 01화", "드라마 02화 긴"):
        (folder / f"{title}.mkv").write_bytes(title.encode())
    core.add_watched_folder(folder)
    core.scan()
    return core, open_core


def episodes(core):
    return sorted(core.videos(), key=lambda video: video.title)


def at(core, video, position, *, start=0):
    """재생을 시작하고 position까지 이어서 재생한 것처럼 보고한다."""
    if core.playback.session is None or core.playback.session.video_id != video.id:
        core.switch_to(video.id, start=start)
    core.playback.report(position)
    return core.segment_skip()


def test_episode_segments_are_saved_per_kind_and_read_back_in_order(library):
    core, _ = library
    first, second = episodes(core)
    assert core.segments(first.id) == ()
    core.set_segment(first.id, ENDING, 1310, 1400)
    core.set_segment(first.id, OPENING, 60, 150.5)
    assert [(s.kind, s.start, s.end, s.origin) for s in core.segments(first.id)] == [
        (OPENING, 60, 150.5, SegmentOrigin.DIRECT), (ENDING, 1310, 1400, SegmentOrigin.DIRECT)]
    assert core.segments(second.id) == ()
    # 다시 정하면 그 종류만 바뀌고, 지우면 그 종류만 사라진다.
    core.set_segment(first.id, OPENING, 70, 160)
    core.clear_segment(first.id, ENDING)
    assert [(s.kind, s.start, s.end) for s in core.segments(first.id)] == [(OPENING, 70, 160)]


@pytest.mark.parametrize(("start", "end"), [
    (150, 60),  # 끝이 시작보다 앞선다
    (60, 60),  # 길이가 없다
    (-1, 60),  # 영상 앞
    (1350, 1400.5),  # 영상 길이를 넘는다
    (float("nan"), 60),
    ("열", 60),
])
def test_invalid_segment_is_rejected_before_saving(library, start, end):
    core, _ = library
    video = episodes(core)[0]
    core.set_segment(video.id, OPENING, 10, 20)
    with pytest.raises(ValueError):
        core.set_segment(video.id, OPENING, start, end)
    assert [(s.start, s.end) for s in core.segments(video.id)] == [(10, 20)]


def test_ending_is_resolved_from_the_end_and_empty_or_reversed_results_are_not_applied():
    # 엔딩은 영상 끝에서 거꾸로 센 초다. 길이가 다른 화에도 끝에서 같은 자리다.
    assert resolve(ENDING, 90, 0, 1400) == (1310, 1400)
    assert resolve(ENDING, 90, 0, 1440) == (1350, 1440)
    assert resolve(OPENING, 60, 150, 1440) == (60, 150)
    # 영상 길이로 자르고, 비거나 뒤집히면 적용하지 않는다.
    assert resolve(OPENING, 60, 150, 100) == (60, 100)
    assert resolve(OPENING, 160, 200, 150) is None
    assert resolve(ENDING, 2000, 1500, 1400) is None


def test_skip_button_appears_only_inside_a_segment(library):
    core, _ = library
    video = episodes(core)[0]
    core.set_segment(video.id, OPENING, 60, 150)
    core.set_segment(video.id, ENDING, 1310, 1380)
    assert at(core, video, 30) is None
    skip = at(core, video, 60)
    assert (skip.kind, skip.end, skip.reaches_end, skip.button_label) == (OPENING, 150, False, "오프닝 건너뛰기")
    assert at(core, video, 149.9).kind == OPENING
    assert at(core, video, 150) is None  # 구간 끝에서는 사라진다.
    assert at(core, video, 700) is None
    skip = at(core, video, 1320)
    assert (skip.kind, skip.end, skip.reaches_end, skip.status) == (ENDING, 1380, False, "엔딩 건너뜀")
    assert at(core, video, 1390) is None


def test_skip_command_gives_the_segment_end_inside_and_nothing_outside(library):
    core, _ = library
    video = episodes(core)[0]
    core.set_segment(video.id, OPENING, 60, 150)
    at(core, video, 100)
    skip = core.skip_segment()
    assert (skip.kind, skip.start, skip.end) == (OPENING, 60, 150)
    core.playback.report(150, seeked=True)
    assert core.skip_segment() is None
    assert core.segment_skip() is None


def test_ending_up_to_the_video_end_reaches_the_end(library):
    core, _ = library
    video = episodes(core)[0]
    core.set_segment(video.id, ENDING, 1310, 1400)
    skip = at(core, video, 1320)
    assert (skip.end, skip.reaches_end) == (1400, True)


def test_starting_inside_a_segment_shows_the_button(library):
    core, _ = library
    video = episodes(core)[0]
    core.set_segment(video.id, OPENING, 0, 90)
    core.switch_to(video.id, start=0)
    assert core.segment_skip().kind == OPENING


def test_saved_segment_applies_to_the_current_playback_at_once(library):
    core, _ = library
    video = episodes(core)[0]
    at(core, video, 100)
    assert core.segment_skip() is None
    core.set_segment(video.id, OPENING, 60, 150)
    assert core.segment_skip().kind == OPENING
    core.clear_segment(video.id, OPENING)
    assert core.segment_skip() is None


def test_other_episode_has_no_button(library):
    core, _ = library
    first, second = episodes(core)
    core.set_segment(first.id, OPENING, 60, 150)
    assert at(core, second, 100) is None
    assert core.skip_segment() is None


def test_reel_and_unrecorded_playback_have_no_skip(library):
    core, _ = library
    video = episodes(core)[0]
    core.set_segment(video.id, OPENING, 60, 150)
    core.playback.start(video.id, 100, record_viewing=False)
    assert core.segment_skip() is None and core.skip_segment() is None
    core.playback.end()
    core.switch_to(video.id, start=100)
    core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
    core.end_playback()
    current = core.start_reel()
    assert current.video_id == video.id and 60 <= current.start < 150
    assert core.segment_skip() is None and core.skip_segment() is None


def test_skip_command_has_a_default_key_that_other_defaults_do_not_use(library):
    core, _ = library
    row = next(row for row in core.key_bindings() if row.command.kind == CommandType.SKIP_SEGMENT)
    assert row.label == "오프닝·엔딩 건너뛰기"
    assert row.keys == row.default_keys == ("S",)
    others = [key for other in core.key_bindings() if other.command != row.command for key in other.default_keys]
    assert "S" not in others
    assert core.command_for_key("S") == Command(CommandType.SKIP_SEGMENT)


def test_segments_survive_restart_and_backup_restore(library, tmp_path):
    core, open_core = library
    video = episodes(core)[0]
    core.set_segment(video.id, OPENING, 60, 150)
    core.set_segment(video.id, ENDING, 1310, 1400)
    archive = core.create_backup(tmp_path / "segments.zip")
    core.clear_segment(video.id, OPENING)
    reopened = open_core()
    assert [s.kind for s in reopened.segments(video.id)] == [ENDING]
    reopened.request_backup_restore(archive.path)
    assert apply(reopened.database).status == "applied"
    restored = open_core()
    assert [(s.kind, s.start, s.end) for s in restored.segments(video.id)] == [
        (OPENING, 60, 150), (ENDING, 1310, 1400)]


def test_v13_library_migrates_with_backup_and_starts_without_segments(library):
    core, open_core = library
    video = episodes(core)[0]
    core.switch_to(video.id, start=0)
    core.playback.report(30)
    core.end_playback()
    replace_with_frozen(core.database, 13)
    upgraded = open_core()
    assert upgraded.inspect_backup(upgraded.automatic_backups()[0]).db_version == 13
    assert upgraded.create_backup(core.database.parent / "now.zip").metadata.db_version == LIBRARY_DB_VERSION == 14
    assert len(upgraded.viewings(video.id)) == 1
    assert upgraded.segments(video.id) == ()
    upgraded.set_segment(video.id, OPENING, 0, 90)
    assert [s.kind for s in upgraded.segments(video.id)] == [OPENING]

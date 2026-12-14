"""자막 시간 맞추기: 영상마다 기억하는 자막 지연과 기본 키. 실제 DB로 AppCore의 공개 동작을 본다."""
from datetime import datetime, timezone

import pytest

from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.subtitle_delay import delay_amount, delay_label

NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)
EARLIER, LATER = Command(CommandType.CHANGE_SUBTITLE_DELAY, -0.1), Command(CommandType.CHANGE_SUBTITLE_DELAY, 0.1)
RESET = Command(CommandType.RESET_SUBTITLE_DELAY)


class Media:
    def read(self, path):
        return MediaInfo(120, "matroska")

    def capture(self, path, destination, seconds):
        pass


def open_core(tmp_path):
    return AppCore(media=Media(), clock=lambda: NOW, database=tmp_path / "data/library.sqlite3")


@pytest.fixture
def videos(tmp_path):
    core = open_core(tmp_path)
    for name in ("a", "b"):
        path = tmp_path / f"{name}.mkv"
        path.write_bytes(name.encode())
        core.add_file(path)
    return core, core.videos()


def test_z_and_x_move_subtitles_earlier_and_later_by_a_tenth_and_reset_has_no_default_key(videos):
    core, _ = videos
    assert core.command_for_key("Z") == EARLIER
    assert core.command_for_key("X") == LATER
    rows = {row.command: row for row in core.key_bindings()}
    assert (rows[EARLIER].label, rows[LATER].label) == ("자막 0.1초 빠르게", "자막 0.1초 늦게")
    assert (rows[RESET].label, rows[RESET].keys) == ("자막 시간 원래대로", ())


def test_delay_is_remembered_per_video_and_survives_restart(tmp_path, videos):
    core, (a, b) = videos
    assert core.subtitle_delay(a.id) == 0
    for _ in range(3):
        delay = core.execute_subtitle_delay_command(a.id, LATER)
    # 0.1을 세 번 더해도 0.30000000000000004가 아니다.
    assert delay == 0.3 and core.subtitle_delay(a.id) == 0.3
    assert core.execute_subtitle_delay_command(b.id, EARLIER) == -0.1
    core.close()
    reopened = open_core(tmp_path)
    assert (reopened.subtitle_delay(a.id), reopened.subtitle_delay(b.id)) == (0.3, -0.1)


def test_moving_back_to_zero_or_resetting_forgets_the_delay(videos):
    core, (a, b) = videos
    core.execute_subtitle_delay_command(a.id, LATER)
    assert core.execute_subtitle_delay_command(a.id, EARLIER) == 0
    core.execute_subtitle_delay_command(b.id, EARLIER)
    core.execute_subtitle_delay_command(b.id, EARLIER)
    assert core.execute_subtitle_delay_command(b.id, RESET) == 0
    with core._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM subtitle_delays").fetchone()[0] == 0


def test_other_commands_are_rejected(videos):
    core, (a, _) = videos
    with pytest.raises(ValueError):
        core.execute_subtitle_delay_command(a.id, Command(CommandType.TOGGLE_SUBTITLES))


def test_existing_custom_z_key_wins_over_the_new_default(tmp_path):
    core = open_core(tmp_path)
    core.settings.set("keys.bindings", {"toggle_mute:0": ["Z"]})
    core.close()
    reopened = open_core(tmp_path)
    assert reopened.command_for_key("Z") == Command(CommandType.TOGGLE_MUTE)
    rows = {row.command: row.keys for row in reopened.key_bindings()}
    assert rows[EARLIER] == () and rows[LATER] == ("X",)


@pytest.mark.parametrize("seconds, amount, label", [
    (0, "", "자막 시간 원래대로"),
    (-0.0, "", "자막 시간 원래대로"),
    (0.30000000000000004, "0.3초 늦게", "자막 0.3초 늦게"),
    (-1.2, "1.2초 빠르게", "자막 1.2초 빠르게"),
])
def test_labels(seconds, amount, label):
    assert (delay_amount(seconds), delay_label(seconds)) == (amount, label)

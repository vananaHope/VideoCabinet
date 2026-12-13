"""시각 표시: 대화상자의 밀리초 시각과 재생 화면의 초 단위 시각."""

import pytest

from my_video_manager.time_display import clock, timestamp


@pytest.mark.parametrize('seconds,expected', [
    (0, "00:00:00"), (59.999, "00:00:59"), (65.432, "00:01:05"), (6480.128, "01:48:00"), (0.9996, "00:00:01"),
])
def test_clock_drops_milliseconds_of_timestamp(seconds, expected):
    assert clock(seconds) == expected
    assert timestamp(seconds).startswith(expected + ".")

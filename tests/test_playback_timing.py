"""재생을 고른 때부터 첫 화면까지의 시간이 앱 로그에 한 번 남는지 확인한다."""
import logging
import sys
from types import SimpleNamespace

from my_video_manager import playback_timing
from my_video_manager.adapters import MpvPlayer
from test_mpv_shutdown import NativePlayer


def test_logs_once_when_the_first_frame_appears(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    native = NativePlayer()
    monkeypatch.setitem(sys.modules, 'mpv', SimpleNamespace(MPV=lambda **kwargs: native))
    MpvPlayer(1)
    monkeypatch.setattr(playback_timing, 'time', SimpleNamespace(perf_counter=lambda: 11.25))
    playback_timing.requested(10.0)  # 열지 못한 영상
    playback_timing.requested(11.0)
    native.events['playback-restart'](None)
    native.events['playback-restart'](None)  # 탐색 뒤의 재개
    assert [record.getMessage() for record in caplog.records] == ['재생 시작 시간: 250ms']

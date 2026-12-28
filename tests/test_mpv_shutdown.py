"""mpv 공개 어댑터가 탐색과 종료 경계에서 늦은 이벤트를 버리는지 확인한다."""
import logging
import sys
import time
from types import SimpleNamespace

from my_video_manager import playback_timing
from my_video_manager.adapters import MpvPlayer


class NativePlayer:
    def __init__(self):
        self.observers = {}
        self.events = {}
        self.time_pos = 0
        self.duration = 120
        self.pause = False
        self.terminated = False

    def property_observer(self, name):
        def register(callback):
            self.observers[name] = callback
            return callback
        return register

    def event_callback(self, *names):
        def register(callback):
            for name in names:
                self.events[name] = callback
            return callback
        return register

    def terminate(self):
        self.observers['time-pos']('time-pos', 119)
        self.observers['eof-reached']('eof-reached', True)
        self.terminated = True


def test_repeat_seek_discards_previous_positions_until_playback_restarts(monkeypatch):
    native = NativePlayer()
    commands = []
    native.command = lambda *args: commands.append(args)
    monkeypatch.setitem(sys.modules, 'mpv', SimpleNamespace(MPV=lambda **kwargs: native))
    player = MpvPlayer(1)
    native.events['playback-restart'](None)
    native.observers['time-pos']('time-pos', 25.4)
    player.seek_to(19.8)
    assert commands == [('seek', 19.8, 'absolute+exact')]
    native.observers['time-pos']('time-pos', 25.5)
    native.observers['eof-reached']('eof-reached', True)
    assert player.take_positions() == () and not player.take_eof()
    native.events['seek'](None)
    native.time_pos = 19.8
    native.events['playback-restart'](None)
    assert player.take_positions() == ((19.8, True),)
    player.close()


def test_stop_unloads_the_file_and_drops_its_reports_until_the_next_file_plays(monkeypatch):
    native = NativePlayer()
    commands = []
    native.command = lambda *args: commands.append(args)
    monkeypatch.setitem(sys.modules, 'mpv', SimpleNamespace(MPV=lambda **kwargs: native))
    player = MpvPlayer(1)
    native.events['playback-restart'](None)
    native.observers['time-pos']('time-pos', 119)
    player.stop()
    native.observers['time-pos']('time-pos', 120)
    native.observers['eof-reached']('eof-reached', True)
    assert commands == [('stop',)]
    assert player.take_positions() == () and not player.take_eof()
    native.events['start-file'](None)
    native.time_pos = 30
    native.events['playback-restart'](None)
    assert player.take_positions() == ((30, True),)
    player.close()


def test_an_engine_that_does_not_measure_leaves_the_start_time_of_the_watched_video_alone(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, 'mpv', SimpleNamespace(MPV=lambda **kwargs: natives.pop()))
    preview_native, native = natives = [NativePlayer(), NativePlayer()]
    player, preview = MpvPlayer(1), MpvPlayer(2)
    preview.measures_start = False
    playback_timing.requested(time.perf_counter())
    with caplog.at_level(logging.INFO):
        preview_native.events['playback-restart'](None)
        assert not caplog.records
        native.events['playback-restart'](None)
        assert len(caplog.records) == 1
    player.close()
    preview.close()


def test_prepare_close_freezes_positions_before_native_shutdown(monkeypatch):
    native = NativePlayer()
    monkeypatch.setitem(sys.modules, 'mpv', SimpleNamespace(MPV=lambda **kwargs: native))
    player = MpvPlayer(1)
    native.events['playback-restart'](None)
    native.observers['time-pos']('time-pos', 40)
    player.prepare_close()
    assert native.pause and not native.terminated
    assert player.take_positions() == ((0, True), (40, False))
    native.observers['time-pos']('time-pos', 90)
    player.close()
    assert native.terminated
    assert player.take_positions() == ()
    assert not player.take_eof()


def test_pause_failure_still_terminates_and_discards_late_reports(monkeypatch):
    class FailedPause(NativePlayer):
        def __setattr__(self, name, value):
            if name == 'pause' and value:
                raise RuntimeError('native core stopped')
            super().__setattr__(name, value)

    native = FailedPause()
    monkeypatch.setitem(sys.modules, 'mpv', SimpleNamespace(MPV=lambda **kwargs: native))
    player = MpvPlayer(1)
    player.prepare_close()
    player.close()
    assert native.terminated
    assert player.take_positions() == ()
    assert not player.take_eof()


def test_only_a_failure_to_open_the_current_file_is_reported(monkeypatch):
    native = NativePlayer()
    commands = []
    native.loadfile = lambda path, mode, **options: commands.append(path)
    native.command = lambda *args: commands.append(args)
    end_file = SimpleNamespace(EOF=0, ABORTED=2, ERROR=4)
    monkeypatch.setitem(sys.modules, 'mpv', SimpleNamespace(
        MPV=lambda **kwargs: native, MpvEventEndFile=end_file,
        ErrorCode=SimpleNamespace(human_readable={0: 'success', -17: 'unrecognized file format'}.get)))
    player = MpvPlayer(1)

    def ended(entry, reason, error=0):
        native.events['end-file'](SimpleNamespace(data=SimpleNamespace(reason=reason, error=error, playlist_entry_id=entry)))
    native.playlist = [{'id': 1, 'filename': 'first.mkv'}]
    assert player.take_current_file_failure() is None
    ended(1, end_file.ERROR, -17)
    native.playlist = [{'id': 2, 'filename': 'second.mkv'}]
    assert player.take_current_file_failure() is None
    ended(2, end_file.ABORTED)
    ended(2, end_file.EOF)
    assert player.take_current_file_failure() is None
    ended(2, end_file.ERROR, -17)
    assert player.take_current_file_failure() == 'unrecognized file format'
    assert player.take_current_file_failure() is None
    ended(2, end_file.ERROR, -17)
    player.close()
    assert player.take_current_file_failure() is None

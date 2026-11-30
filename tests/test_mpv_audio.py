"""MpvPlayer의 소리 어댑터: 앱 값이 mpv 속성·명령으로 옮겨지는지만 본다. 가짜 mpv 모듈을 쓴다."""

import sys
from types import SimpleNamespace

import pytest

from my_video_manager.adapters import LOUDNESS_FILTER_LABEL, MpvPlayer
from my_video_manager.audio import AudioTrack


class FakeMpv:
    created = []

    def __init__(self, **options):
        self.created.append(self)
        self.options = options
        self.commands = []
        self.events = {}
        self.terminated = False
        # 배속의 음높이 보정처럼 앱이 넣지 않은 필터.
        self.af = [{"name": "scaletempo2", "label": None, "enabled": True, "params": {}}]
        self.track_list = []
        self.aid = None

    def event_callback(self, *names):
        def register(callback):
            for name in names:
                self.events[name] = callback
            return callback
        return register

    def property_observer(self, name):
        return lambda callback: callback

    def command(self, *arguments):
        if self.terminated:
            raise OSError("exception: access violation")
        self.commands.append(arguments)
        if arguments[:2] == ("af", "add"):
            label = arguments[2][1:].split(":", 1)[0]
            self.af.append({"name": "lavfi", "label": label, "enabled": True, "params": {}})
        elif arguments[:2] == ("af", "remove"):
            self.af = [entry for entry in self.af if entry["label"] != arguments[2][1:]]

    def loadfile(self, path, mode, **options):
        self.loaded = path

    def terminate(self):
        self.terminated = True


@pytest.fixture
def player(monkeypatch):
    monkeypatch.setitem(sys.modules, "mpv", SimpleNamespace(MPV=FakeMpv))
    monkeypatch.setattr(FakeMpv, "created", [])
    return MpvPlayer(1)


def engine():
    [created] = FakeMpv.created
    return created


TRACKS = [
    {"id": 1, "type": "video", "selected": True},
    {"id": 1, "type": "audio", "lang": "jpn", "title": "日本語", "demux-channels": "5.1", "default": True,
     "selected": True},
    {"id": 2, "type": "audio", "lang": "kor", "demux-channel-count": 2, "audio-channels": 2},
    {"id": 3, "type": "audio"},
    {"id": 1, "type": "sub", "lang": "kor"},
]


def test_volume_and_mute_become_mpv_properties_and_volume_is_never_boosted(player):
    player.set_volume(45)
    player.set_muted(True)
    assert (engine().volume, engine().mute) == (45, True)
    player.set_volume(150)
    assert engine().volume == 100
    player.set_muted(False)
    assert engine().mute is False


def test_loudness_filter_is_added_and_removed_by_name_without_touching_other_filters(player):
    player.set_loudness_normalization(True)
    player.set_loudness_normalization(True)
    labels = [entry["label"] for entry in engine().af]
    assert labels == [None, LOUDNESS_FILTER_LABEL]
    [(_, _, added)] = [command for command in engine().commands if command[:2] == ("af", "add")]
    assert added.startswith(f"@{LOUDNESS_FILTER_LABEL}:lavfi=") and "dynaudnorm" in added
    assert "loudnorm=" not in added.replace("dynaudnorm", "")
    player.set_loudness_normalization(False)
    player.set_loudness_normalization(False)
    assert [entry["name"] for entry in engine().af] == ["scaletempo2"]
    assert [command[:2] for command in engine().commands].count(("af", "remove")) == 1


def test_audio_tracks_are_built_from_track_list(player):
    engine().track_list = TRACKS
    assert player.audio_tracks() == (
        AudioTrack(1, 1, "jpn", "日本語", "5.1", default=True, selected=True),
        AudioTrack(2, 2, "kor", None, "2ch"),
        AudioTrack(3, 3),
    )
    assert AudioTrack(3, 3).label == "트랙 3"
    player.select_audio_track(2)
    assert engine().aid == 2


def test_remembered_track_is_selected_when_the_file_is_loaded(player):
    seen = []

    def chooser(tracks):
        seen.append(tracks)
        return tracks[1]

    player.prefer_audio_track(chooser)
    player.play("video.mkv")
    assert engine().aid is None  # 트랙 목록은 파일을 연 뒤에야 안다.
    engine().track_list = TRACKS
    engine().events["file-loaded"](None)
    assert engine().aid == 2
    assert [track.id for track in seen[0]] == [1, 2, 3]


def test_no_matching_or_failing_choice_keeps_the_default_track(player):
    engine().track_list = TRACKS
    player.prefer_audio_track(lambda tracks: None)
    engine().events["file-loaded"](None)
    assert engine().aid is None
    player.prefer_audio_track(lambda tracks: 1 / 0)
    engine().events["file-loaded"](None)
    assert engine().aid is None


def test_audio_calls_after_close_are_skipped(player):
    engine().track_list = TRACKS
    player.prepare_close()
    player.set_volume(10)
    player.set_muted(True)
    player.set_loudness_normalization(True)
    player.select_audio_track(2)
    assert player.audio_tracks() == ()
    assert not hasattr(engine(), "volume") and not hasattr(engine(), "mute")
    assert engine().aid is None
    assert not [command for command in engine().commands if command[0] == "af"]

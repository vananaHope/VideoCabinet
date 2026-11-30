"""임시: 실제 libmpv로 음량·음소거·음량 평준화·음성 트랙 왕복을 확인한다(Windows 러너). 병합 전에 지운다."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QWidget

from my_video_manager.adapters import LOUDNESS_FILTER_LABEL, FFmpegMediaReader, MpvPlayer
from my_video_manager.audio import AudioTrackChoice, match_audio_track


def settle(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait(predicate, label, seconds=15):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"대기 시간 초과: {label}")
        settle(50)


app = QApplication(sys.argv)
directory = Path(tempfile.mkdtemp())
source = directory / "two-audio.mkv"
ffmpeg = FFmpegMediaReader().ffmpeg
subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000,volume=0.05",
                "-map", "0", "-map", "1", "-map", "2", "-t", "30", "-c:v", "libx264", "-preset", "ultrafast",
                "-c:a", "aac", "-metadata:s:a:0", "language=jpn", "-metadata:s:a:0", "title=원어",
                "-metadata:s:a:1", "language=kor", "-metadata:s:a:1", "title=더빙", "-y", str(source)], check=True)
surface = QWidget()
surface.resize(320, 240)
surface.show()
player = MpvPlayer(int(surface.winId()))
mpv = player._player
# 러너에는 소리 장치가 없어 기본 출력이면 mpv가 음성 트랙을 끈다.
mpv.ao = "null"
choice = AudioTrackChoice(2, "kor", "더빙")
player.set_volume(40)
player.set_muted(True)
player.set_loudness_normalization(True)
player.prefer_audio_track(lambda tracks: match_audio_track(tracks, choice, same_file=False))
player.play(source, 0)
wait(lambda: mpv.time_pos and mpv.time_pos > 1, "재생 시작")
tracks = player.audio_tracks()
print("tracks", tracks)
assert [t.language for t in tracks] == ["jpn", "kor"], tracks
assert mpv.aid == 2, mpv.aid
assert next(t for t in tracks if t.selected).id == 2
assert (mpv.volume, mpv.mute) == (40, True), (mpv.volume, mpv.mute)
labels = [entry.get("label") for entry in mpv.af]
print("af", mpv.af)
assert LOUDNESS_FILTER_LABEL in labels, labels
position = mpv.time_pos
player.select_audio_track(1)
settle(500)
assert mpv.aid == 1 and abs(mpv.time_pos - position) < 2, (mpv.aid, mpv.time_pos, position)
mpv.speed = 1.5
settle(3000)
print("avsync", mpv.avsync, "audio-pts", mpv.audio_pts, "time-pos", mpv.time_pos)
assert mpv.avsync is None or abs(mpv.avsync) < 0.1, mpv.avsync
player.set_loudness_normalization(False)
assert LOUDNESS_FILTER_LABEL not in [entry.get("label") for entry in mpv.af or ()]
player.set_volume(100)
player.set_muted(False)
assert (mpv.volume, mpv.mute) == (100, False)
player.close()
print("REAL AUDIO PROBE OK")

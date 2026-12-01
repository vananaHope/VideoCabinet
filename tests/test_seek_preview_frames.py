"""실제 ffmpeg로 진행 막대 미리보기 장면을 뽑는 어댑터. ffmpeg가 없으면 건너뛴다."""
import subprocess
from threading import Event

import pytest
from PySide6.QtGui import QImage

from my_video_manager.adapters import FFmpegMediaReader


@pytest.fixture
def reader():
    try:
        return FFmpegMediaReader()
    except RuntimeError as error:
        pytest.skip(str(error))


def encode(reader, path, *, size='320x180', duration=6):
    subprocess.run([reader.ffmpeg, '-v', 'error', '-nostdin', '-y', '-f', 'lavfi',
                    '-i', f'testsrc=size={size}:rate=10:duration={duration}', '-g', '10',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', str(path)],
                   check=True, capture_output=True)
    return path


def sizes(reader, path, times, cancellation=None):
    frames = list(reader.capture_frames(path, times, size=160, cancellation=cancellation or Event()))
    return [(seconds, QImage.fromData(image).size().toTuple()) for seconds, image in frames]


def test_small_frames_follow_the_aspect_ratio_and_skip_times_past_the_end(reader, tmp_path):
    video = encode(reader, tmp_path / 'wide.mp4', size='420x180')
    assert sizes(reader, video, (0.5, 3, 5.9, 30)) == [(0.5, (160, 68)), (3, (160, 68)), (5.9, (160, 68))]


def test_rotated_video_is_drawn_upright(reader, tmp_path):
    original = encode(reader, tmp_path / 'original.mp4')
    rotated = tmp_path / 'rotated.mp4'
    result = subprocess.run([reader.ffmpeg, '-v', 'error', '-y', '-display_rotation:v:0', '90',
                             '-i', str(original), '-c', 'copy', str(rotated)], capture_output=True)
    if result.returncode:
        pytest.skip('이 ffmpeg는 회전 메타데이터를 기록하지 않습니다.')
    assert sizes(reader, rotated, (1, 4)) == [(1, (90, 160)), (4, (90, 160))]


def test_cancelled_and_broken_files(reader, tmp_path):
    video = encode(reader, tmp_path / 'video.mp4')
    cancelled = Event()
    cancelled.set()
    assert sizes(reader, video, (1, 2), cancelled) == []
    broken = tmp_path / 'broken.mp4'
    broken.write_bytes(b'not a video')
    with pytest.raises(RuntimeError):
        sizes(reader, broken, (1,))

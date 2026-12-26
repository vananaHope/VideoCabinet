"""장면 색인의 GPU 디코딩: D3D11VA를 먼저 시도하고, 실패한 영상만 CPU로 다시 읽어 남은 장면을 잇는다.

GPU가 없는 PC에서도 돌도록 `-hwaccel d3d11va`가 붙은 ffmpeg 실행만 대역으로 바꾼다. 장면은 모두 실제 ffmpeg가 만든다.
"""
import re
import shutil
import subprocess
import sys
import time
from threading import Event

import pytest

from my_video_manager.adapters import FFmpegMediaReader, scene_frames
from my_video_manager.scene_index import SceneIndex, SceneSource
from test_scene_acceleration import GpuFails, Setting
from test_scene_index import FakeEncoder, FakeMedia, finished, make_index

needs_ffmpeg = pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg 없음')
HARDWARE = ['-hwaccel', 'd3d11va']
SIZE = 32
FRAME_BYTES = SIZE * SIZE * 3

BREAKS_AFTER = """
import subprocess, sys
size, code, message, command = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4:]
sys.stdout.buffer.write(subprocess.run(command, stdout=subprocess.PIPE).stdout[:size])
sys.stdout.flush()
sys.stderr.write(message)
sys.exit(code)
"""

KEEPS_GOING_AFTER_AN_ERROR = """
import sys, time
sys.stderr.write('hwaccel initialisation returned error.')
sys.stderr.flush()
time.sleep(40)
"""


class GpuDecoder:
    """D3D11VA가 되는 PC를 흉내 낸다. breaks_after를 주면 그 바이트까지만 내보내고 code와 message로 끝난다."""

    def __init__(self, monkeypatch):
        self.commands = []
        self.breaks_after, self.code, self.message, self.only = None, 1, 'device removed', ''
        self.stand_in = None
        launch = subprocess.Popen

        def popen(command, *args, **kwargs):
            if 'rawvideo' not in command:
                return launch(command, *args, **kwargs)
            self.commands.append(command)
            if '-hwaccel' in command:
                at = command.index('-hwaccel')
                assert command[at:at + 2] == HARDWARE and at < command.index('-i')
                command = command[:at] + command[at + 2:]
                if self.stand_in:
                    command = self.stand_in
                elif self.breaks_after is not None and self.only in command[command.index('-i') + 1]:
                    command = [sys.executable, '-c', BREAKS_AFTER, str(self.breaks_after), str(self.code), self.message,
                               *command]
            return launch(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, 'Popen', popen)

    @property
    def devices(self):
        return ['gpu' if '-hwaccel' in command else 'cpu' for command in self.commands]


@pytest.fixture
def gpu(monkeypatch):
    return GpuDecoder(monkeypatch)


def make_video(path, seconds):
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'testsrc2=size=320x180:rate=25:duration={seconds}',
                    '-pix_fmt', 'yuv420p', '-g', '25', str(path)], check=True)
    return path


def read(video, *, hardware, start=0.0, cancellation=None):
    return list(scene_frames('ffmpeg', video, start=start, interval=2.0, size=SIZE,
                             cancellation=cancellation or Event(), hardware=hardware))


@needs_ffmpeg
def test_gpu_decoding_gives_the_same_scenes_in_one_run(tmp_path, gpu):
    video = make_video(tmp_path / 'a.mp4', 9)
    on_cpu = read(video, hardware=False)
    assert gpu.devices == ['cpu'] and [seconds for seconds, _ in on_cpu] == [0.0, 2.0, 4.0, 6.0, 8.0]
    assert read(video, hardware=True) == on_cpu
    assert gpu.devices == ['cpu', 'gpu']


@needs_ffmpeg
@pytest.mark.parametrize('breaks_after,code,message', [
    (0, 1, 'Device creation failed'),
    (2 * FRAME_BYTES, 1, 'device removed'),
    (2 * FRAME_BYTES, 0, 'Error submitting packet to decoder'),
    (2 * FRAME_BYTES + 100, 1, ''),
    (2 * FRAME_BYTES + 100, 0, ''),
    (0, 0, ''),
], ids=['cannot-start', 'midway', 'midway-with-exit-code-0', 'cut-frame', 'cut-frame-with-exit-code-0', 'silent-nothing'])
def test_failed_gpu_decoding_continues_on_the_cpu_without_missing_or_repeated_scenes(tmp_path, gpu, breaks_after, code, message):
    video = make_video(tmp_path / 'a.mp4', 9)
    on_cpu = read(video, hardware=False)
    gpu.commands.clear()
    gpu.breaks_after, gpu.code, gpu.message = breaks_after, code, message
    frames = read(video, hardware=True)
    assert [seconds for seconds, _ in frames] == [0.0, 2.0, 4.0, 6.0, 8.0]
    assert frames == on_cpu and gpu.devices == ['gpu', 'cpu']


@needs_ffmpeg
def test_real_decode_error_on_the_gpu_is_noticed_and_the_rest_is_read_on_the_cpu(tmp_path, gpu, caplog):
    """ffmpeg는 디코딩 오류가 나도 종료 코드 0으로 끝나고 빈 곳을 앞 장면으로 채운다. GPU 읽기는 그 앞에서 멈춰야 한다."""
    intact = make_video(tmp_path / 'intact.mp4', 40)
    data = bytearray(intact.read_bytes())
    middle = len(data) // 2
    data[middle:middle + 20000] = bytes(number * 37 % 256 for number in range(20000))
    damaged = tmp_path / 'damaged.mp4'
    damaged.write_bytes(data)
    expected = read(intact, hardware=False)
    gpu.commands.clear()
    frames = read(damaged, hardware=True)
    assert gpu.devices == ['gpu', 'cpu']
    assert [seconds for seconds, _ in frames] == [seconds for seconds, _ in expected]
    stopped_at = float(re.search(r', ([\d.]+)초\)', caplog.text)[1])
    assert stopped_at <= 30, '손상된 가운데(20초쯤)를 지나 끝까지 가지 않는다'
    assert frames[:5] == expected[:5] and frames[-3:] == expected[-3:]


@needs_ffmpeg
def test_gpu_run_ends_at_the_first_error_instead_of_reading_the_whole_video_twice(tmp_path, gpu):
    """GPU가 못 푸는 영상(10bit H.264 등)에서 ffmpeg는 오류를 찍고 CPU로 끝까지 풀 수 있다. 그것을 기다리지 않는다."""
    video = make_video(tmp_path / 'a.mp4', 9)
    gpu.stand_in = [sys.executable, '-c', KEEPS_GOING_AFTER_AN_ERROR]
    started = time.monotonic()
    frames = read(video, hardware=True)
    assert time.monotonic() - started < 20 and gpu.devices == ['gpu', 'cpu']
    assert frames == read(video, hardware=False)


@needs_ffmpeg
def test_video_with_a_damaged_end_gives_the_same_scenes_as_the_cpu_alone(tmp_path, gpu):
    """깨진 꼬리만 따로 읽으면 ffmpeg가 오류 비율을 넘겼다며 실패해, CPU로는 되던 영상을 색인하지 못한다."""
    video = make_video(tmp_path / 'a.mp4', 40)
    data = bytearray(video.read_bytes())
    begin, end = int(len(data) * .93), int(len(data) * .985)
    data[begin:end] = bytes(number * 37 % 256 for number in range(end - begin))
    video.write_bytes(data)
    on_cpu = read(video, hardware=False)
    gpu.commands.clear()
    assert read(video, hardware=True) == on_cpu and len(on_cpu) >= 18
    assert gpu.devices == ['gpu', 'cpu']


@needs_ffmpeg
def test_gpu_decoding_resumes_from_start_and_a_short_video_still_gives_its_first_frame(tmp_path, gpu):
    video = make_video(tmp_path / 'a.mp4', 9)
    assert read(video, hardware=True, start=4.0) == read(video, hardware=False, start=4.0)
    assert gpu.devices == ['gpu', 'cpu']
    gpu.breaks_after = FRAME_BYTES
    assert [seconds for seconds, _ in read(video, hardware=True, start=4.0)] == [4.0, 6.0, 8.0]
    gpu.breaks_after = None
    short = make_video(tmp_path / 'short.mp4', 0.6)
    assert [seconds for seconds, _ in read(short, hardware=True)] == [0.0]


@needs_ffmpeg
def test_video_that_fails_on_both_devices_is_an_error_and_cancelling_never_starts_the_cpu(tmp_path, gpu):
    with pytest.raises(RuntimeError):
        read(tmp_path / 'none.mp4', hardware=True)
    assert gpu.devices == ['gpu', 'cpu']
    gpu.commands.clear()
    cancellation = Event()
    reader = scene_frames('ffmpeg', make_video(tmp_path / 'a.mp4', 9), start=0, interval=2.0, size=SIZE,
                          cancellation=cancellation, hardware=True)
    next(reader)
    cancellation.set()
    assert list(reader) == [] and gpu.devices == ['gpu']


@needs_ffmpeg
def test_this_machine_reads_every_scene_whether_or_not_it_has_d3d11va(tmp_path):
    video = make_video(tmp_path / 'a.mp4', 9)
    assert [seconds for seconds, _ in read(video, hardware=True)] == [0.0, 2.0, 4.0, 6.0, 8.0]


# --- 색인: 설정에 따라 GPU 디코딩을 고르고, 실패는 그 영상에만 머문다 ---

@needs_ffmpeg
def test_decoding_failure_of_one_video_keeps_gpu_decoding_and_the_gpu_model_for_the_next(tmp_path, gpu):
    sources = {1: SceneSource(make_video(tmp_path / 'ten-bit.mp4', 9), 'v1:1', 9.0, 'a'),
               2: SceneSource(make_video(tmp_path / 'plain.mp4', 9), 'v1:2', 9.0, 'b')}
    gpu.breaks_after, gpu.only = 2 * 224 * 224 * 3, 'ten-bit'
    encoder = FakeEncoder()
    index = SceneIndex(tmp_path / 'data', FFmpegMediaReader(), sources.__getitem__, lambda: False,
                       encoder=encoder, ready=lambda directory: True)
    index.request([1, 2])
    assert finished(index) and index.status().failures == ()
    assert gpu.devices == ['gpu', 'cpu', 'gpu']
    assert encoder.accelerations == ['auto', 'auto']
    for fingerprint in ('v1:1', 'v1:2'):
        assert index.store().vectors(fingerprint)[0].tolist() == [0.0, 2.0, 4.0, 6.0, 8.0]
        assert index.store().progress(fingerprint)[1]
    index.shutdown()


def test_cpu_only_never_asks_for_gpu_decoding_and_a_change_applies_to_the_next_video(tmp_path):
    setting, media = Setting('cpu'), FakeMedia({'a.mp4': [1, 2], 'b.mp4': [3], 'c.mp4': [4]})
    index = make_index(tmp_path, media, acceleration=setting,
                       sources={1: ('a.mp4', 4.0), 2: ('b.mp4', 2.0), 3: ('c.mp4', 2.0)})

    def on_frame(name, seconds):
        setting.value = {'a.mp4': 'auto', 'b.mp4': 'cpu'}.get(name, setting.value)

    media.on_frame = on_frame
    index.request([1, 2, 3])
    assert finished(index) and index.status().failures == ()
    assert media.reads == [('a.mp4', False), ('b.mp4', True), ('c.mp4', False)]
    index.shutdown()


def test_gpu_decoding_follows_the_setting_even_after_the_model_fell_back_to_the_cpu(tmp_path):
    media = FakeMedia({'a.mp4': [1, 2], 'b.mp4': [3]})
    index = make_index(tmp_path, media, encoder=GpuFails('inference'),
                       sources={1: ('a.mp4', 4.0), 2: ('b.mp4', 2.0)})
    index.request([1, 2])
    assert finished(index) and index.status().failures == ()
    assert media.reads == [('a.mp4', True), ('b.mp4', True)]
    index.shutdown()

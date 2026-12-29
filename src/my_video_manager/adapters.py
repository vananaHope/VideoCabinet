"""ffmpeg와 libmpv에 대한 외부 어댑터."""

from collections import deque
from dataclasses import dataclass
from collections.abc import Iterator
from functools import lru_cache
import logging
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import shutil
import subprocess
import sys
import time
from threading import Event, Lock, Thread
import unicodedata

from . import playback_timing
from .audio import AudioTrack
from .core import Command, CommandType, MediaInfo, playback_speed
from .media import MediaCodecs, parse_codecs, parse_ffprobe_result
from .onscreen_playback import OnScreenBand
from .onscreen_subtitles import RegionImage, RegionRect

logger = logging.getLogger(__name__)


# 화면 자막 영역 읽기 전 영상 크기 조사(ffprobe)의 제한 시간. 일반 읽기(read)와 같은 120초로,
# 받아쓰기 등으로 바쁜 PC에서도 실패하지 않으면서 응답 없는 파일에서 끝없이 기다리지는 않는다.
REGION_PROBE_TIMEOUT_SECONDS = 120


class ProbeTimeout(RuntimeError):
    """영상 크기 조사가 제한 시간 안에 끝나지 않았다."""


@dataclass(frozen=True)
class VideoFrame:
    """재생 중인 영상의 한 장면. 화소는 bgr0(한 화소 4바이트), 한 행은 stride 바이트다."""
    width: int
    height: int
    stride: int
    data: bytes


def executable(name: str) -> str:
    if getattr(sys, "frozen", False) and name in ("ffmpeg", "ffprobe"):
        bundled = Path(sys.executable).resolve().parent / "ffmpeg" / f"{name}.exe"
        if bundled.is_file():
            return str(bundled)
    found = shutil.which(name)
    if found:
        return found
    # winget 설치 직후 아직 부모 프로세스의 PATH가 갱신되지 않은 경우.
    if sys.platform == "win32":
        packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages"
        for match in packages.glob(f"Gyan.FFmpeg_*/**/{name}.exe"):
            return str(match)
    raise RuntimeError(f"{name}를 찾을 수 없습니다. README의 환경 준비 절차를 실행하세요.")


class FFmpegMediaReader:
    def __init__(self):
        self.ffprobe = executable("ffprobe")
        self.ffmpeg = executable("ffmpeg")

    def _run(self, arguments: list[str]) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(arguments, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=120,
                                  creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("미디어 처리 제한 시간(120초)을 초과했습니다.") from error

    def read(self, path: Path) -> MediaInfo | None:
        result = self._run([self.ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters",
                            "-of", "json", str(path)])
        return parse_ffprobe_result(result.stdout, suffix=path.suffix,
                                    returncode=result.returncode, error=result.stderr)

    def read_resolution(self, path: Path, *, cancellation, timeout: float = 15) -> MediaInfo | None:
        """낮은 우선순위로 읽고 취소(종료·전경 작업·대기열 빼기)에 즉시 양보한다. 해상도 채우기와 화면 자막이 쓴다."""
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if sys.platform == 'win32' else 0
        process = subprocess.Popen([self.ffprobe, '-v', 'error', '-show_format', '-show_streams', '-show_chapters',
                                    '-of', 'json', str(path)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   encoding='utf-8', errors='replace', creationflags=flags)
        deadline = time.monotonic() + timeout
        try:
            while not cancellation.is_set():
                if time.monotonic() >= deadline:
                    raise ProbeTimeout(f'해상도 읽기 제한 시간({timeout:g}초)을 초과했습니다. 다시 검사해 주세요.')
                try:
                    output, error = process.communicate(timeout=0.05)
                    return parse_ffprobe_result(output, suffix=path.suffix, returncode=process.returncode, error=error)
                except subprocess.TimeoutExpired:
                    pass
            return None
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()

    def read_codecs(self, path: Path, *, cancellation, timeout: float = 15) -> MediaCodecs | None:
        """비디오·오디오 코덱만 읽는다. 취소하면 None, 읽지 못하면 RuntimeError, 제한 시간을 넘기면 TimeoutError다.

        앱이 갑자기 끝나도 ffprobe가 남지 않게 Windows에서는 Job에 넣는다.
        """
        job, process, flags = None, None, 0
        if sys.platform == 'win32':
            from .windows_job import WindowsJob
            job = WindowsJob()
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS | 0x4  # CREATE_SUSPENDED
        deadline = time.monotonic() + timeout
        try:
            process = subprocess.Popen([self.ffprobe, '-v', 'error', '-show_streams', '-of', 'json', str(path)],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, encoding='utf-8', errors='replace', creationflags=flags)
            if job:
                job.attach_and_resume(process.pid)
            while not cancellation.is_set():
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'코덱 읽기 제한 시간({timeout:g}초)을 넘겼습니다. 다시 펼치면 다시 읽습니다.')
                try:
                    output, error = process.communicate(timeout=0.05)
                    return parse_codecs(output, returncode=process.returncode, error=error)
                except subprocess.TimeoutExpired:
                    pass
            return None
        finally:
            if job:
                job.close()
            if process:
                if process.poll() is None:
                    process.kill()
                process.communicate()

    def capture(self, path: Path, destination: Path, seconds: float) -> None:
        result = self._run([self.ffmpeg, "-v", "error", "-nostdin", "-y", "-ss", str(seconds),
                            "-i", str(path), "-map", "0:V:0", "-frames:v", "1", "-vf", "scale='min(640,iw)':-2",
                            "-update", "1", str(destination)])
        if result.returncode or not destination.is_file():
            raise RuntimeError(result.stderr.strip() or "썸네일을 캡처할 수 없습니다.")

    def capture_background(self, path, destination, seconds, *, cancellation):
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if sys.platform == 'win32' else 0
        process = subprocess.Popen([self.ffmpeg, '-v', 'error', '-nostdin', '-y', '-threads', '1',
                                    '-ss', str(seconds), '-i', str(path), '-map', '0:V:0', '-frames:v', '1',
                                    '-vf', "scale='min(640,iw)':-2", '-threads', '1', '-update', '1', str(destination)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   encoding='utf-8', errors='replace', creationflags=flags)
        deadline = time.monotonic() + 120
        try:
            while not cancellation.is_set():
                if time.monotonic() >= deadline:
                    raise RuntimeError('썸네일 캡처 제한 시간(120초)을 초과했습니다.')
                try:
                    _, error = process.communicate(timeout=0.05)
                    if process.returncode or not destination.is_file():
                        raise RuntimeError(error.strip() or '썸네일을 캡처할 수 없습니다.')
                    return
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()

    def capture_frames(self, path: Path, times, *, size: int, cancellation: Event) -> Iterator[tuple[float, bytes]]:
        """진행 막대 미리보기 장면을 시각 순서대로 하나씩 뽑아 (시각, JPEG)로 내보낸다.

        장면마다 입력 앞 탐색에서 정확한 탐색을 끄고 처음 디코딩된 프레임(가장 가까운 앞 키프레임)을 받는다.
        긴 변을 size로 줄이고 회전 정보는 ffmpeg 자동 회전으로 반영한다. 썸네일 채우기처럼 낮은 우선순위·스레드 1개로
        돌리고 취소되면 바로 끝낸다. 그 시각에 장면이 없으면 건너뛰고, ffmpeg가 실패하면 RuntimeError를 낸다.
        """
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if sys.platform == 'win32' else 0
        scale = f"scale='if(gte(iw,ih),{size},-2)':'if(gte(iw,ih),-2,{size})'"
        for seconds in times:
            if cancellation.is_set():
                return
            process = subprocess.Popen([self.ffmpeg, '-v', 'error', '-nostdin', '-threads', '1',
                                        '-ss', f'{seconds:.3f}', '-noaccurate_seek',
                                        '-i', str(path), '-map', '0:V:0', '-an', '-sn', '-frames:v', '1',
                                        # 새 ffmpeg의 mjpeg는 제한 범위 YUV를 거부하므로 전체 범위로 바꿔 넣는다.
                                        '-vf', scale, '-pix_fmt', 'yuvj420p', '-threads', '1',
                                        '-f', 'image2pipe', '-c:v', 'mjpeg',
                                        '-q:v', '5', 'pipe:1'],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
            deadline = time.monotonic() + 30
            try:
                while not cancellation.is_set():
                    if time.monotonic() >= deadline:
                        raise RuntimeError('미리보기 장면 캡처 제한 시간(30초)을 초과했습니다.')
                    try:
                        image, error = process.communicate(timeout=0.05)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                else:
                    return
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate()
            if process.returncode:
                raise RuntimeError(error.decode('utf-8', errors='replace').strip() or '미리보기 장면을 캡처할 수 없습니다.')
            if image:
                yield seconds, image

    def scene_frames(self, path: Path, *, start: float, interval: float, size: int,
                     cancellation: Event, hardware: bool = False) -> Iterator[tuple[float, bytes]]:
        return scene_frames(self.ffmpeg, path, start=start, interval=interval, size=size, cancellation=cancellation,
                            hardware=hardware)

    def region_frames(
        self, path: Path, region: RegionRect, *, fps: float, cancellation: Event,
        start: float | None = None, end: float | None = None, skip: int = 0,
    ) -> Iterator[tuple[float, RegionImage]]:
        """표시 방향의 영역을 디스크에 쓰지 않고 회색조 프레임으로 읽는다. start·end를 주면 그 구간만 읽는다.
        skip을 주면 그 읽기의 앞 skip장을 뺀 나머지를 낸다. 앞부분으로 탐색해 건너뛰지 않고 같은 명령으로 풀면서 버린다.
        탐색하면 장 사이가 비거나 시각·크기가 도중에 바뀌는 영상에서 한 번에 읽을 때와 다른 장이 나온다."""
        # 크기 조사도 취소를 받는다. 취소되면 아무 장도 내보내지 않고 끝나 실패가 아닌 대기로 돌아간다.
        try:
            info = self.read_resolution(path, cancellation=cancellation, timeout=REGION_PROBE_TIMEOUT_SECONDS)
        except ProbeTimeout as error:
            # 해상도 채우기의 '다시 검사' 안내는 화면 자막 작업을 되살리지 않는다. 실제 복구 방법을 안내한다.
            raise RuntimeError(f"화면 자막을 만들 영상 크기를 {REGION_PROBE_TIMEOUT_SECONDS:g}초 안에 읽지 못했습니다. "
                               "자막 대기열의 '실패 항목 모두 재시도'로 다시 시도하세요.") from error
        if cancellation.is_set():
            return
        if info is None or not info.width or not info.height:
            raise RuntimeError("영상의 표시 크기를 읽을 수 없습니다.")
        x = min(info.width - 1, max(0, int(region.x * info.width)))
        y = min(info.height - 1, max(0, int(region.y * info.height)))
        width = min(info.width - x, max(1, int(region.width * info.width)))
        height = min(info.height - y, max(1, int(region.height * info.height)))
        # 색차 서브샘플링 영상에서도 홀수 크기와 위치를 그대로 잘라야 한다.
        filters = f"crop={width}:{height}:{x}:{y}:exact=1,fps={fps}"
        if max(width, height) > 2560:
            ratio = 2560 / max(width, height)
            width, height = max(1, round(width * ratio)), max(1, round(height * ratio))
            filters += f",scale={width}:{height}"
        filters += ",format=gray"
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if sys.platform == "win32" else 0
        try:
            # 입력 앞 -ss는 그 시각부터 정확히 디코딩한다(트랜스코딩). 나오는 장의 시각은 0부터라 offset을 더한다.
            seek = ["-ss", f"{start:.6f}"] if start else []
            limit = ["-t", f"{end - (start or 0):.6f}"] if end is not None else []
            process = subprocess.Popen(
                [self.ffmpeg, "-v", "error", "-nostdin", *seek, "-i", str(path), *limit,
                 "-map", "0:V:0", "-an", "-sn", "-vf", filters,
                 "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags,
            )
        except OSError as error:
            raise RuntimeError(f"영역 프레임을 읽을 수 없습니다: {error}") from error
        finished = Event()
        errors: deque[bytes] = deque(maxlen=16)

        def watch_cancellation():
            # 종료 신호도 기다려 생성기를 닫을 때 감시 스레드가 남지 않게 한다.
            while not finished.wait(0.02):
                if cancellation.is_set():
                    if process.poll() is None:
                        process.kill()
                    return

        def drain_errors():
            while chunk := process.stderr.read(4096):
                errors.append(chunk)

        watcher = Thread(target=watch_cancellation, name="region-frame-cancellation")
        error_reader = Thread(target=drain_errors, name="region-frame-stderr")
        try:
            watcher.start()
            error_reader.start()
            frame_size = width * height
            index = 0
            while not cancellation.is_set():
                pixels = process.stdout.read(frame_size)
                if cancellation.is_set():
                    return
                if len(pixels) != frame_size:
                    break
                if index >= skip:
                    yield (start or 0) + index / fps, RegionImage(width, height, pixels)
                index += 1
            code = process.wait()
            error_reader.join()
            if not cancellation.is_set():
                if code:
                    detail = b"".join(errors).decode("utf-8", errors="replace").strip()
                    raise RuntimeError(detail or "영역 프레임을 읽을 수 없습니다.")
                if pixels and len(pixels) != frame_size:
                    raise RuntimeError("영역 프레임의 픽셀 데이터가 잘렸습니다.")
        finally:
            finished.set()
            if process.poll() is None:
                process.kill()
            process.wait()
            if watcher.ident is not None:
                watcher.join()
            if error_reader.ident is not None:
                error_reader.join()
            process.stdout.close()
            process.stderr.close()


# -xerror는 디코딩 오류에서 멈추게 한다. 없으면 ffmpeg는 오류가 난 구간을 앞 장면으로 메우고 끝까지 간다.
SCENE_HARDWARE_DECODING = ("-hwaccel", "d3d11va", "-xerror")


def _scene_frames_command(ffmpeg: str, path: Path, start: float, interval: float, size: int,
                          *, hardware: bool = False) -> list[str]:
    # 키프레임만 읽으면 장면이 몇 초씩 비므로 모두 디코딩하되, 화질에만 쓰이는 루프 필터는 건너뛰어 20%쯤 빠르게 한다.
    # 입력 앞 -ss는 그 시각부터 정확히 읽는다. 크기는 모델 학습 방식대로 비율을 무시하고 정사각형으로 눌러 맞춘다.
    seek = ["-ss", f"{start:.3f}"] if start > 0 else []
    decoding = SCENE_HARDWARE_DECODING if hardware else ()
    return [ffmpeg, "-v", "error", "-nostdin", *decoding, "-threads", "2", "-skip_loop_filter", "all", *seek,
            "-i", str(path), "-map", "0:V:0", "-an", "-sn", "-dn",
            "-vf", f"fps=1/{interval:g},scale={size}:{size}:flags=bicubic",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]


def _first_scene_frame_command(ffmpeg: str, path: Path, size: int) -> list[str]:
    return [ffmpeg, "-v", "error", "-nostdin", "-threads", "2", "-i", str(path), "-map", "0:V:0", "-an", "-sn", "-dn",
            "-frames:v", "1", "-vf", f"scale={size}:{size}:flags=bicubic", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]


def scene_frames(ffmpeg: str, path: Path, *, start: float, interval: float, size: int,
                 cancellation: Event, hardware: bool = False) -> Iterator[tuple[float, bytes]]:
    """장면 검색 색인용: start초부터 interval초마다 size×size RGB 한 장씩 (시각, 화소)로 내보낸다.

    낮은 우선순위·디코딩 스레드 2개로 돌리고 취소되면 ffmpeg를 바로 끝낸다. 실패하면 RuntimeError를 낸다.
    hardware면 GPU(D3D11VA)로 먼저 읽고, 실패하거나 한 장도 나오지 않으면 CPU로 start부터 다시 읽어 아직 내지 않은 장면만 낸다.
    처음부터 읽는데 한 장도 나오지 않으면(fps 필터는 간격의 반보다 짧은 영상에서 아무것도 내지 않는다) 첫 프레임을 0초 장면으로 낸다.
    """
    sent = 0
    if hardware:
        command = _scene_frames_command(ffmpeg, path, start, interval, size, hardware=True)
        try:
            for pixels in _scene_pixels(command, size, cancellation, reject_errors=True):
                yield start + sent * interval, pixels
                sent += 1
        except RuntimeError as error:
            logger.warning("GPU로 디코딩하지 못해 이 영상은 CPU로 다시 읽습니다 (%s, %.1f초): %s",
                           path.name, start + sent * interval, " ".join(str(error).split())[:300])
        else:
            if sent:
                return
        if cancellation.is_set():
            return
    # 실패한 시각으로 탐색하면 끝이 깨진 영상에서 남은 부분이 모두 오류라 ffmpeg가 실패한다. 처음부터 풀면 CPU로만 읽은 것과 같다.
    count = 0
    for pixels in _scene_pixels(_scene_frames_command(ffmpeg, path, start, interval, size), size, cancellation):
        if count >= sent:
            yield start + count * interval, pixels
        count += 1
    if count == 0 and start <= 0 and not cancellation.is_set():
        for pixels in _scene_pixels(_first_scene_frame_command(ffmpeg, path, size), size, cancellation):
            yield 0.0, pixels
            return


def _scene_pixels(command: list[str], size: int, cancellation: Event, *, reject_errors: bool = False) -> Iterator[bytes]:
    # reject_errors면 오류 출력이 나오는 즉시 ffmpeg를 끝내고 실패로 본다. ffmpeg는 디코딩 오류로 멈춰도 종료 코드 0으로
    # 끝날 수 있고, GPU가 못 푸는 영상을 오류만 찍고 스스로 CPU로 끝까지 풀 수도 있어 기다리면 두 번 읽게 된다.
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if sys.platform == "win32" else 0
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
    except OSError as error:
        raise RuntimeError(f"장면을 읽을 수 없습니다: {error}") from error
    finished = Event()
    errors: deque[bytes] = deque(maxlen=16)

    def watch_cancellation():
        while not finished.wait(0.05):
            if cancellation.is_set():
                if process.poll() is None:
                    process.kill()
                return

    def drain_errors():
        # read(4096)은 그만큼 차거나 ffmpeg가 끝날 때까지 기다리므로 첫 오류를 바로 알 수 없다.
        read = process.stderr.read1 if reject_errors else process.stderr.read
        while chunk := read(4096):
            errors.append(chunk)
            if reject_errors and process.poll() is None:
                process.kill()

    watcher = Thread(target=watch_cancellation, name="scene-frame-cancellation")
    error_reader = Thread(target=drain_errors, name="scene-frame-stderr")
    try:
        watcher.start()
        error_reader.start()
        frame_size = size * size * 3
        pixels = b""
        while not cancellation.is_set():
            pixels = process.stdout.read(frame_size)
            if cancellation.is_set() or len(pixels) != frame_size or (reject_errors and errors):
                break
            yield pixels
        code = process.wait()
        error_reader.join()
        if not cancellation.is_set():
            if code or (reject_errors and errors):
                detail = b"".join(errors).decode("utf-8", errors="replace").strip()
                raise RuntimeError(detail or "장면을 읽을 수 없습니다.")
            if pixels and len(pixels) != frame_size:
                raise RuntimeError("장면 화소 데이터가 잘렸습니다.")
    finally:
        finished.set()
        if process.poll() is None:
            process.kill()
        process.wait()
        if watcher.ident is not None:
            watcher.join()
        if error_reader.ident is not None:
            error_reader.join()
        process.stdout.close()
        process.stderr.close()


@lru_cache(maxsize=1)
def _prepare_mpv_runtime():
    if sys.platform == "win32":
        runtime = (Path(sys.executable).resolve().parent / "mpv" if getattr(sys, "frozen", False)
                   else Path(__file__).resolve().parents[2] / ".runtime/mpv")
        if runtime.is_dir():
            # python-mpv의 ctypes.find_library 검색에는 PATH도 필요하다.
            # 캐시에 DLL 핸들을 보관해 등록을 유지하고, 프로세스당 한 번만 설정한다.
            os.environ["PATH"] = str(runtime) + os.pathsep + os.environ.get("PATH", "")
            return os.add_dll_directory(str(runtime))
    return None


# 음량 평준화 필터의 이름. 이 이름으로만 더하고 빼서 다른 오디오 필터(배속의 음높이 보정 등)는 그대로 둔다.
LOUDNESS_FILTER_LABEL = "mvm-loudness"
# 실시간 동적 정규화. 미리 훑지 않으며, 짧은 창(f)과 작은 가우스 폭(g)으로 앞을 내다보는 지연을 1초 남짓으로 줄인다.
# mpv는 필터를 거친 소리의 시각으로 맞추므로 영상·자막과 어긋나지 않는다. 값은 실창에서 들어 보고 다듬는다.
LOUDNESS_FILTER = f"@{LOUDNESS_FILTER_LABEL}:lavfi=[dynaudnorm=f=150:g=15:p=0.9:m=10]"


def audio_tracks(track_list) -> tuple[AudioTrack, ...]:
    """mpv track-list의 오디오 항목을 음성 트랙 값으로 만든다. order는 파일 안 음성 트랙 순서(1부터)다."""
    tracks = []
    for entry in track_list or ():
        if entry.get("type") != "audio" or entry.get("id") is None:
            continue
        channels = entry.get("demux-channels") or entry.get("audio-channels")
        if isinstance(channels, int):
            channels = f"{channels}ch"
        tracks.append(AudioTrack(int(entry["id"]), len(tracks) + 1, entry.get("lang") or None,
                                 entry.get("title") or None, channels or None,
                                 bool(entry.get("default")), bool(entry.get("selected"))))
    return tuple(tracks)


OSD_FONT = "Malgun Gothic"
# 하드웨어 디코딩. auto-safe는 mpv가 검증한 디코더(Windows는 d3d11va)만 쓰고, 안 되는 코덱·장치면
# 소프트웨어 디코딩으로 돌아간다. 출력 크기와 관계없이 CPU 디코딩 부담을 GPU 디코더로 옮긴다.
HWDEC = "auto-safe"
# 화면 번역 자막을 그리는 osd-overlay의 id. 영역 목록 전체를 이 오버레이 하나에 그린다.
ONSCREEN_OVERLAY_ID = 1
# 글자 크기: 한 줄 높이(맑은 고딕은 글자 크기의 약 1.33배)가 띠 높이 안에 들고, 줄 폭이 띠 폭 안에 들게 한다.
# 폭은 글꼴을 재지 않고 넓은 글자(한글·한자·가나) 1, 나머지 0.6 글자 크기로 넉넉히 어림한다.
TEXT_HEIGHT_RATIO, TEXT_WIDTH_RATIO = 0.7, 0.92
WIDE_ADVANCE, NARROW_ADVANCE = 1.0, 0.6


def _ass_text(text: str) -> str:
    """ASS 태그로 읽히지 않게 글자를 그대로 보이도록 바꾼다(mpv의 OSD 글자 처리와 같은 방식)."""
    return (text.replace("\\", "\\⁠").replace("{", "\\{").replace("}", "\\}")
            .replace("\r\n", "\n").replace("\n", "\\N"))


def _text_size(text: str, width: float, height: float) -> int:
    lines = text.split("\n")
    advance = max(sum(WIDE_ADVANCE if unicodedata.east_asian_width(char) in "WF" else NARROW_ADVANCE
                      for char in line) for line in lines)
    size = min(height * TEXT_HEIGHT_RATIO / len(lines), width * TEXT_WIDTH_RATIO / max(advance, 1))
    return max(1, int(size))


def onscreen_overlay_events(bands: tuple[OnScreenBand, ...], dimensions: dict) -> str | None:
    """화면 번역 띠를 ASS 이벤트로 만든다. 좌표계는 창 픽셀(osd-dimensions의 w·h)이다.

    영역 비율은 mpv가 영상을 그리는 자리(창에서 여백 ml·mr·mt·mb를 뺀 곳)로 옮긴다. 영상 자리를 모르면 None.
    띠마다 영역을 덮는 불투명한 검은 사각형과, 그 가운데에 영역 안으로 잘라 쓰는 흰 글자 두 이벤트다.
    """
    left, top = dimensions.get("ml", 0), dimensions.get("mt", 0)
    width = dimensions.get("w", 0) - left - dimensions.get("mr", 0)
    height = dimensions.get("h", 0) - top - dimensions.get("mb", 0)
    if width <= 0 or height <= 0:
        return None
    events = []
    for band in bands:
        x0, y0 = round(left + band.rect.x * width), round(top + band.rect.y * height)
        x1 = round(left + (band.rect.x + band.rect.width) * width)
        y1 = round(top + (band.rect.y + band.rect.height) * height)
        events.append(rf"{{\an7\pos(0,0)\bord0\shad0\1c&H000000&\1a&H00&\p1}}"
                      rf"m {x0} {y0} l {x1} {y0} {x1} {y1} {x0} {y1}{{\p0}}")
        size = _text_size(band.text, x1 - x0, y1 - y0)
        events.append(rf"{{\an5\pos({(x0 + x1) // 2},{(y0 + y1) // 2})\q2\fn{OSD_FONT}\fs{size}\bord0\shad0"
                      rf"\1c&HFFFFFF&\1a&H00&\clip({x0},{y0},{x1},{y1})}}" + _ass_text(band.text))
    return "\n".join(events)


class MpvPlayer:
    def __init__(self, window_id: int):
        _prepare_mpv_runtime()
        import mpv

        # 재생 상태 표시(OSD)의 한국어 글꼴. 맑은 고딕은 모든 Windows에 들어 있어 따로 묶지 않는다.
        # mpv 기본값은 소프트웨어 디코딩(hwdec=no)이라 큰 영상·전체 화면에서 CPU가 밀린다(HWDEC 참고).
        self._player = mpv.MPV(wid=str(window_id), input_default_bindings=False,
                               input_vo_keyboard=False, osc=False, config=False, keep_open=True,
                               osd_font=OSD_FONT, hwdec=HWDEC)
        self.measures_start = True
        self._subtitle_path = None
        self._closing = False
        self._callback_lock = Lock()
        # 화면 번역 띠와 mpv가 영상을 그리는 자리. 창 크기가 바뀌면 같은 띠를 새 자리에 다시 그린다.
        self._bands = ()
        self._osd_dimensions = None

        @self._player.property_observer("osd-dimensions")
        def dimensions_changed(_name, dimensions):
            with self._callback_lock:
                if self._closing or not dimensions or dimensions == self._osd_dimensions:
                    return
                self._osd_dimensions = dict(dimensions)
                if self._bands:
                    self._draw_onscreen_translation()

        # 파일을 연 뒤 기억한 음성 트랙을 고르는 함수(트랙 목록 → 트랙 또는 None). 화면이 play 전에 넘긴다.
        self._audio_chooser = None

        @self._player.event_callback("file-loaded")
        def select_app_subtitle(_event):
            with self._callback_lock:
                if not self._closing:
                    for track in self._app_subtitle_tracks():
                        self._player.sid = track["id"]
                    chooser = self._audio_chooser
                    if chooser is not None:
                        # 맞는 트랙이 없거나 고르기가 실패하면 파일 기본 트랙으로 둔다.
                        try:
                            track = chooser(audio_tracks(self._player.track_list))
                            if track is not None:
                                self._player.aid = track.id
                        except Exception:
                            pass

        self._positions = SimpleQueue()
        self._eof = SimpleQueue()
        self._seeking = True
        self._awaiting_seek = False
        self._initial_start = None

        @self._player.event_callback("seek", "start-file")
        def seek_started(event):
            self._seeking = True
            self._awaiting_seek = False

        @self._player.event_callback("playback-restart")
        def restarted(event):
            # 탐색 도중의 임시 위치는 버리고 실제 재생 재개 위치를 새 기준점으로 보낸다.
            with self._callback_lock:
                if self._closing or self._awaiting_seek:
                    return
                if self.measures_start:
                    playback_timing.shown()
                position = self._player.time_pos
                if position is not None:
                    if self._initial_start is not None:
                        # loadfile의 첫 보고까지 실제 재생된 부분도 포함한다.
                        # 사용자 탐색은 아래 명령 진입점에서 이 시작 기준을 폐기한다.
                        self._positions.put((self._initial_start, True))
                        self._positions.put((position, False))
                        self._initial_start = None
                    else:
                        self._positions.put((position, True))
                self._seeking = False

        @self._player.property_observer("time-pos")
        def position_changed(name, position):
            with self._callback_lock:
                if position is not None and not self._seeking and not self._closing:
                    self._positions.put((position, False))

        @self._player.property_observer("eof-reached")
        def reached_end(name, reached):
            # time-pos는 마지막 프레임 시작까지만 보고할 수 있다. EOF로 마지막 구간을 닫는다.
            with self._callback_lock:
                if reached and not self._closing and not self._seeking:
                    duration = self._player.duration
                    if duration is not None:
                        self._positions.put((duration, False))
                    self._eof.put(True)

        self._load_failures = SimpleQueue()

        @self._player.event_callback("end-file")
        def file_ended(event):
            if event.data.reason == mpv.MpvEventEndFile.ERROR:
                self._load_failures.put((event.data.playlist_entry_id, mpv.ErrorCode.human_readable(event.data.error)))

    def _app_subtitle_tracks(self):
        if self._subtitle_path is None:
            return []
        return [track for track in self._player.track_list
                if track.get("type") == "sub" and track.get("external-filename")
                and Path(track["external-filename"]).resolve() == self._subtitle_path]

    def play(self, path: Path, start: float = 0, *, subtitle: Path | None = None) -> None:
        self._initial_start = start
        self._player.start = start
        self._subtitle_path = subtitle.resolve() if subtitle else None
        # loadfile 옵션으로 전달해 비동기 file-loaded 이전의 sub-add 경합을 피한다.
        options = {"sub-files": str(subtitle)} if subtitle else {}
        self._player.loadfile(str(path), "replace", **options)
        self._player.pause = False

    def set_subtitle(self, path: Path | None) -> None:
        for track in self._app_subtitle_tracks():
            self._player.command("sub-remove", track["id"])
        self._subtitle_path = path.resolve() if path else None
        if path:
            self._player.command("sub-add", str(path), "select")
        else:
            remaining = [track for track in self._player.track_list if track.get("type") == "sub"]
            self._player.sid = remaining[0]["id"] if remaining else "no"

    def take_positions(self) -> tuple[tuple[float, bool], ...]:
        """mpv 스레드의 (위치, 탐색 여부) 보고를 순서대로 UI 스레드에 넘긴다."""
        positions = []
        while True:
            try:
                positions.append(self._positions.get_nowait())
            except Empty:
                return tuple(positions)

    def take_current_file_failure(self) -> str | None:
        with self._callback_lock:
            if self._closing:
                return None
            failures = []
            while not self._load_failures.empty():
                failures.append(self._load_failures.get_nowait())
            if not failures:
                return None
            current = {entry["id"] for entry in self._player.playlist}
            return next((detail for entry, detail in failures if entry in current), None)

    def execute(self, command: Command) -> None:
        if command.kind == CommandType.TOGGLE_PAUSE:
            self._player.cycle("pause")
        elif command.kind == CommandType.SEEK:
            self._initial_start = None
            self._player.command("seek", command.amount, "relative+exact")
        elif command.kind == CommandType.CHANGE_SPEED:
            self._player.speed = playback_speed(self._player.speed, command.amount)
        elif command.kind == CommandType.TOGGLE_SUBTITLES:
            self._player.cycle("sub-visibility")

    def _set(self, name: str, value) -> None:
        """종료가 시작된 뒤에는 해제된 핸들에 닿지 않도록 속성 쓰기를 건너뛴다."""
        with self._callback_lock:
            if not self._closing:
                setattr(self._player, name, value)

    def set_subtitle_delay(self, seconds: float) -> None:
        """자막 시간 맞추기(mpv sub-delay). 양수면 자막이 늦게 나온다. 다음 파일에도 남으므로 영상을 열 때마다 넣는다."""
        self._set("sub_delay", float(seconds))

    def set_volume(self, volume: int) -> None:
        """0~100%. mpv의 100% 넘는 증폭은 쓰지 않는다."""
        self._set("volume", max(0, min(100, volume)))

    def set_muted(self, muted: bool) -> None:
        self._set("mute", bool(muted))

    def set_loudness_normalization(self, enabled: bool) -> None:
        """이름 붙인 필터 하나만 더하거나 뺀다. 재생 중이면 영상을 다시 열지 않고 바로 적용된다."""
        with self._callback_lock:
            if self._closing:
                return
            present = any(entry.get("label") == LOUDNESS_FILTER_LABEL for entry in self._player.af or ())
            if enabled and not present:
                self._player.command("af", "add", LOUDNESS_FILTER)
            elif not enabled and present:
                self._player.command("af", "remove", f"@{LOUDNESS_FILTER_LABEL}")

    def prefer_audio_track(self, chooser) -> None:
        """다음에 여는 파일의 음성 트랙 고르기. play 전에 부른다."""
        self._audio_chooser = chooser

    def audio_tracks(self) -> tuple[AudioTrack, ...]:
        with self._callback_lock:
            if self._closing:
                return ()
            return audio_tracks(self._player.track_list)

    def select_audio_track(self, track_id: int) -> None:
        """재생 위치를 그대로 둔 채 음성 트랙을 바꾼다."""
        self._set("aid", track_id)

    def show_status(self, text: str, duration: float) -> None:
        """재생 상태 표시. 영상 위에 글자를 duration초 보이고 저절로 지운다.

        client API 명령은 ${...} 속성 확장을 하지 않으므로 문구가 그대로 보인다.
        종료가 시작된 뒤에는 해제된 핸들에 닿지 않도록 표시를 생략한다.
        """
        with self._callback_lock:
            if not self._closing:
                self._player.command("show-text", text, round(duration * 1000))

    def show_onscreen_translation(self, bands: tuple[OnScreenBand, ...]) -> None:
        """화면 번역 띠 묶음을 오버레이 하나로 그린다. 창 크기가 바뀌면 같은 묶음을 다시 그린다."""
        with self._callback_lock:
            if self._closing:
                return
            self._bands = tuple(bands)
            self._draw_onscreen_translation()

    def clear_onscreen_translation(self) -> None:
        with self._callback_lock:
            if self._closing:
                return
            self._bands = ()
            self._player.command("osd-overlay", ONSCREEN_OVERLAY_ID, "none", "")

    def _draw_onscreen_translation(self) -> None:
        """_callback_lock 안에서 부른다. 영상 자리를 아직 모르면 osd-dimensions 보고 때 그린다."""
        if self._osd_dimensions is None:
            return
        data = onscreen_overlay_events(self._bands, self._osd_dimensions)
        if data is not None:
            self._player.command("osd-overlay", ONSCREEN_OVERLAY_ID, "ass-events", data,
                                 self._osd_dimensions["w"], self._osd_dimensions["h"], 0, "no", "no")

    def set_subtitles_raised(self, raised: bool) -> None:
        """받아쓰기 자막을 화면 위로 비켜 두거나(top) 기본 자리(bottom)로 돌린다."""
        with self._callback_lock:
            if not self._closing:
                self._player.sub_align_y = "top" if raised else "bottom"

    def pause(self) -> None:
        """토글과 달리 이미 멈춘 재생은 그대로 둔다."""
        self._player.pause = True

    @property
    def paused(self) -> bool:
        return bool(self._player.pause)

    def video_frame(self) -> VideoFrame | None:
        """지금 보이는 영상 프레임(자막·재생 상태 표시 제외). 영상이 아직 없거나 종료 중이면 None.

        mpv screenshot-raw의 bgr0 화소(한 화소 4바이트)를 그대로 돌려준다. 회전·화면비를 반영한 표시 모양이다.
        """
        with self._callback_lock:
            if self._closing:
                return None
            frame = self._player.command("screenshot-raw", "video")
        if not frame or frame.get("format") != "bgr0":
            return None
        return VideoFrame(frame["w"], frame["h"], frame["stride"], bytes(frame["data"]))

    def take_eof(self) -> bool:
        reached = False
        while True:
            try:
                reached = self._eof.get_nowait() or reached
            except Empty:
                return reached

    def playback_options(self) -> tuple[float, bool]:
        """모아보기의 항목 전환에도 사용자가 정한 배속과 자막 표시를 유지한다."""
        return self._player.speed, self._player.sub_visibility

    def apply_playback_options(self, options: tuple[float, bool]) -> None:
        self._player.speed, self._player.sub_visibility = options

    def stop(self) -> None:
        with self._callback_lock:
            if self._closing:
                return
            self._seeking = True
            self.take_positions()
            self.take_eof()
            self._player.command("stop")

    def seek_to(self, position: float, *, resume: bool = False) -> None:
        with self._callback_lock:
            self._seeking = self._awaiting_seek = True
            self.take_positions()
            self.take_eof()
            # 모아보기의 새 항목은 요청 시작점부터 센다. 첫 보고 자체는 seeked=True다.
            self._initial_start = position if resume else None
            self._player.command("seek", position, "absolute+exact")
            if resume:
                self._player.pause = False

    def prepare_close(self) -> None:
        """위치 보고의 경계를 확정한다. 뒤의 native 해제는 다른 스레드에서 가능하다."""
        with self._callback_lock:
            if self._closing:
                return
            self._closing = True
            try:
                self._player.pause = True
            except Exception:
                # 이미 죽은 native 코어는 pause도 거부할 수 있다. 보고 경계는
                # 닫은 채 두고 close의 terminate로 자원 해제를 계속한다.
                pass

    def close(self) -> None:
        # 콜백의 native handle 접근을 끝낸 뒤 핸들을 해제한다.
        # terminate는 이벤트 스레드를 기다리므로 lock 밖에서 실행한다.
        self.prepare_close()
        self._player.terminate()

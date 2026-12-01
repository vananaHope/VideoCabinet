"""진행 막대 미리보기: 재생 중인 영상 하나의 미리보기 장면을 뒤에서 만들고 시각으로 찾는다.

바깥에서는 준비 시작(`prepare`)·멈추기(`stop`)·장면 찾기(`frame`)만 쓴다. 영상 고르기·경로와 지문 확인·
취소는 이 모듈 안에 숨긴다. 실패(파일 없음·지문 불일치·ffmpeg 실패·드라이브 분리)는 조용히 멈추고 로그만 남긴다.
"""

from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
import logging
import math
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Protocol

from .library import _fingerprint

# 영상 길이와 상관없이 최대 장수와 장면 사이 최소 간격. 짧은 영상은 촘촘하고, 긴 영상도 준비 시간이 묶인다.
PREVIEW_FRAME_LIMIT = 100
PREVIEW_MIN_INTERVAL = 1.0
# 장면 그림의 긴 변 길이(px). 가로 영상은 폭이 이 값이고, 세로 영상은 높이가 이 값이다.
PREVIEW_SIZE = 160

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreviewFrame:
    """미리보기 장면 하나. image는 JPEG 바이트다."""
    seconds: float
    image: bytes


class PreviewMedia(Protocol):
    def capture_frames(self, path: Path, times: Iterable[float], *, size: int,
                       cancellation: Event) -> Iterator[tuple[float, bytes]]: ...


def preview_times(duration: float) -> tuple[float, ...]:
    """영상 길이를 칸으로 나눈 각 칸 가운데 시각. 길이를 모르면(0 이하) 장면이 없다."""
    if not duration or not math.isfinite(duration) or duration <= 0:
        return ()
    count = max(1, min(PREVIEW_FRAME_LIMIT, int(duration // PREVIEW_MIN_INTERVAL)))
    step = duration / count
    return tuple((index + 0.5) * step for index in range(count))


def coarse_first(times: tuple[float, ...]) -> list[float]:
    """처음·끝·가운데 → 그 사이 순서. 준비 도중에도 막대 전체에서 대충의 장면이 나온다."""
    if len(times) <= 2:
        return list(times)
    order, spans = [0, len(times) - 1], [(0, len(times) - 1)]
    while spans:
        next_spans = []
        for low, high in spans:
            if high - low < 2:
                continue
            middle = (low + high) // 2
            order.append(middle)
            next_spans += [(low, middle), (middle, high)]
        spans = next_spans
    return [times[index] for index in order]


class _Preparation:
    def __init__(self, video_id: int):
        self.video_id = video_id
        self.cancellation = Event()
        self.times: list[float] = []  # 준비된 장면 시각(정렬)
        self.images: dict[float, bytes] = {}


class SeekPreviews:
    """PlaybackHub 리스너. 재생이 시작되면 그 영상의 장면을 뒤에서 만든다. 같은 영상이면 이어서 쓴다."""

    def __init__(self, media, source: Callable[[int], tuple[Path, str, float]]):
        # source(video_id) -> (재생할 경로, 지문, 길이). 경로가 없으면 ValueError를 낸다.
        self._media = media
        self._source = source
        self._lock = Lock()
        self._current: _Preparation | None = None
        self._listeners: list[Callable[[int], None]] = []

    def subscribe(self, listener: Callable[[int], None]) -> None:
        """새 장면이 준비될 때마다 영상 ID로 부른다. 준비 스레드에서 부르므로 화면은 자기 스레드로 넘겨야 한다."""
        self._listeners.append(listener)

    # PlaybackHub 리스너
    def playback_started(self, session, position: float) -> None:
        self.prepare(session.video_id)

    def playback_position(self, session, position: float, seeked: bool) -> None:
        pass

    def playback_ended(self, session, position: float) -> None:
        # 영상 전환(끝 → 시작)에서 같은 영상이면 이어 쓰도록 여기서는 멈추지 않는다. 재생 종료는 stop을 부른다.
        pass

    def prepare(self, video_id: int) -> None:
        """이 영상의 준비를 시작한다. 다른 영상의 준비는 취소한다. 같은 영상이면 그대로 둔다."""
        capture = getattr(self._media, 'capture_frames', None)
        with self._lock:
            current = self._current
            if current is not None and current.video_id == video_id:
                return
            if current is not None:
                current.cancellation.set()
            self._current = preparation = _Preparation(video_id)
        if capture is None:
            return
        Thread(target=self._run, args=(preparation, capture), name='seek-preview', daemon=True).start()

    def stop(self) -> None:
        """준비를 멈추고 장면을 버린다."""
        with self._lock:
            current, self._current = self._current, None
        if current is not None:
            current.cancellation.set()

    def frame(self, video_id: int, seconds: float) -> PreviewFrame | None:
        """이 영상에서 이 시각에 가장 가까운 준비된 장면. 메모리의 현재 영상 목록에서만 찾는다."""
        with self._lock:
            current = self._current
            if current is None or current.video_id != video_id or not current.times:
                return None
            times = current.times
            index = bisect_left(times, seconds)
            nearby = times[max(0, index - 1):index + 1]
            nearest = min(nearby, key=lambda t: abs(t - seconds))
            return PreviewFrame(nearest, current.images[nearest])

    def _run(self, preparation: _Preparation, capture) -> None:
        cancellation = preparation.cancellation
        try:
            path, fingerprint, duration = self._source(preparation.video_id)
            if cancellation.is_set():
                return
            if _fingerprint(path) != fingerprint:
                logger.info('미리보기 장면을 만들지 않음: 지문이 다른 파일 (영상 %s)', preparation.video_id)
                return
            times = coarse_first(preview_times(duration))
            for seconds, image in capture(path, times, size=PREVIEW_SIZE, cancellation=cancellation):
                if cancellation.is_set():
                    return
                with self._lock:
                    if self._current is not preparation or cancellation.is_set():
                        return
                    if seconds not in preparation.images:
                        preparation.times.insert(bisect_left(preparation.times, seconds), seconds)
                    preparation.images[seconds] = image
                for listener in self._listeners:
                    try:
                        listener(preparation.video_id)
                    except Exception:  # 알림을 받는 쪽의 실패가 준비를 멈추지 않게 한다.
                        logger.exception('미리보기 장면 알림 실패')
        except (OSError, ValueError, RuntimeError) as error:
            if not cancellation.is_set():
                logger.info('미리보기 장면 준비를 멈춤 (영상 %s): %s', preparation.video_id, error)

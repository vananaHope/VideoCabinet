"""영상을 고른 때부터 첫 화면이 나올 때까지 걸린 시간을 앱 로그에 한 줄로 남긴다(#492).

설치판에서도 `logs/app.log`의 "재생 시작 시간" 줄로 읽을 수 있다. 파일 이름과 위치는 적지 않는다.
"""
import logging
import time

_requested = None


def requested(at):
    """at(`time.perf_counter()`)에 고른 영상을 곧 연다. 이전 엔진을 닫은 뒤에 불러야 그 엔진의 늦은 신호로 끝나지 않는다."""
    global _requested
    _requested = at


def shown():
    """mpv가 재생을 시작했다. 요청 뒤 처음 한 번만 남기고, 탐색 뒤의 재개는 남기지 않는다."""
    global _requested
    started, _requested = _requested, None
    if started is not None:
        logging.getLogger(__name__).info('재생 시작 시간: %.0fms', (time.perf_counter() - started) * 1000)

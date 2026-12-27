"""앱을 켤 때 단계마다 걸린 시간을 재서 앱 로그에 한 줄로 남긴다(#493).

파이썬 쪽 시각(`mark`)과 웹 셸이 남긴 시각(문서 시작, 첫 그림, 첫 목록)을 같은 벽시계(에포크 ms)로 모아
프로세스가 만들어진 때부터의 경과로 바꾼다. 설치판에서도 `logs/app.log`의 "시작 단계 시간" 줄로 읽을 수 있고,
`scripts/measure_startup.py`는 이 결과(`last_report`)를 받아 여러 번 잰 값을 모은다.
"""

import json
import logging
import sys
import time

# 웹 셸의 라이브러리 페이지가 첫 데이터로 목록을 그린 뒤 남기는 performance mark 이름(frontend/src/lib/startup-timing.ts).
FIRST_LIST_MARK = 'mvm-library-first-list'

# 시각 이름과 뜻. 요약은 이 순서가 아니라 실제 시각 순서로 늘어놓는다.
POINTS = {
    'process': '프로세스 생성',
    'python': '파이썬 main 시작',
    'imports': '모듈 읽기 끝',
    'qt_app': 'Qt 앱 준비',
    'core': '코어 준비(단일 인스턴스·백업 복원 포함)',
    'window': '주 창 만들기 끝(웹 셸 생성·문서 읽기 시작)',
    'shown': '주 창 표시',
    'web_document': '웹 문서 시작',
    'web_first_paint': '웹 첫 칠하기',
    'loaded': '셸·라이브러리 준비 알림',
    'first_list': '첫 목록 그림',
    'cover': '지난 화면 그림',
}

# 이슈 #493의 단계: (이름, 시작 시각, 끝 시각). 시작 시각이 없으면 앞 대안을 쓴다.
STAGES = (
    ('Qt 앱까지', ('process', 'python'), 'qt_app'),
    ('코어 준비', ('qt_app',), 'core'),
    ('웹 셸 로드', ('core',), 'loaded'),
    ('첫 목록 그리기', ('loaded',), 'first_list'),
)

# 웹 셸에서 읽을 시각. performance 시각은 timeOrigin(에포크 ms) 기준이므로 더해서 에포크 ms로 바꾼다.
_WEB_MARKS = """JSON.stringify((() => {
  const at = name => { const entry = performance.getEntriesByName(name)[0]; return entry ? performance.timeOrigin + entry.startTime : null }
  return { web_document: performance.timeOrigin, web_first_paint: at('first-contentful-paint'), first_list: at('%s') }
})())""" % FIRST_LIST_MARK
# 첫 목록 표시는 준비 알림 뒤 두 프레임 안에 남는다. 창이 숨어 프레임이 멈추면 이만큼 기다린 뒤 없는 채로 남긴다.
_WEB_ATTEMPTS = 190
_WEB_RETRY_MS = 16

_marks = {}
# 이번 실행의 마지막 요약. 첫 목록을 그린 뒤 채워진다.
last_report = None
_first_list_listeners = []


def _precise_clock():
    """에포크 ms를 돌려주는 함수. Windows의 time.time()은 Python 3.10에서 약 16ms 단위라 정밀 시계를 쓴다."""
    if sys.platform == 'win32':
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL('kernel32')
            read = kernel32.GetSystemTimePreciseAsFileTime
            read.argtypes = (ctypes.POINTER(wintypes.FILETIME),)
            read.restype = None

            def now():
                value = wintypes.FILETIME()
                read(ctypes.byref(value))
                return _filetime_ms(value)
            now()
            return now
        except (AttributeError, OSError):
            pass
    return lambda: time.time() * 1000


def _filetime_ms(value):
    # FILETIME은 1601-01-01부터의 100ns 단위다.
    return ((value.dwHighDateTime << 32) | value.dwLowDateTime) / 10_000 - 11_644_473_600_000


epoch_ms = _precise_clock()


def process_created_ms():
    """이 프로세스가 만들어진 에포크 ms. 알 수 없으면 None(Windows 밖)."""
    if sys.platform != 'win32':
        return None
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32')
        current = kernel32.GetCurrentProcess
        current.restype = wintypes.HANDLE
        times = kernel32.GetProcessTimes
        times.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
        times.restype = wintypes.BOOL
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not times(current(), ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return _filetime_ms(created)
    except (AttributeError, OSError):
        return None


def mark(name):
    """이름 붙인 시각을 남긴다. 같은 이름은 처음 시각만 둔다."""
    _marks.setdefault(name, epoch_ms())


def summarize(marks):
    """에포크 ms 시각들을 시작점(프로세스 생성, 없으면 파이썬 시작)부터의 ms로 바꾸고 단계 시간을 구한다."""
    marks = {name: value for name, value in marks.items() if value is not None}
    origin_name = 'process' if 'process' in marks else 'python'
    origin = marks[origin_name]
    points = {name: round(value - origin, 1) for name, value in sorted(marks.items(), key=lambda item: item[1])}
    stages = {}
    for label, starts, end in STAGES:
        start = next((name for name in starts if name in points), None)
        if start is not None and end in points:
            elapsed = points[end] - points[start]
            if end == 'first_list':
                # 웹이 보낸 준비 알림을 Python이 늦게 받으면 이미 목록이 그려져 있다.
                # 두 시각은 그대로 남기고 알림 뒤 추가로 기다린 시간만 센다.
                elapsed = max(0.0, elapsed)
            stages[label] = round(elapsed, 1)
    return {'origin': origin_name, 'points': points, 'stages': stages}


def describe(report):
    """로그 한 줄로 읽을 수 있는 요약."""
    stages = ', '.join(f'{label} {value:g}' for label, value in report['stages'].items())
    total = report['points'].get('first_list')
    head = f'첫 목록까지 {total:g}ms' if total is not None else '첫 목록 시각 없음'
    return f'시작 단계 시간: {head} ({stages}) {json.dumps(report, ensure_ascii=False)}'


def watch(window):
    """주 창의 첫 화면 준비를 기다려 웹 시각을 모으고 앱 로그에 남긴다. window.show() 전에 부른다.

    재기는 시작을 막지 않는다. 웹 셸이 없는 창이면 아무것도 하지 않는다.
    """
    host = getattr(window, 'web_host', None)
    if host is None:
        return

    def loaded():
        host.frontend_loaded.disconnect(loaded)
        mark('loaded')
        collect(_WEB_ATTEMPTS)

    def collect(attempts):
        from shiboken6 import isValid
        if isValid(host):
            host.engine_page.runJavaScript(_WEB_MARKS, lambda result: received(result, attempts))

    def received(result, attempts):
        try:
            web = json.loads(result) if isinstance(result, str) else {}
        except ValueError:
            web = {}
        if web.get('first_list') is None and attempts > 1:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(_WEB_RETRY_MS, host, lambda: collect(attempts - 1))
            return
        finish({name: value for name, value in web.items() if isinstance(value, (int, float))})

    host.frontend_loaded.connect(loaded)


def on_first_list(callback):
    """watch()가 첫 목록 시각을 읽으면(못 읽고 상한에 닿아도) callback()을 한 번 부른다."""
    _first_list_listeners.append(callback)


def finish(web_marks):
    global last_report
    # 화면 쪽 처리(지난 화면 걷기)를 요약보다 먼저 한다. 요약이 실패해도 막히지 않는다.
    listeners, _first_list_listeners[:] = list(_first_list_listeners), []
    for callback in listeners:
        try:
            callback()
        except Exception:
            logging.getLogger(__name__).exception('첫 목록 뒤 처리 실패')
    marks = dict(_marks)
    marks['process'] = process_created_ms()
    for name, value in web_marks.items():
        marks.setdefault(name, value)
    last_report = summarize(marks)
    logging.getLogger(__name__).info(describe(last_report))
    return last_report

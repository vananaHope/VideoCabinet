"""각 pytest 프로세스에서 Qt를 불러오기 전에 테스트 환경을 준비한다."""
from collections import Counter
import os
import logging
import sqlite3
import subprocess
import sys

import pytest

from shards import Shard

SHARD = pytest.StashKey()

# xdist 작업자도 테스트 수집 전에 이 모듈을 읽는다. 일부 UI 모듈의
# import 순서에 기대지 않고 offscreen과 GPU 비활성 기본값을 적용한다.
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
# 컨테이너처럼 root로 실행하면 Chromium은 sandbox를 끄지 않으면 시작하지 않는다.
os.environ.setdefault('QTWEBENGINE_CHROMIUM_FLAGS',
                      '--disable-gpu --no-sandbox' if getattr(os, 'geteuid', lambda: -1)() == 0 else '--disable-gpu')


@pytest.fixture
def deeply_nested_json():
    """문법은 맞아도 표준 JSON 디코더가 읽을 수 없는 깊이의 저장 기록."""
    depth = sys.getrecursionlimit() + 1
    return '[' * depth + '0' + ']' * depth


@pytest.fixture
def make_directory_link():
    """일회용 폴더 안에서 Windows 정션과 POSIX 심볼릭 링크를 같은 조건으로 검사한다."""
    def create(link, target):
        if sys.platform == 'win32':
            subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', link, target], check=True, capture_output=True)
        else:
            link.symlink_to(target, target_is_directory=True)

    return create


@pytest.fixture(autouse=True)
def restore_app_logger():
    logger = logging.getLogger('my_video_manager')
    handlers, level = list(logger.handlers), logger.level
    try:
        yield
    finally:
        for handler in tuple(logger.handlers):
            if handler not in handlers:
                logger.removeHandler(handler)
                handler.close()
        logger.handlers[:] = handlers
        logger.setLevel(level)


@pytest.fixture(autouse=True)
def skip_web_shell_on_unsupported_platforms(monkeypatch):
    """Linux는 위젯 단위로 입력을 받아 Windows와 같이 웹 셸을 검사한다."""
    if sys.platform in ('win32', 'linux'):
        yield
        return
    from my_video_manager import web_shell
    skipped = []

    def skip(*args, **kwargs):
        skipped.append(True)
        pytest.skip('웹 셸 테스트는 Windows와 Linux에서 실행한다')

    monkeypatch.setattr(web_shell.WebShellHost, '__init__', skip)
    yield
    if skipped:
        # 만들다 만 MainWindow는 순환 참조로 남아 나중에 아무 때나 치워진다. 병렬 실행에서는 그때가 다른 스레드이거나
        # 다른 테스트의 이벤트 처리 중일 수 있어 작업자가 죽는다. 건너뛴 그 자리(메인 스레드)에서 바로 치운다.
        import gc
        gc.collect()


@pytest.fixture
def name_ordered_scandir(monkeypatch):
    """NTFS처럼 폴더 항목을 이름순으로 돌려준다. ext4 등은 순회 순서가 정해져 있지 않다.

    Windows에서는 실제 NTFS 순서를 그대로 쓴다.
    """
    if sys.platform == 'win32':
        return
    original = os.scandir

    class Entries:
        def __init__(self, entries):
            self._entries = entries

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def __iter__(self):
            return iter(self._entries)

        def close(self):
            pass

    def scandir(path='.'):
        with original(path) as entries:
            return Entries(sorted(entries, key=lambda entry: entry.name.upper()))

    monkeypatch.setattr(os, 'scandir', scandir)


_sqlite_connect = sqlite3.connect


def _connect_without_sync(*args, **kwargs):
    connection = _sqlite_connect(*args, **kwargs)
    # synchronous는 스키마를 읽어 다른 연결의 쓰기 잠금을 기다릴 수 있다. 잠금 테스트의 대기 시간을 바꾸지 않게
    # 기다리지 않고 시도하고, 잠겨 있거나 DB가 아닌 파일이면 이 연결만 기본 동기화로 둔다. 그런 오류는 앱이
    # 연결을 받은 뒤 처음 읽을 때 직접 만나야 한다(여기서 올리면 연결이 닫히지 않아 Windows에서 파일이 잠긴다).
    # busy_timeout 자체는 DB를 읽지 않는다.
    timeout = kwargs.get('timeout', args[1] if len(args) > 1 else 5.0)
    try:
        connection.execute('PRAGMA busy_timeout = 0')
        try:
            connection.execute('PRAGMA synchronous = OFF')
        except sqlite3.DatabaseError:
            pass
        connection.execute(f'PRAGMA busy_timeout = {int(timeout * 1000)}')
    except BaseException:
        connection.close()
        raise
    return connection


@pytest.fixture(autouse=True)
def sqlite_without_sync(monkeypatch):
    """테스트 DB는 커밋마다 디스크에 동기화하지 않는다.

    앱 DB를 새로 만들면 스키마 설치만으로 fsync가 약 270번 일어나 Windows 러너에서 준비 단계가 수십 초씩 걸린다.
    전원이 꺼질 때의 내구성만 잃고 트랜잭션·잠금·저널 동작은 그대로다. 하위 프로세스에는 적용되지 않는다.
    """
    monkeypatch.setattr(sqlite3, 'connect', _connect_without_sync)


@pytest.fixture(autouse=True)
def offline_update_check(monkeypatch):
    """앱 창의 시작 업데이트 확인을 포함해 어떤 테스트도 실제 GitHub에 요청하지 않게 기본 전송을 막는다.

    업데이트 테스트는 가짜 http 어댑터를 직접 넘긴다. 전송 자체의 테스트는 update_http를 직접 쓴다.
    """
    from my_video_manager import update_check

    class Offline:
        def get(self, url, *, max_bytes, cancellation=None):
            raise OSError('tests must not access the network')

    monkeypatch.setattr(update_check, 'UrllibUpdateHttp', Offline)


@pytest.fixture(scope="session")
def qapp():
    """단독 실행에서도 QWidget보다 먼저 QApplication을 만들고 정리를 마친다."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def pytest_configure(config):
    shard = os.environ.get('MVM_TEST_SHARD')
    try:
        config.stash[SHARD] = Shard(shard) if shard else None
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None


def pytest_ignore_collect(collection_path, config):
    """다른 조각이 맡은 테스트 파일은 import하지 않는다."""
    shard = config.stash[SHARD]
    return True if shard and shard.skips_file(collection_path.name) else None


def pytest_collection_modifyitems(config, items):
    """여러 조각이 나눠 맡은 파일에서 이 조각의 테스트만 남긴다. frontend_tools 테스트는 조각이 아니라 CI의 Linux 작업이 돌린다."""
    # 테스트가 띄우는 하위 pytest(단일 nodeid 실행)가 조각 설정을 물려받아 모두 제외되지 않게 지운다.
    os.environ.pop('MVM_TEST_SHARD', None)
    shard = config.stash[SHARD]
    if not shard:
        return
    keep, seen = set(), Counter()
    for item in sorted(items, key=lambda item: item.nodeid):
        if item.get_closest_marker('frontend_tools'):
            continue
        name = item.path.name
        if shard.keeps(name, seen[name]):
            keep.add(item)
        seen[name] += 1
    deselected = [item for item in items if item not in keep]
    items[:] = [item for item in items if item in keep]
    config.hook.pytest_deselected(items=deselected)


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_teardown(item, nextitem):
    """테스트가 끝난 뒤 보이는 최상위 창이 남으면 그 테스트를 실패로 알린다.

    offscreen에서 커서 이동은 같은 자리의 노출된 창 중 먼저 만든 창으로 가므로,
    남은 창은 뒤 테스트의 마우스 올림을 가로챈다(#408). 다음 테스트를 위해 숨긴 뒤 알린다.
    """
    result = yield
    if 'PySide6.QtWidgets' not in sys.modules:
        return result
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        return result
    left = [widget for widget in QApplication.topLevelWidgets() if widget.isVisible()]
    for widget in left:
        widget.hide()
    if left:
        names = ", ".join(type(widget).__name__ for widget in left)
        raise AssertionError(f"테스트가 보이는 최상위 창을 남겼다: {names}. 픽스처 정리에서 닫아야 한다.")
    return result

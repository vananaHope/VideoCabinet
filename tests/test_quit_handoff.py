"""종료 정리 중의 재실행과 복원 재시작: 실제 진입점(__main__.main)을 자식 프로세스로 돌려 종료 순서를 본다."""
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from test_web_library_data import core  # noqa: F401
from wait_helpers import CHILD_READY_TIMEOUT

# 실제 진입점을 그대로 돌린다. 화면·엔진 대신 경계(미디어, 업데이트 서버, 알림 창)만 바꾸고,
# 소유권·작업자 대기·DB 닫기의 순서를 기록한다. 진행 신호와 보고는 파일로 주고받는다.
APP = r'''
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

mode, data, signals = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
script = Path(__file__).resolve()
if mode == 'restarted':
    # 분리 실행된 프로세스는 부모가 출력을 받지 못한다.
    sys.stdout = sys.stderr = open(signals / 'restarted.log', 'w', encoding='utf-8')
database = data / 'library.sqlite3'
sys.argv = ['my-video-manager', '--data-dir', str(data)]
state = dict(mode=mode, events=[], errors=[])


def note(event):
    state['events'].append(event)


def signal(name):
    (signals / name).write_text('', encoding='utf-8')


def wal_files():
    return [suffix for suffix in ('-wal', '-shm') if Path(str(database) + suffix).exists()]


from PySide6.QtCore import QRunnable, QThreadPool, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from my_video_manager import __main__, adapters, backup_recovery, single_instance, ui, update_check, update_http
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager import last_screen


if mode == 'restarted':
    # 예약 직후 프로세스가 죽어 정상 종료의 그림 정리가 생략된 상태를 재현한다.
    (data / 'last-screen.png').write_bytes(b'old')
    (data / 'last-screen.json').write_text(json.dumps(
        dict(version=1, geometry='', rect=[0, 0, 20, 20], ratio=1)))
    apply_restore = backup_recovery.apply_pending_backup_restore

    def apply(database, *, instance):
        state['picture_before_restore'] = last_screen.read(data).picture is not None
        return apply_restore(database, instance=instance)

    backup_recovery.apply_pending_backup_restore = apply
    last_screen.show_cover = lambda directory: note('show cover')


class Media:
    def read(self, path):
        return MediaInfo(100, 'matroska')

    def capture(self, path, destination, seconds):
        destination.write_bytes(b'thumbnail')


class Offline:
    def get(self, url, *, max_bytes, cancellation=None):
        raise update_http.UpdateCheckError('offline')


adapters.FFmpegMediaReader = Media
update_check.UrllibUpdateHttp = update_http.UrllibUpdateHttp = Offline
# 알림 창은 offscreen 자식에서 닫을 사람이 없다. 띄우는 대신 내용을 보고에 남긴다.
QMessageBox.critical = QMessageBox.warning = staticmethod(lambda *args: state['errors'].append(str(args[-1])))

real_start = single_instance.SingleInstance.start
real_stop = single_instance.SingleInstance.stop_answering
real_release = single_instance.SingleInstance.close
real_close = AppCore.close


def start(self):
    signal(mode + '-asking')
    began = time.monotonic()
    owner = real_start(self)
    state.update(owner=owner, waited=time.monotonic() - began, wal_at_start=wal_files(),
                 previous_closed=(signals / 'first-database-closed').exists())
    return owner


def stop_answering(self):
    real_stop(self)
    note('stopped answering')


def release(self):
    real_release(self)
    note('lock released')


def close(self):
    real_close(self)
    note('database closed')
    state['wal_after_close'] = wal_files()
    signal(mode + '-database-closed')


single_instance.SingleInstance.start = start
single_instance.SingleInstance.stop_answering = stop_answering
single_instance.SingleInstance.close = release
AppCore.close = close
entered = threading.Event()


def quitting():
    note('quitting')
    signal(mode + '-quitting')


class Stalled(QRunnable):
    """DB를 쓰는 백그라운드 작업자. 두 번째 실행이 기다리는 것을 부모가 확인할 때까지 끝나지 않는다."""

    def __init__(self, core):
        super().__init__()
        self.core = core

    def run(self):
        self.core.videos()
        entered.set()
        deadline = time.monotonic() + STALL_SECONDS
        while not (signals / 'release').exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.core.videos()
        note('worker finished')


class Window(ui.MainWindow):
    def __init__(self, core):
        app = QApplication.instance()
        # MainWindow가 작업자 대기를 연결하기 전에 연결한다. 소유권의 응답 중지 뒤, 작업자 대기 앞에 불린다.
        app.aboutToQuit.connect(quitting)
        super().__init__(core)
        state['started'] = True
        if mode == 'restarted':
            restore = core.backup_restore_status()
            state.update(restore=restore.status if restore else None, titles=sorted(video.title for video in core.videos()))
        QTimer.singleShot(SAFETY_MS, app.quit)
        QTimer.singleShot(0, self.begin)

    def begin(self):
        if mode == 'first':
            QThreadPool.globalInstance().start(Stalled(self.core))
        elif mode == 'restart':
            archive = self.core.create_backup(data.parent / 'backup.zip').path
            self.core.rename_video(self.core.videos()[0].id, 'renamed after backup')
            state['renamed'] = sorted(video.title for video in self.core.videos())
            self.core.request_backup_restore(archive)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.leave)
        self.poll.start(20)

    def leave(self):
        # 작업자가 DB를 쓰기 시작한 뒤에, 시작 검사처럼 완전 종료를 막는 작업이 없을 때 종료한다.
        if (mode == 'first' and not entered.is_set()) or self.tray.quit_blocker():
            return
        self.poll.stop()
        (self.tray.restart if mode == 'restart' else self.tray.quit)()

    def wait_for_database_workers(self):
        note('waiting for workers')
        super().wait_for_database_workers()
        note('workers done')


ui.MainWindow = Window
backup_recovery.restart_command = lambda directory: (sys.executable, [str(script), 'restarted', str(data), str(signals)])
try:
    status = __main__.main()
except BaseException:
    state['errors'].append(traceback.format_exc())
    status = 99
state.update(status=status, wal=wal_files())
report = signals / (mode + '.json')
report.with_suffix('.tmp').write_text(json.dumps(state), encoding='utf-8')
os.replace(report.with_suffix('.tmp'), report)
__main__.exit_process(status)
'''

QUIT_ORDER = ['stopped answering', 'quitting', 'waiting for workers', 'workers done', 'database closed', 'lock released']


@pytest.fixture
def app_process(tmp_path, core):
    titles = sorted(video.title for video in core.videos())
    core.set_automatic_update_check_enabled(False)
    core.close()
    script = tmp_path / 'app_process.py'
    script.write_text(APP.replace('STALL_SECONDS', str(int(CHILD_READY_TIMEOUT * 3))).replace('SAFETY_MS', str(int(CHILD_READY_TIMEOUT * 900))),
                      encoding='utf-8')
    signals = tmp_path / 'signals'
    signals.mkdir()
    started = []

    def logs():
        return '\n'.join(f'--- {path.name}\n' + path.read_text(encoding='utf-8', errors='replace')[-4000:]
                         for path in sorted([*tmp_path.glob('*.log'), *signals.glob('*.log'), *signals.glob('*.json')]))

    def start(mode):
        log = (tmp_path / f'{mode}.log').open('wb')
        process = subprocess.Popen([sys.executable, str(script), mode, str(core.database.parent), str(signals)],
                                   stdout=log, stderr=subprocess.STDOUT,
                                   env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
                                        'QTWEBENGINE_CHROMIUM_FLAGS': '--disable-gpu'})
        started.append((process, log))
        return process

    def wait(name):
        deadline = time.monotonic() + CHILD_READY_TIMEOUT
        while not (signals / name).exists():
            assert time.monotonic() < deadline, f'{name} 신호가 오지 않았습니다\n' + logs()
            time.sleep(0.02)

    def finish(process):
        try:
            status = process.wait(CHILD_READY_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise AssertionError('앱 프로세스가 끝나지 않았습니다\n' + logs()) from None
        assert status == 0, logs()

    def report(mode):
        wait(mode + '.json')
        return json.loads((signals / (mode + '.json')).read_text(encoding='utf-8'))

    yield SimpleNamespace(start=start, wait=wait, finish=finish, report=report, signals=signals, titles=titles)
    for process, log in started:
        if process.poll() is None:
            process.kill()
        process.wait()
        log.close()


def test_relaunch_during_quit_cleanup_waits_then_starts(app_process):
    first = app_process.start('first')
    app_process.wait('first-quitting')
    second = app_process.start('second')
    app_process.wait('second-asking')
    time.sleep(1.5)
    # 첫 실행은 창을 숨긴 채 DB 작업자를 기다리는 중이다. 두 번째 실행은 조용히 끝나지도, 오류로 끝나지도 않고 기다린다.
    assert first.poll() is None and second.poll() is None
    assert not (app_process.signals / 'first-database-closed').exists()
    (app_process.signals / 'release').write_text('', encoding='utf-8')
    app_process.finish(first)
    app_process.finish(second)
    old, new = app_process.report('first'), app_process.report('second')
    # 응답 중지 → 작업자 정리 → DB 연결 닫기 → 소유권 해제. DB를 닫은 시점에 WAL 파일이 남지 않는다.
    assert old['events'] == [*QUIT_ORDER[:3], 'worker finished', *QUIT_ORDER[3:]]
    assert (old['wal_after_close'], old['errors']) == ([], [])
    # 두 번째 실행은 첫 실행이 DB를 닫고 소유권을 놓은 뒤에야 소유자가 되어 창까지 정상 기동했다.
    assert (new['owner'], new['previous_closed'], new['wal_at_start'], new.get('started')) == (True, True, [], True)
    assert new['waited'] >= 1.4
    assert (new['events'], new['wal'], new['errors']) == (QUIT_ORDER, [], [])


def test_restart_with_scheduled_restore_applies_it_in_new_process(app_process):
    app_process.finish(app_process.start('restart'))
    old, new = app_process.report('restart'), app_process.report('restarted')
    assert 'renamed after backup' in old['renamed']
    assert (old['events'], old['wal_after_close'], old['errors']) == (QUIT_ORDER, [], [])
    # 이전 프로세스가 DB와 소유권을 놓은 뒤 새 프로세스가 곧바로 소유자가 되어 예약된 복원을 적용했다.
    assert (new['owner'], new.get('started'), new['restore'], new['titles']) == (True, True, 'applied', app_process.titles)
    assert not new['picture_before_restore']
    assert (new['events'], new['wal'], new['errors'], new['status']) == (QUIT_ORDER, [], [], 0)


def test_app_process_waits_for_threads_and_flushes_output_but_skips_teardown(tmp_path):
    # mpv 해제 같은 일반 스레드는 끝까지 기다리고, 쉬고 있는 executor에는 붙잡히지 않는다.
    script = tmp_path / 'leaving.py'
    script.write_text('''
import atexit, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from my_video_manager import __main__

def release():
    time.sleep(0.5)
    Path(sys.argv[1]).write_text('released')

def main():
    import PySide6.QtWidgets
    atexit.register(print, 'torn down')
    executor = ThreadPoolExecutor(1)
    executor.submit(int).result()
    threading.Thread(target=release).start()
    sys.stdout.write('last words')
    return 3

__main__.main = main
__main__.run()
''', encoding='utf-8')
    result = subprocess.run([sys.executable, str(script), str(tmp_path / 'released')], capture_output=True, text=True,
                            timeout=CHILD_READY_TIMEOUT)
    assert (result.returncode, result.stdout) == (3, 'last words'), result.stderr
    assert (tmp_path / 'released').read_text() == 'released'


@pytest.mark.skipif(sys.platform != 'win32' or not os.environ.get('CI'), reason='실제 Windows 클립보드를 덮어쓴다')
def test_copied_text_survives_app_exit():
    code = '''
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from my_video_manager.__main__ import exit_process
app = QApplication([])
QTimer.singleShot(0, lambda: app.clipboard().setText('copied before quit'))
QTimer.singleShot(300, app.quit)
app.exec()
exit_process(0)
'''
    subprocess.run([sys.executable, '-c', code], check=True, timeout=CHILD_READY_TIMEOUT,
                   env={**os.environ, 'QT_QPA_PLATFORM': 'windows'})
    pasted = subprocess.run(['powershell', '-NoProfile', '-Command', 'Get-Clipboard'], capture_output=True, text=True,
                            check=True, timeout=CHILD_READY_TIMEOUT).stdout
    assert pasted.strip() == 'copied before quit'

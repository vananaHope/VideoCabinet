"""Windows 실창 검사의 판정은 창을 띄우지 않고도 확인한다."""
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    import check_installed_app
    monkeypatch.setattr(check_installed_app, 'RESULTS', [])
    return check_installed_app


@pytest.mark.parametrize('times, passed', [
    ([200, 2999], True), ([200], False), ([], False), ([200, 3000], False), ([200, 300, 400], False),
])
def test_every_playback_needs_its_own_start_time(tool, times, passed):
    tool.playback_start(['일반 로그', *(f'INFO 재생 시작 시간: {ms}ms' for ms in times)], 2)
    assert [ok for ok, *_ in tool.RESULTS] == [passed]


def test_even_playback_sample_uses_both_middle_values(tool):
    tool.playback_start(['INFO 재생 시작 시간: 100ms', 'INFO 재생 시작 시간: 201ms'], 2)
    assert '중앙값 150.5ms' in tool.RESULTS[0][2]


def test_upgrade_checks_which_version_was_actually_installed(tool, tmp_path, monkeypatch):
    setup = tmp_path / 'VideoCabinet-Setup-1.4.1.exe'
    reported = iter(['1.4.0', '1.4.1'])

    def run(command, **options):
        if command[0] == str(setup):
            return subprocess.CompletedProcess(command, 0)
        assert command == [str(tmp_path / 'my-video-manager.exe'), '--version']
        assert options['capture_output'] and options['check'] and options['timeout'] > 0
        return subprocess.CompletedProcess(command, 0, next(reported) + '\r\n')

    monkeypatch.setattr(tool.subprocess, 'run', run)
    with pytest.raises(RuntimeError, match='1.4.0'):
        tool.install(setup, 'new-version', tmp_path)
    tool.install(setup, 'new-version', tmp_path)
    assert [ok for ok, *_ in tool.RESULTS] == [True]


@pytest.mark.parametrize('closed', [True, False])
def test_quit_needs_the_same_open_tray_popup_when_sending_keys(tool, tmp_path, monkeypatch, closed):
    app = tool.App(tmp_path)
    app.process = SimpleNamespace(pid=123)
    icon = (1, 'TrayIconMessageWindow', '', False)
    main = (2, 'Qt6102QWindowIcon', 'VideoCabinet', True)
    menu = (3, 'Qt6102QWindowPopupSaveBits', 'my-video-manager', True)
    cover = (4, 'Qt6102QWindowToolSaveBits', 'my-video-manager', True)
    visible = [icon, main]
    monkeypatch.setattr(tool, 'windows', lambda pid: visible.copy())
    def post(*args):
        visible.extend((cover, menu))
        return True
    def settled(seconds):
        if closed:
            visible.remove(menu)
    monkeypatch.setattr(tool, 'user32', SimpleNamespace(SetCursorPos=lambda x, y: None, PostMessageW=post),
                        raising=False)
    monkeypatch.setattr(tool.time, 'sleep', settled)
    if closed:
        with pytest.raises(AssertionError, match='트레이 메뉴'):
            app.tray_menu()
    else:
        assert app.tray_menu() == menu[0]


@pytest.mark.parametrize('closed_at,expected', [
    ('before', '끄기 전에 끝남 0x0'),
    ('keydown', '0x0'),
    ('keyup', '0x0'),
    ('crash', '0x1'),
    ('stuck', '종료 중 멈춤'),
])
def test_quit_worker_waits_for_exit_only_after_return_keydown(tool, tmp_path, monkeypatch, capsys,
                                                            closed_at, expected):
    from PySide6.QtCore import QLockFile

    data = tmp_path / 'data0'
    requests = []
    clock = iter([0, 0, 2])
    process = SimpleNamespace(pid=123, code=None, kill=lambda: None, wait=lambda: None)
    process.poll = lambda: process.code
    app = tool.App(tmp_path, data)
    app.process = process
    app.start = lambda: None
    app.window = lambda: None
    lock = QLockFile(str(tmp_path / 'tray-menu.lock'))

    def menu(seconds):
        assert not lock.tryLock(0)
        if closed_at == 'before':
            process.code = 0
            raise AssertionError('트레이 아이콘 없음')
        return 3

    def post(handle, message, code, flags):
        assert handle == 3 and not lock.tryLock(0)
        requests.append((message, code))
        # Enter를 누르자 메뉴가 사라지면 키를 뗀 메시지는 보낼 수 없다.
        return not (code == tool.KEYS['Return'] and message == 0x0101 and closed_at == 'keydown')

    def ended(seconds):
        assert seconds == 6 and lock.tryLock(0)
        lock.unlock()
        if closed_at == 'stuck':
            raise AssertionError('6초 안에 끝나지 않음')
        process.code = int(closed_at == 'crash')
        return process.code, 0.1

    app.tray_menu, app.ended = menu, ended
    monkeypatch.setattr(tool, 'App', lambda *_: app)
    monkeypatch.setattr(tool, 'windows', lambda pid: [])
    monkeypatch.setattr(tool, 'rows', lambda *_: [('ok',)])
    monkeypatch.setattr(tool, 'user32', SimpleNamespace(PostMessageW=post), raising=False)
    monkeypatch.setattr(tool, 'time', SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None))
    tool.quit_worker(SimpleNamespace(app=tmp_path, data=data, seconds=1))
    assert capsys.readouterr().out.splitlines()[-1] == f'CODES ["{expected}"]'
    assert requests.count((0x0100, tool.KEYS['Return'])) == (0 if closed_at == 'before' else 1)
    assert lock.tryLock(0)
    lock.unlock()


def test_quit_worker_reports_launch_failure_without_a_process(tool, tmp_path, monkeypatch, capsys):
    def missing_executable(*args, **kwargs):
        raise FileNotFoundError('설치 파일을 찾지 못함')

    monkeypatch.setattr(tool.subprocess, 'Popen', missing_executable)
    monkeypatch.setattr(tool.drive_app, 'free_port', lambda: 43210)
    tool.quit_worker(SimpleNamespace(app=tmp_path, data=tmp_path / 'data', seconds=1))
    assert capsys.readouterr().out.splitlines()[-1] == 'CODES ["시작하지 못함"]'


@pytest.mark.parametrize('response, expected', [
    ("[pscustomobject]@{Message='other'}; [pscustomobject]@{Message='QtWebEngineProcess.exe'}", 'QtWebEngineProcess.exe'),
    ("Write-Error -ErrorId NoMatchingEventsFound -Message empty", ''),
    ("Write-Error -ErrorId AccessDenied -Message denied", None),
])
def test_event_log_distinguishes_crash_no_match_and_query_error(tool, monkeypatch, response, expected):
    shell = shutil.which('pwsh') or shutil.which('powershell')
    if not shell:
        pytest.skip('이벤트 로그 쿼리를 실행할 PowerShell 필요')
    run = subprocess.run

    def query(command, **kwargs):
        # 실제 머신의 이벤트 로그를 읽지 않고 PowerShell의 오류 처리와 종료 코드까지 검사한다.
        fake_log = 'function Get-WinEvent { [CmdletBinding()] param([hashtable]$FilterHashtable) ' + response + ' }\n'
        return run([shell, '-NonInteractive', *command[1:-1], fake_log + command[-1]], **kwargs)

    monkeypatch.setattr(tool.subprocess, 'run', query)
    if expected is None:
        with pytest.raises(subprocess.CalledProcessError):
            tool.crashes(100)
    else:
        assert tool.crashes(100) == expected


def test_exit_timeout_reports_window_state_without_changing_the_deadline(tool, monkeypatch, tmp_path):
    app = tool.App(tmp_path)
    def wait(seconds):
        assert seconds == 40
        raise subprocess.TimeoutExpired('app', seconds)
    app.process = SimpleNamespace(pid=712, wait=wait)
    monkeypatch.setattr(tool, 'windows', lambda pid: [
        (1, 'Qt6102QWindowIcon', 'VideoCabinet', False),
        (2, 'Qt6102QWindowPopupSaveBits', 'private-title', True),
    ])
    with pytest.raises(AssertionError, match='40초 안에 끝나지 않음') as raised:
        app.ended()
    detail = str(raised.value)
    assert '712' in detail and '주 창 숨김' in detail and '팝업 1' in detail
    assert 'private-title' not in detail


def test_failed_scenario_stops_only_its_live_process_and_checks_exit(tool, tmp_path, monkeypatch):
    calls = []
    def process(pid, code):
        return SimpleNamespace(pid=pid, poll=lambda: code, kill=lambda: calls.append(('kill', pid)),
                               wait=lambda timeout: calls.append(('wait', pid, timeout)))
    created = iter([process(317, 0), process(718, None)])
    monkeypatch.setattr(tool.subprocess, 'Popen', lambda *a, **kw: next(created))
    monkeypatch.setattr(tool, 'shot', lambda name: calls.append(('shot', name)))
    monkeypatch.setattr(tool, 'until', lambda *args: None)

    @tool.scenario
    def failed(folder):
        tool.App(folder).start(watch=False)
        tool.App(folder).start(watch=False)
        raise AssertionError('종료 지연')

    failed(tmp_path)
    assert not tool.RESULTS[0][0] and '종료 지연' in tool.RESULTS[0][2]
    assert calls[:2] == [('shot', 'failed-failed'), ('kill', 718)]
    assert len(calls) == 3 and calls[2][:2] == ('wait', 718) and calls[2][2] > 0


def test_shortcut_failure_cleans_up_only_new_process_from_test_install(tool, tmp_path, monkeypatch):
    folder = tmp_path / "사용자 앱's"
    exe = folder / 'my-video-manager.exe'
    menu = tmp_path / 'Microsoft/Windows/Start Menu/Programs'
    menu.mkdir(parents=True)
    (menu / 'VideoCabinet.lnk').touch()
    monkeypatch.setenv('APPDATA', str(tmp_path))
    launched, stopped = [], []
    monkeypatch.setattr(tool.os, 'startfile', launched.append, raising=False)
    monkeypatch.setattr(tool, 'shot', lambda name: None)

    def query(command, **options):
        assert options['check'] and options['timeout'] > 0
        assert Path(options['env']['MVM_CHECK_DIR']) == folder.resolve()
        assert str(folder) not in command[-1]
        old = f'41 {exe}\n'
        new = f'42 {folder / "QtWebEngineProcess.exe"}\n43 {exe}\n'
        return subprocess.CompletedProcess(command, 0, old + (new if launched else ''))

    def no_window(self):
        raise AssertionError('창을 열지 못함')

    monkeypatch.setattr(tool.subprocess, 'run', query)
    monkeypatch.setattr(tool.App, 'window', no_window)
    monkeypatch.setattr(tool, 'kernel32', SimpleNamespace(
        OpenProcess=lambda rights, inherit, pid: pid + 1000,
        WaitForSingleObject=lambda handle, timeout: 0 if stopped else 258,
        GetExitCodeProcess=lambda handle, code: True,
        TerminateProcess=lambda handle, status: stopped.append(('stop', handle)) or True,
        CloseHandle=lambda handle: stopped.append(('close', handle)),
    ), raising=False)
    tool.without_debugging(folder, tmp_path)
    assert launched == [menu / 'VideoCabinet.lnk']
    assert not tool.RESULTS[0][0] and '창을 열지 못함' in tool.RESULTS[0][2]
    assert stopped == [('stop', 1043), ('close', 1043)]
    assert tool.App.cleanup is None


def test_failure_to_stop_test_process_prevents_reuse_of_its_files(tool, tmp_path, monkeypatch):
    def still_running(timeout):
        raise subprocess.TimeoutExpired('app', timeout)

    process = SimpleNamespace(pid=799, poll=lambda: None, kill=lambda: None, wait=still_running)
    monkeypatch.setattr(tool.subprocess, 'Popen', lambda *args, **kwargs: process)
    monkeypatch.setattr(tool, 'shot', lambda name: None)
    monkeypatch.setattr(tool, 'until', lambda *args: None)

    @tool.scenario
    def failed(folder):
        tool.App(folder).start(watch=False)
        raise AssertionError('종료 지연')

    with pytest.raises(subprocess.TimeoutExpired):
        failed(tmp_path)
    assert tool.App.cleanup is None

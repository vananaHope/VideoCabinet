"""Windows 실창 검사의 판정은 창을 띄우지 않고도 확인한다."""
from pathlib import Path
import subprocess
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

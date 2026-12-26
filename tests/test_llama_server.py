"""관리형 llama-server의 기동·준비 확인·재사용·유휴 종료·중지. 가짜 자식 프로세스를 실제로 띄운다."""
import json
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Thread
import time
from urllib.request import ProxyHandler, build_opener

import pytest

from my_video_manager import llama_server
from my_video_manager.cuda_runtime import PreparationError
from my_video_manager.llama_server import (LlamaServer, LlamaServerError, LlamaServerStopped, ServerConfig,
                                           select_backend, server_command)
from wait_helpers import CHILD_READY_TIMEOUT

# Windows venv의 python.exe는 진짜 파이썬을 자식으로 띄운다. llama-server처럼 직접 띄운 프로세스가 서버가 되게 한다.
PYTHON = getattr(sys, '_base_executable', sys.executable)
FAKE = Path(__file__).with_name('fake_llama_server.py')


def config(tmp_path, **changes):
    return ServerConfig(**{'executable': tmp_path / 'llama-server.exe', 'model': tmp_path / 'model.gguf',
                           'backend': 'cpu', 'context_size': 8192, **changes})


@pytest.fixture
def make_server():
    servers = []

    def make(mode='ready', **options):
        server = LlamaServer(**{'start_seconds': CHILD_READY_TIMEOUT, **options},
                             command=lambda config, port: [PYTHON, str(FAKE), str(port), mode])
        servers.append(server)
        return server
    yield make
    for server in servers:
        server.stop()


def ask(url):
    with build_opener(ProxyHandler({})).open(url.removesuffix('/v1') + '/health', timeout=5) as response:
        return json.load(response)


def refuses_connections(url):
    port = int(url.rsplit(':', 1)[1].split('/')[0])
    with socket.socket() as probe:
        probe.settimeout(5)
        return probe.connect_ex(('127.0.0.1', port)) != 0


def eventually(condition):
    deadline = time.monotonic() + CHILD_READY_TIMEOUT
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_waits_until_ready_then_reuses_the_same_process(tmp_path, make_server, monkeypatch):
    monkeypatch.setenv('LLAMA_ARG_HOST', '0.0.0.0')
    monkeypatch.setenv('LLAMA_API_KEY', 'secret')
    server = make_server()
    with server.using(config(tmp_path), Event()) as url:
        assert url.startswith('http://127.0.0.1:') and url.endswith('/v1')
        first = ask(url)
    assert first['environment'] == [] and Path(first['cwd']) == tmp_path
    with server.using(config(tmp_path), Event()) as url:
        assert ask(url)['pid'] == first['pid']
    assert server.running == config(tmp_path)


@pytest.mark.parametrize('changes', [{'model': Path('other.gguf')}, {'backend': 'vulkan'}, {'context_size': 4096}])
def test_changed_config_replaces_the_process(tmp_path, make_server, changes):
    server = make_server()
    with server.using(config(tmp_path), Event()) as old_url:
        first = ask(old_url)
    with server.using(config(tmp_path, **changes), Event()) as url:
        assert ask(url)['pid'] != first['pid']
        assert refuses_connections(old_url)
    assert server.running == config(tmp_path, **changes)


def test_idle_server_exits_but_not_while_in_use(tmp_path, make_server):
    server = make_server(idle_seconds=0.3)
    with server.using(config(tmp_path), Event()) as url:
        time.sleep(0.8)
        assert ask(url)
    eventually(lambda: server.running is None)
    assert refuses_connections(url)


def test_using_again_restarts_the_idle_countdown(tmp_path, make_server):
    server = make_server(idle_seconds=5)
    with server.using(config(tmp_path), Event()) as url:
        pid = ask(url)['pid']
    with server.using(config(tmp_path), Event()) as url:
        time.sleep(5.5)  # 첫 유휴 시간이 끝나는 때를 지난다.
        assert ask(url)['pid'] == pid


def test_stop_ends_a_server_in_use_and_next_use_starts_again(tmp_path, make_server):
    server = make_server()
    with server.using(config(tmp_path), Event()) as url:
        server.stop()
        assert refuses_connections(url)
    assert server.running is None
    server.stop()  # 꺼져 있어도 된다.
    with server.using(config(tmp_path), Event()) as url:
        assert ask(url)


@pytest.mark.parametrize('interrupt', ['cancel', 'stop'])
def test_loading_server_reacts_to_cancel_and_stop(tmp_path, make_server, interrupt):
    server, cancellation, outcome = make_server('loading'), Event(), []

    def use():
        try:
            with server.using(config(tmp_path), cancellation):
                outcome.append('ready')
        except LlamaServerStopped:
            outcome.append('stopped')

    thread = Thread(target=use, daemon=True)
    thread.start()
    eventually(lambda: server.running is not None)
    started = time.monotonic()
    cancellation.set() if interrupt == 'cancel' else server.stop()
    thread.join(CHILD_READY_TIMEOUT)
    assert outcome == ['stopped'] and time.monotonic() - started < 5
    assert server.running is None


def test_cancelled_use_never_starts_a_process(tmp_path, make_server):
    cancellation = Event()
    cancellation.set()
    server = make_server()
    with pytest.raises(LlamaServerStopped):
        with server.using(config(tmp_path), cancellation):
            pass
    assert server.running is None


def test_crash_reports_the_server_output(tmp_path, make_server):
    server = make_server('crash')
    with pytest.raises(LlamaServerError) as raised:
        with server.using(config(tmp_path), Event()):
            pass
    assert raised.value.kind == 'start_failed' and 'failed to load model' in raised.value.detail
    assert server.running is None


def test_start_timeout_ends_the_process(tmp_path, make_server):
    server = make_server('loading', start_seconds=0.5)
    with pytest.raises(LlamaServerError) as raised:
        with server.using(config(tmp_path), Event()):
            pass
    assert raised.value.kind == 'start_timeout' and server.running is None


def test_missing_executable_is_a_start_failure(tmp_path):
    server = LlamaServer()
    with pytest.raises(LlamaServerError) as raised:
        with server.using(config(tmp_path), Event()):
            pass
    assert raised.value.kind == 'start_failed' and server.running is None


def test_server_that_died_between_uses_is_started_again(tmp_path, make_server, monkeypatch):
    processes = []
    popen = subprocess.Popen
    monkeypatch.setattr(llama_server.subprocess, 'Popen',
                        lambda *args, **options: processes.append(popen(*args, **options)) or processes[-1])
    server = make_server()
    with server.using(config(tmp_path), Event()):
        pass
    processes[0].kill()
    processes[0].wait()
    assert server.running is None
    with server.using(config(tmp_path), Event()) as url:
        assert ask(url)
    assert len(processes) == 2


def test_command_binds_loopback_only(tmp_path):
    command = server_command(config(tmp_path), 4321)
    assert command[0] == str(tmp_path / 'llama-server.exe')
    options = dict(zip(command[1::2], command[2::2]))
    assert options['--host'] == '127.0.0.1' and options['--port'] == '4321'
    assert options['--model'] == str(tmp_path / 'model.gguf') and options['--ctx-size'] == '8192'


def found(**_):
    return True


def absent(**_):
    return False


def broken(**_):
    raise PreparationError('gpu_unavailable', 'driver')


@pytest.mark.parametrize('cuda, vulkan, expected', [
    (found, found, 'cuda'), (absent, found, 'vulkan'), (broken, found, 'vulkan'), (absent, absent, 'cpu'),
    (broken, broken, 'cpu')])
def test_auto_backend_prefers_cuda_then_vulkan_then_cpu(cuda, vulkan, expected):
    assert select_backend('auto', probes=(('cuda', cuda), ('vulkan', vulkan))) == expected


def test_chosen_backend_is_not_probed():
    assert select_backend('vulkan', probes=(('cuda', broken),)) == 'vulkan'
    with pytest.raises(ValueError):
        select_backend('metal')


def test_cancelled_detection_does_not_fall_through_to_cpu():
    def cancelled(**_):
        raise PreparationError('cancelled')
    with pytest.raises(LlamaServerStopped):
        select_backend('auto', probes=(('cuda', cancelled), ('vulkan', found)))


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Job과 프로세스 우선순위')
def test_windows_process_is_hidden_low_priority_and_ends_with_its_job(tmp_path, make_server, monkeypatch):
    from my_video_manager import windows_job
    flags, closed = [], []
    popen, close = subprocess.Popen, windows_job.WindowsJob.close
    monkeypatch.setattr(llama_server.subprocess, 'Popen',
                        lambda *args, **options: flags.append(options['creationflags']) or popen(*args, **options))
    monkeypatch.setattr(windows_job.WindowsJob, 'close', lambda self: closed.append(self) or close(self))
    server = make_server()
    with server.using(config(tmp_path), Event()) as url:
        assert ask(url)
    assert flags == [subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS | 0x4]
    server.stop()
    assert closed and refuses_connections(url)

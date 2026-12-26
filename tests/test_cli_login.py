"""구독 CLI의 브라우저 로그인. 실제 CLI처럼 주소를 출력하고 브라우저를 자식으로 띄우는 가짜 CLI를 쓴다."""
import json
import os
from pathlib import Path
import signal
import sys
from threading import Event, Thread
import time

import pytest

from my_video_manager import cli_login
from my_video_manager.cli_login import run_login
from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS, ResolvedCli, detect_login
from test_subscription_cli import make_launcher
from wait_helpers import CHILD_READY_TIMEOUT

if sys.platform == 'win32':
    from test_transcription import process_alive
else:
    def process_alive(pid):
        try:
            return Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[0] != 'Z'
        except OSError:
            return False

CLIS = tuple(SUBSCRIPTION_CLIS)
URL = 'https://auth.example/oauth/authorize?state=abc&scope=openid+profile'
STUB = '''
import json, os, subprocess, sys, time
from pathlib import Path
home, status, login, url = Path({home!r}), {status!r}, {login!r}, {url!r}
signed_in, args = home / 'signed-in', sys.argv[1:]
if args == status:
    if signed_in.exists():
        print('{{"loggedIn": true}}')
        sys.exit(0)
    print('{{"loggedIn": false}} Not logged in / not signed in', file=sys.stderr)
    sys.exit(1)
assert args == login, args
signed_in.unlink(missing_ok=True)  # codex는 시작하자마자 저장된 로그인을 지운다.
print('Starting local login server on http://localhost:1455.', file=sys.stderr, flush=True)
print('If your browser did not open, visit:\\n\\n' + url + '\\n\\nPaste code here if prompted > ', end='', flush=True)
# 브라우저는 출력 파이프를 물려받은 자식으로 뜨고 로그인이 끝나도 남는다.
command = ([os.environ['SYSTEMROOT'] + '/System32/ping.exe', '-n', '120', '127.0.0.1'] if sys.platform == 'win32'
           else ['/bin/sleep', '120'])
browser = subprocess.Popen(command)
(home / 'pids.tmp').write_text(json.dumps(dict(cli=os.getpid(), browser=browser.pid)))
os.replace(home / 'pids.tmp', home / 'pids')
while True:
    if (home / 'approve').exists():
        signed_in.touch()
        os._exit(0)
    if (home / 'deny').exists():
        os._exit(1)
    time.sleep(0.02)
'''


def wait_until(ready):
    deadline = time.monotonic() + CHILD_READY_TIMEOUT
    while not ready():
        assert time.monotonic() < deadline, '조건 대기 시간 초과'
        time.sleep(0.02)


class FakeLogin:
    def __init__(self, home: Path, cli: str):
        self.home, self.cli = home, cli
        home.mkdir(parents=True, exist_ok=True)
        spec = SUBSCRIPTION_CLIS[cli]
        stub = home / f'{cli}-stub.py'
        stub.write_text(STUB.format(home=str(home), status=list(spec.login_status_arguments),
                                    login=list(spec.login_arguments), url=URL), encoding='utf-8')
        self.launcher = make_launcher(home, spec.executable, stub)
        self.resolved = ResolvedCli(cli, 'system', self.launcher)

    def pids(self):
        wait_until(self.started)
        return json.loads((self.home / 'pids').read_text())

    def answer(self, name):
        (self.home / name).touch()

    def started(self):
        return (self.home / 'pids').exists()

    def close(self):
        if self.started():
            for pid in self.pids().values():
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass


@pytest.fixture
def fake_login(tmp_path, monkeypatch):
    # Windows의 가짜 런처는 cmd.exe → python.exe라 실제 npm 런처의 node.exe 자리를 python.exe가 대신한다.
    monkeypatch.setattr(cli_login, 'LAUNCHERS', cli_login.LAUNCHERS | {'python.exe'})
    created = []

    def create(cli='codex'):
        created.append(FakeLogin(tmp_path / 'fake' / cli, cli))
        return created[-1]

    yield create
    for item in created:
        item.close()


def in_background(work):
    results = []
    thread = Thread(target=lambda: results.append(work()), daemon=True)
    thread.start()

    def result():
        thread.join(30)
        assert not thread.is_alive()
        return results[0]
    return result


@pytest.mark.parametrize('cli', CLIS)
def test_login_reports_the_url_and_finishes_while_the_browser_stays_open(cli, fake_login):
    fake, urls = fake_login(cli), []
    assert detect_login(fake.resolved) == 'logged_out'
    result = in_background(lambda: run_login(fake.resolved, Event(), on_url=urls.append))
    pids = fake.pids()
    fake.answer('approve')
    assert result() == 'finished'
    assert urls == [URL]
    assert detect_login(fake.resolved) == 'logged_in'
    assert process_alive(pids['browser'])


def test_a_login_cancelled_before_it_starts_never_runs_the_cli(fake_login, monkeypatch):
    fake, cancellation = fake_login(), Event()
    cancellation.set()
    monkeypatch.setattr(cli_login.subprocess, 'Popen', lambda *args, **options: pytest.fail('CLI를 실행했습니다.'))
    assert run_login(fake.resolved, cancellation) == 'cancelled'


@pytest.mark.parametrize('cli', CLIS)
def test_cancel_stops_the_cli_behind_its_launcher_but_not_the_browser(cli, fake_login):
    fake, cancellation = fake_login(cli), Event()
    result = in_background(lambda: run_login(fake.resolved, cancellation))
    pids = fake.pids()
    cancellation.set()
    assert result() == 'cancelled'
    wait_until(lambda: not process_alive(pids['cli']))
    time.sleep(0.3)
    assert process_alive(pids['browser'])


def test_timeout_and_refusal_end_the_login(fake_login, tmp_path):
    fake = fake_login()
    result = in_background(lambda: run_login(fake.resolved, Event(), timeout=1))
    pids = fake.pids()
    assert result() == 'timeout'
    wait_until(lambda: not process_alive(pids['cli']))
    fake.answer('deny')
    assert run_login(fake.resolved, Event()) == 'failed'
    assert run_login(ResolvedCli('codex', 'system', tmp_path / 'nothing-here'), Event()) == 'failed'


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows 프로세스 트리')
def test_tree_stop_leaves_children_with_other_names(fake_login, monkeypatch):
    """이름을 모르는 런처 아래는 건드리지 않는다. 모르는 프로세스를 끝내지 않는 쪽이 안전하다."""
    monkeypatch.setattr(cli_login, 'LAUNCHERS', frozenset())
    fake, cancellation = fake_login(), Event()
    result = in_background(lambda: run_login(fake.resolved, cancellation))
    pids = fake.pids()
    cancellation.set()
    assert result() == 'cancelled'
    time.sleep(0.3)
    assert process_alive(pids['cli']) and process_alive(pids['browser'])

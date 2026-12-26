"""구독 CLI의 브라우저 로그인 실행. 인증 정보는 CLI가 자기 기본 위치에 저장하고 앱은 읽지 않는다."""

from collections.abc import Callable
import re
import subprocess
import sys
from threading import Event, Thread
import time
from typing import Literal

from .subscription_cli import SUBSCRIPTION_CLIS, ResolvedCli, cli_environment

LOGIN_TIMEOUT_SECONDS = 600
# npm 설치본은 cmd.exe → node.exe → codex.exe처럼 런처 아래에서 실제 CLI가 돈다.
LAUNCHERS = frozenset({'cmd.exe', 'node.exe', 'bun.exe'})
LoginOutcome = Literal['finished', 'cancelled', 'timeout', 'failed']


def run_login(resolved: ResolvedCli, cancellation: Event, *, on_url: Callable[[str], None] | None = None,
              timeout: float = LOGIN_TIMEOUT_SECONDS) -> LoginOutcome:
    """CLI가 브라우저를 열고 로그인이 끝날 때까지 기다린다. 끝난 뒤의 로그인 상태는 detect_login으로 본다.

    브라우저는 CLI의 자식으로 뜰 수 있다. 그래서 WindowsJob에 넣지 않고, 취소하면 CLI와 그 런처만 끝낸다.
    on_url은 CLI가 출력한 로그인 주소를 한 번 받는다. 브라우저가 열리지 않았을 때 쓸 주소다. 다른 스레드에서 부른다.
    """
    if cancellation.is_set():
        return 'cancelled'  # 로그인 상태를 조회하는 동안 취소했다. 시작하면 브라우저가 열린다.
    cli = SUBSCRIPTION_CLIS[resolved.cli]
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
    try:
        process = subprocess.Popen((str(resolved.path), *cli.login_arguments), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   encoding='utf-8', errors='replace',
                                   env=cli_environment(resolved.cli, managed=resolved.source == 'managed'),
                                   creationflags=flags)
    except (OSError, ValueError):
        return 'failed'
    # 브라우저가 출력 파이프를 물려받으면 CLI가 끝나도 EOF가 오지 않는다. 읽기는 따로 두고 기다리지 않는다.
    Thread(target=_read_output, args=(process.stdout, on_url), name='cli-login-output', daemon=True).start()
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                return 'finished' if process.wait(timeout=0.1) == 0 else 'failed'
            except subprocess.TimeoutExpired:
                pass
            if cancellation.is_set():
                return 'cancelled'
            if time.monotonic() >= deadline:
                return 'timeout'
    finally:
        if process.poll() is None:
            _stop(process, cli.executable)


def _read_output(stream, on_url):
    with stream:
        for line in stream:
            found = re.search(r'https://\S+', line)
            if found and on_url:
                on_url(found.group())
                on_url = None


def _stop(process, executable):
    try:
        if sys.platform == 'win32':
            from .windows_process_tree import terminate_named_tree
            terminate_named_tree(process.pid, LAUNCHERS | {f'{executable}.exe'})
    finally:
        process.kill()
        process.wait()

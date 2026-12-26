"""앱이 관리하는 llama-server 프로세스. 쓸 때 켜고, 쉬면 끄고, 앱이 끝나면 함께 끝난다."""

from contextlib import contextmanager
from dataclasses import dataclass
import http.client
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Event, Lock, Timer
import time
from typing import BinaryIO, Callable

from .app_logging import safe_detail
from .cuda_runtime import PreparationError, cuda_gpu_available, vulkan_gpu_available

BACKENDS = ('cuda', 'vulkan', 'cpu')
AUTO_BACKEND = 'auto'
IDLE_SECONDS = 180
START_SECONDS = 300  # 느린 디스크에서 십수 GB 모델을 읽는 시간까지 둔다.
_POLL_SECONDS = 0.1
_EXIT_SECONDS = 10
_CRASH_SECONDS = 1
_LOG_TAIL_BYTES = 4096
# 받아쓰기 대기열은 0.5초마다 다음 영상을 시작한다. 그 사이에 모델을 읽다가 바로 꺼지는 일을 막는다.
GPU_SETTLE_SECONDS = 2


class LlamaServerError(RuntimeError):
    MESSAGES = {
        'start_failed': '로컬 번역 서버를 시작하지 못했습니다.',
        'start_timeout': '로컬 번역 서버가 제한 시간 안에 준비되지 않았습니다.',
    }

    def __init__(self, kind: str, detail: str | Exception = ''):
        self.kind, self.detail = kind, safe_detail(detail)
        super().__init__(self.MESSAGES[kind])


class LlamaServerStopped(Exception):
    """서버를 기다리는 동안 취소했거나 다른 곳에서 서버를 멈췄다. 설정을 다시 읽어 처음부터 하면 된다."""


@dataclass(frozen=True)
class ServerConfig:
    """같은 값이면 켜 둔 서버를 다시 쓰고, 하나라도 다르면 새로 켠다."""
    executable: Path
    model: Path
    backend: str
    context_size: int


def select_backend(choice: str, *, cancellation: Event | None = None,
                   probes=(('cuda', cuda_gpu_available), ('vulkan', vulkan_gpu_available))) -> str:
    """직접 고른 장치는 그대로, auto는 쓸 수 있는 첫 장치. 탐지에 실패한 장치는 없는 것으로 본다."""
    if choice != AUTO_BACKEND:
        if choice not in BACKENDS:
            raise ValueError('지원하지 않는 장치입니다.')
        return choice
    for backend, available in probes:
        try:
            if available(cancellation=cancellation):
                return backend
        except PreparationError as error:
            if error.kind in ('cancelled', 'interrupted'):
                raise LlamaServerStopped from error
            logging.getLogger(__name__).info('%s 장치를 확인하지 못했습니다: %s', backend, error.detail)
    return 'cpu'


def server_command(config: ServerConfig, port: int) -> list[str]:
    return [str(config.executable), '--model', str(config.model), '--host', '127.0.0.1', '--port', str(port),
            '--ctx-size', str(config.context_size),
            '--parallel', '1',  # 번역은 한 번에 한 묶음이다. 기본값은 문맥을 여러 자리로 나눈다.
            '--cache-ram', '0',  # 지난 프롬프트를 RAM에 최대 8 GB까지 모아 두지 않는다.
            '--reasoning', 'off', '--offline', '--no-ui']


@dataclass(eq=False)
class RunningServer:
    config: ServerConfig
    process: subprocess.Popen
    job: object | None  # Windows에서 자손까지 묶는 WindowsJob
    port: int
    log: BinaryIO
    ready: bool = False
    stopped: bool = False  # 앱이 끈 서버. 저절로 끝난 서버와 구별한다.

    @property
    def url(self) -> str:
        return f'http://127.0.0.1:{self.port}/v1'

    def _crash_detail(self) -> str | None:
        if self.stopped or self.process.poll() is None:
            return None
        return self._log_tail() or f'종료 코드 {self.process.returncode}'

    def _log_tail(self) -> str:
        self.log.seek(0, os.SEEK_END)
        self.log.seek(max(0, self.log.tell() - _LOG_TAIL_BYTES))
        return self.log.read().decode('utf-8', errors='replace').strip()


class LlamaServer:
    """서버는 하나뿐이다. using은 한 번에 하나씩 쓰고, 나머지는 어느 스레드에서든 쓰던 중에도 서버를 바로 끈다.

    stop 뒤에도 using을 다시 부르면 새로 켠다. 앱을 끝낼 때는 using에 넘긴 cancellation을 먼저 켠 뒤 stop을 부른다.
    cancellation은 프로세스를 만드는 잠금 안에서 확인하므로 그 뒤에는 새 서버가 뜨지 않는다.
    """

    def __init__(self, *, idle_seconds: float = IDLE_SECONDS, start_seconds: float = START_SECONDS,
                 gpu_settle_seconds: float = GPU_SETTLE_SECONDS,
                 command: Callable[[ServerConfig, int], list[str]] = server_command):
        self._idle_seconds, self._start_seconds, self._command = idle_seconds, start_seconds, command
        self._gpu_settle_seconds = gpu_settle_seconds
        self._turn = Lock()  # using의 차례
        self._changing = Lock()  # 아래 값들과 프로세스의 생성·종료
        self._server: RunningServer | None = None
        self._idle: Timer | None = None
        self._stops = 0
        self._closed = 0  # closed 블록의 수
        self._gpu_taken = 0  # gpu_reserved 블록의 수
        self._gpu_free_at = 0.0

    @property
    def running(self) -> ServerConfig | None:
        """켜져 있거나 켜는 중인 서버의 설정."""
        with self._changing:
            return self._server.config if self._server and self._server.process.poll() is None else None

    def mark(self) -> int:
        """지금까지 멈춘 횟수. 설정을 읽기 전에 받아 using에 넘기면 그사이 바뀐 설정으로 서버를 켜지 않는다."""
        with self._changing:
            return self._stops

    @contextmanager
    def using(self, config: ServerConfig, cancellation: Event, *, since: int | None = None):
        """요청을 받을 수 있는 RunningServer를 준다. 블록을 나가면 유휴 시간을 세기 시작한다.

        GPU를 쓰는 설정이면 gpu_reserved가 끝날 때까지 기다린다. 기다리거나 준비하는 동안, 또는 since(mark의 값) 뒤에
        멈췄으면 LlamaServerStopped다.
        """
        while not self._turn.acquire(timeout=_POLL_SECONDS):
            if cancellation.is_set():
                raise LlamaServerStopped
        try:
            server = self._open(config, cancellation, since)
            try:
                self._wait_ready(server, cancellation)
                yield server
            finally:
                self._start_idle(server)
        finally:
            self._turn.release()

    def stop(self) -> None:
        """프로세스가 끝나 메모리를 돌려준 뒤 돌아온다."""
        with self._changing:
            self._stops += 1
            self._close()

    @contextmanager
    def closed(self, file: Path | None = None):
        """블록 동안 서버를 켜지 않는다. 서버가 쓰는 파일을 지울 때 쓴다. file을 주면 그 파일을 쓰는 서버만 끈다."""
        with self._changing:
            self._stops += 1
            self._closed += 1
            if self._server and file in (None, self._server.config.executable, self._server.config.model):
                self._close()
        try:
            yield
        finally:
            with self._changing:
                self._closed -= 1

    @contextmanager
    def gpu_reserved(self):
        """블록 동안 GPU를 다른 일에 내준다. GPU를 쓰는 서버는 바로 끄고 CPU 서버는 그대로 둔다."""
        with self._changing:
            self._gpu_taken += 1
            if self._server and self._server.config.backend != 'cpu':
                self._close()
        try:
            yield
        finally:
            with self._changing:
                self._gpu_taken -= 1
                self._gpu_free_at = time.monotonic() + self._gpu_settle_seconds

    def crash_detail(self, server: RunningServer) -> str | None:
        """using 블록에서 연결이 끊겼을 때 서버가 저절로 끝났으면 마지막 출력. 살아 있거나 앱이 끈 서버면 None이다."""
        try:
            server.process.wait(_CRASH_SECONDS)  # 소켓은 프로세스가 끝나기 조금 전에 끊긴다.
        except subprocess.TimeoutExpired:
            return None
        with self._changing:
            return server._crash_detail()

    def _open(self, config: ServerConfig, cancellation: Event, stops: int | None) -> RunningServer:
        while True:
            with self._changing:
                if stops is None:
                    stops = self._stops
                if cancellation.is_set() or self._closed or self._stops != stops:
                    raise LlamaServerStopped
                if config.backend == 'cpu' or not self._gpu_taken and time.monotonic() >= self._gpu_free_at:
                    return self._start(config)
            cancellation.wait(_POLL_SECONDS)

    def _start(self, config: ServerConfig) -> RunningServer:
        self._cancel_idle()
        server = self._server
        if server and server.config == config and server.ready and server.process.poll() is None:
            return server
        self._close()
        try:
            self._server = _launch(config, self._command)
        except OSError as error:
            raise LlamaServerError('start_failed', error) from error
        return self._server

    def _wait_ready(self, server: RunningServer, cancellation: Event) -> None:
        deadline = time.monotonic() + self._start_seconds
        while not server.ready:
            healthy = _healthy(server.port)
            with self._changing:
                if server.stopped:
                    raise LlamaServerStopped
                # 다른 프로그램이 같은 포트를 먼저 잡았으면 응답이 와도 우리 서버는 끝나 있다.
                detail = server._crash_detail()
                if detail is not None:
                    self._close()
                    raise LlamaServerError('start_failed', detail)
                if cancellation.is_set():
                    self._close()
                    raise LlamaServerStopped
                if healthy:
                    server.ready = True
                    return
                if time.monotonic() >= deadline:
                    detail = server._log_tail()
                    self._close()
                    raise LlamaServerError('start_timeout', detail)
            cancellation.wait(_POLL_SECONDS)

    def _start_idle(self, server: RunningServer) -> None:
        with self._changing:
            if self._server is not server:
                return

            def expire():
                with self._changing:
                    if self._idle is timer:
                        self._close()

            timer = self._idle = Timer(self._idle_seconds, expire)
            timer.daemon = True
            timer.start()

    def _cancel_idle(self) -> None:
        if self._idle:
            self._idle.cancel()
            self._idle = None

    def _close(self) -> None:
        self._cancel_idle()
        server, self._server = self._server, None
        if server:
            server.stopped = True
            _terminate(server.process, server.job)
            server.log.close()


def _healthy(port: int) -> bool:
    """모델을 읽는 동안은 503이다."""
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=0.5)
    try:
        connection.request('GET', '/health')
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def _launch(config: ServerConfig, command: Callable[[ServerConfig, int], list[str]]) -> RunningServer:
    port = _free_port()
    # 사용자의 llama.cpp 환경 변수가 주소·모델·API 키를 바꾸지 못하게 한다.
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith('LLAMA_')}
    log = tempfile.TemporaryFile()
    job, process = None, None
    try:
        flags = 0
        if sys.platform == 'win32':
            from .windows_job import WindowsJob
            job = WindowsJob()
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS | 0x4  # CREATE_SUSPENDED
        process = subprocess.Popen(command(config, port), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   cwd=config.executable.parent, env=environment, creationflags=flags)
        if job:
            job.attach_and_resume(process.pid)
        return RunningServer(config, process, job, port, log)
    except BaseException:
        _terminate(process, job)
        log.close()
        raise


def _terminate(process: subprocess.Popen | None, job) -> None:
    # Job보다 먼저 끈다. Job이 끄는 중인 프로세스에 kill()을 부르면 Popen이 이미 끝난 것으로 여겨 wait()가 기다리지 않는다.
    if process and process.poll() is None:
        process.kill()
    if job:
        job.close()
    if process:
        try:
            process.wait(_EXIT_SECONDS)
        except subprocess.TimeoutExpired:
            # 드라이버가 붙잡은 프로세스 때문에 앱 종료나 받아쓰기까지 멈추지 않게 한다.
            logging.getLogger(__name__).warning('llama-server가 %d초 안에 끝나지 않았습니다.', _EXIT_SECONDS)

"""구독 CLI 작업을 앱 수명에 연결한다. 무엇을 할지는 SubscriptionClis가, 작업자와 중복 방지는 여기서 맡는다."""
from dataclasses import dataclass, field, replace
import logging
import threading
import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from .database import entry_guard
from .subscription_cli import SUBSCRIPTION_CLIS

log = logging.getLogger(__name__)
# setup은 관리형 사본을 받고 이어서 login을 시작한다. managed와 system은 번역이 쓸 출처를 바꾼다.
ACTIONS = ('status', 'check', 'install', 'rollback', 'remove', 'login', 'setup', 'managed', 'system')
# 자동 업데이트가 실패하면 수백 MB를 곧바로 다시 받지 않는다.
AUTOMATIC_RETRY_SECONDS = 3 * 60 * 60
SHUTDOWN_WAIT_SECONDS = 1.0


@dataclass(frozen=True)
class CliTask:
    """진행 중인 작업의 표시 값. 스냅샷이라 바뀌면 changed가 다시 온다."""

    action: str
    automatic: bool = False
    received: int = 0
    total: int = 0
    waiting: bool = False  # 다 받고 번역이 끝나기를 기다린다.
    login_url: str = ''  # 브라우저가 열리지 않았을 때 쓸 주소
    cancellation: threading.Event = field(default_factory=threading.Event, compare=False, repr=False)


@dataclass(frozen=True)
class CliOutcome:
    """끝난 작업. result는 SubscriptionClis의 메서드가 돌려준 값이다(로그인은 CliLogin, 확인은 CliVersionCheck)."""

    action: str
    automatic: bool
    cancelled: bool
    result: object
    error: str


class _Signals(QObject):
    updated = Signal(str, object)  # cli, CliTask 필드 변경
    finished = Signal(str, object, object, str)  # cli, 작업 결과, CliStatus, 오류
    planned = Signal(object)


class CliControls(QObject):
    """CLI마다 한 번에 한 작업만 데몬 스레드에서 돌리고 끝나면 상태를 다시 조회한다.

    종료하면 모든 작업을 취소하고 SHUTDOWN_WAIT_SECONDS까지만 기다린다. 로그인 CLI는 취소로 끝나고, 응답 없는 소켓에
    묶인 스레드는 프로세스와 함께 끝난다. 종료를 표시한 뒤에는 작업자가 DB를 다시 열지 못한다.
    """
    changed = Signal(str)

    def __init__(self, window, *, startup_delay_ms=5000, interval_ms=60_000):
        super().__init__(window)
        self.core = window.core
        self.clis = window.core.subscription_clis
        self._tasks: dict[str, CliTask] = {}
        self._statuses, self._outcomes = {}, {}
        self._threads = set()
        self._planning = False
        self._automatic_failures = {}
        self._closed = threading.Event()
        # 작업자가 늦게 끝나도 지워진 객체로 보내지 않게 신호는 부모 없는 객체가 따로 쥔다.
        self._signals = _Signals()
        self._signals.updated.connect(self._updated, Qt.ConnectionType.QueuedConnection)
        self._signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self._signals.planned.connect(self._planned, Qt.ConnectionType.QueuedConnection)
        self._interval = interval_ms
        self._timer = QTimer(self)
        self._timer.setInterval(startup_delay_ms)
        self._timer.timeout.connect(self.maintain)

    def task(self, cli):
        return self._tasks.get(cli)

    def status(self, cli):
        """마지막으로 조회한 CliStatus. 조회한 적이 없으면 None이다."""
        return self._statuses.get(cli)

    def outcome(self, cli) -> CliOutcome | None:
        """사용자에게 알릴 마지막 결과. 상태 조회와 자동 버전 확인은 성공하면 남기지 않아 앞의 결과를 지우지 않는다."""
        return self._outcomes.get(cli)

    def forget_outcome(self, cli) -> None:
        """화면이 결과를 보인 뒤 부른다. 다시 열었을 때 지난 결과를 새 결과처럼 보이지 않게 한다."""
        self._outcomes.pop(cli, None)

    def start(self, cli, action, *, automatic=False) -> bool:
        """작업을 시작했으면 True. 그 CLI의 다른 작업이 진행 중이거나 종료 중이면 시작하지 않는다."""
        if cli not in SUBSCRIPTION_CLIS or action not in ACTIONS:
            raise ValueError('알 수 없는 CLI 작업입니다.')
        if cli in self._tasks or self._closed.is_set():
            return False
        task = self._tasks[cli] = CliTask(action, automatic)
        if not self._quiet(task):
            self._outcomes.pop(cli, None)
        self._run(f'cli-{action}-{cli}', lambda: self._work(cli, task))
        self.changed.emit(cli)
        return True

    @staticmethod
    def _quiet(task):
        return task.action == 'status' or (task.action == 'check' and task.automatic)

    def cancel(self, cli) -> None:
        """설치·되돌리기·제거·로그인을 멈춘다. 상태 조회와 버전 확인은 짧아 끝까지 돈다."""
        if task := self._tasks.get(cli):
            task.cancellation.set()

    def schedule_startup(self):
        if not self._closed.is_set():
            self._timer.start()

    def maintain(self):
        """새 버전 확인과 유휴 자동 업데이트에서 할 일이 있는지 뒤에서 살핀다."""
        self._timer.setInterval(self._interval)
        if self._planning or self._closed.is_set():
            return
        self._planning = True

        def plan():
            actions = ()
            try:
                actions = self.clis.maintenance(check=self.core.automatic_update_check_enabled())
            except Exception as error:
                if not self._closed.is_set():
                    log.warning('구독 CLI의 할 일을 살피지 못했습니다: %s', error)
            self._emit(self._signals.planned, actions)

        self._run('cli-maintenance', plan)

    def _planned(self, actions):
        self._planning = False
        for cli, action in actions:
            failed = self._automatic_failures.get(cli)
            if action == 'install' and failed is not None and time.monotonic() - failed < AUTOMATIC_RETRY_SECONDS:
                continue
            self.start(cli, action, automatic=True)

    def _run(self, name, work):
        def run():
            try:
                with entry_guard(self._refuse_closed):
                    work()
            finally:
                self._threads.discard(thread)

        thread = threading.Thread(target=run, name=name, daemon=True)
        self._threads.add(thread)
        thread.start()

    def _refuse_closed(self):
        if self._closed.is_set():
            raise RuntimeError('앱을 종료하는 중입니다.')

    def _work(self, cli, task):
        result, status, error = None, None, ''
        try:
            result = self._perform(cli, task)
        except Exception as exc:
            error = str(exc)
            if not self._closed.is_set():
                log.warning('구독 CLI 작업 실패 cli=%s action=%s: %s', cli, task.action, error)
        if self._closed.is_set():
            return
        try:
            status = self.clis.status(cli)
        except Exception as exc:
            error = error or str(exc)
        self._emit(self._signals.finished, cli, result, status, error)

    def _perform(self, cli, task):
        cancellation = task.cancellation
        percent = -1

        def update(**changes):
            self._emit(self._signals.updated, cli, changes)

        def progress(received, total):
            nonlocal percent
            if (current := received * 100 // total) != percent:
                percent = current
                update(received=received, total=total)

        def waiting():
            update(waiting=True)

        if task.action == 'check':
            return self.clis.check(cli)
        if task.action == 'install':
            return self.clis.install(cli, cancellation=cancellation, progress=progress, waiting=waiting)
        if task.action in ('setup', 'managed'):
            return self.clis.use_managed(cli, cancellation=cancellation, progress=progress, waiting=waiting)
        if task.action == 'system':
            return self.clis.use_system(cli)
        if task.action == 'rollback':
            return self.clis.rollback(cli, cancellation=cancellation, waiting=waiting)
        if task.action == 'remove':
            return self.clis.remove(cli, cancellation=cancellation, waiting=waiting)
        if task.action == 'login':
            return self.clis.login(cli, cancellation=cancellation, on_url=lambda url: update(login_url=url))
        return None  # status: 조회는 모든 작업 뒤에 한다.

    def _emit(self, signal, *values):
        if self._closed.is_set():
            return
        try:
            signal.emit(*values)
        except RuntimeError:
            pass  # 종료 중 Qt 객체가 먼저 지워졌다.

    def _updated(self, cli, changes):
        if task := self._tasks.get(cli):
            self._tasks[cli] = replace(task, **changes)
            self.changed.emit(cli)

    def _finished(self, cli, result, status, error):
        if self._closed.is_set():
            return
        task = self._tasks.pop(cli)
        cancelled = task.cancellation.is_set()
        if error or not self._quiet(task):
            self._outcomes[cli] = CliOutcome(task.action, task.automatic, bool(error) and cancelled, result, error)
        if status is not None:
            self._statuses[cli] = status
        if task.automatic and task.action == 'install':
            if error:
                self._automatic_failures[cli] = time.monotonic()
            else:
                self._automatic_failures.pop(cli, None)
        if task.action == 'setup' and not (error or cancelled) and status is not None and status.login != 'logged_in':
            self.start(cli, 'login')
            return
        self.changed.emit(cli)

    def shutdown(self):
        """새 작업을 막고 진행 중인 작업을 취소한다. 기다리지 않는다."""
        self._closed.set()
        self._timer.stop()
        for task in self._tasks.values():
            task.cancellation.set()

    def wait_for_workers(self):
        """종료가 DB를 닫기 전에 부른다."""
        self.shutdown()
        deadline = time.monotonic() + SHUTDOWN_WAIT_SECONDS
        for thread in tuple(self._threads):
            thread.join(max(0, deadline - time.monotonic()))

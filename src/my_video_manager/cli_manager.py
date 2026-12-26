"""구독 CLI 3종의 상태 조회, 출처 선택, 관리형 사본 교체, 로그인을 묶는다. 스레드는 cli_controls.py가 맡는다."""

from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event
from typing import Literal

from .cli_install import CliInstallError, ManagedClis, ManagedVersion, Progress
from .cli_login import LoginOutcome, run_login
from .cli_releases import ReleaseHttp
from .cli_update_check import CliUpdate, CliVersionCheck, CliVersionChecker, cli_update
from .settings import Settings
from .subscription_cli import (
    SOURCE_ORDER, SUBSCRIPTION_CLIS, LoginState, ResolvedCli, Source, SupportState, detect_login, detect_version,
    resolve_cli, support_state, version_key,
)

SOURCE_MODE_KEY = 'translation.cli_source.'
AUTO_UPDATE_KEY = 'translation.cli_auto_update.'
DEFAULT_MODE = 'auto'
IDLE_POLL_SECONDS = 0.5
MaintenanceAction = Literal['check', 'install']


@dataclass(frozen=True)
class CliStatus:
    cli: str
    mode: str
    source: Source
    system_installed: bool  # 관리형을 쓰는 동안에도 PATH의 CLI로 돌아갈 수 있는지
    version: str | None
    minimum_version: str
    support: SupportState
    login: LoginState
    update: CliUpdate
    last_check: CliVersionCheck | None
    managed_version: str | None
    previous_version: str | None  # rollback이 되돌릴 버전
    auto_update: bool


@dataclass(frozen=True)
class CliLogin:
    # already: 이미 로그인돼 있어 새로 시작하지 않았다. unverified: 로그인 상태를 확인하지 못해 시작하지 않았다.
    outcome: LoginOutcome | Literal['already', 'unverified', 'missing_cli']
    state: LoginState


def _known(cli: str) -> str:
    if cli not in SUBSCRIPTION_CLIS:
        raise ValueError('지원하지 않는 구독 CLI입니다.')
    return cli


class SubscriptionClis:
    """메서드는 모두 부른 스레드에서 끝까지 돈다. 프로세스나 네트워크를 쓰는 것은 작업자 스레드에서 부른다.

    queue_idle은 Translations.idle이다. 쓰던 관리형 사본을 바꾸는 순간만 번역 대기열이 쉴 때로 미룬다.
    시스템 PATH의 CLI는 어떤 메서드도 바꾸지 않는다.
    """

    def __init__(self, data_directory: Path, settings: Settings, *, clock: Callable[[], datetime],
                 queue_idle: Callable[[], AbstractContextManager[bool]], http: ReleaseHttp | None = None):
        self._settings = settings
        self._queue_idle = queue_idle
        self._managed = ManagedClis(data_directory, http=http)
        self._checker = CliVersionChecker(settings, clock=clock, http=http)

    def mode(self, cli: str) -> str:
        value = self._settings.get(SOURCE_MODE_KEY + _known(cli), DEFAULT_MODE)
        return value if isinstance(value, str) and value in SOURCE_ORDER else DEFAULT_MODE

    def set_mode(self, cli: str, mode: str) -> None:
        if mode not in SOURCE_ORDER:
            raise ValueError('지원하지 않는 CLI 출처입니다.')
        self._settings.set(SOURCE_MODE_KEY + _known(cli), mode)

    def auto_update(self, cli: str) -> bool:
        return self._settings.get(AUTO_UPDATE_KEY + _known(cli), False) is True

    def set_auto_update(self, cli: str, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise ValueError('enabled must be bool')
        self._settings.set(AUTO_UPDATE_KEY + _known(cli), enabled)

    def resolve(self, cli: str) -> ResolvedCli:
        return resolve_cli(cli, self.mode(cli), self._managed.executable)

    @staticmethod
    def _system_installed(cli: str) -> bool:
        return resolve_cli(cli, 'system', lambda _: None).path is not None

    def status(self, cli: str) -> CliStatus:
        """버전과 로그인 상태를 CLI에 물어 최대 20초쯤 걸릴 수 있다. 네트워크는 쓰지 않는다."""
        mode, auto_update = self.mode(cli), self.auto_update(cli)
        resolved, installed = self.resolve(cli), self._managed.installed(cli)
        last_check = self._checker.last_result(cli)
        version = detect_version(resolved)
        return CliStatus(
            cli=cli, mode=mode, source=resolved.source, system_installed=self._system_installed(cli), version=version,
            minimum_version=SUBSCRIPTION_CLIS[cli].minimum_version, support=support_state(cli, version),
            login=detect_login(resolved),
            update=cli_update(resolved, version, last_check.latest_version if last_check else None),
            last_check=last_check,
            managed_version=installed.active.version if installed.active else None,
            previous_version=installed.previous.version if installed.previous else None,
            auto_update=auto_update)

    def check(self, cli: str) -> CliVersionCheck:
        """최신 버전을 바로 확인한다. 실패도 기록으로 돌려준다."""
        return self._checker.check(_known(cli))

    def install(self, cli: str, *, cancellation: Event | None = None, progress: Progress | None = None,
                waiting: Callable[[], None] | None = None) -> ManagedVersion:
        """최신 관리형 사본을 받는다. 쓰던 사본을 바꾸는 것이면 받은 뒤 대기열이 쉴 때까지 기다린다.

        기다리기 시작하면 waiting을 한 번 부른다. 취소하면 쓰던 사본이 그대로 남는다.
        """
        cancellation = cancellation if cancellation is not None else Event()
        return self._managed.install(_known(cli), cancellation=cancellation, progress=progress,
                                     replacing=lambda: self._when_idle(cli, cancellation, waiting))

    def use_managed(self, cli: str, *, cancellation: Event | None = None, progress: Progress | None = None,
                    waiting: Callable[[], None] | None = None) -> None:
        """번역이 관리형 사본을 쓰게 한다. 사본이 없거나 최소 버전보다 낮으면 먼저 받는다. 실패하거나 취소하면 출처는 그대로다."""
        active = self._managed.installed(_known(cli)).active
        if active is None or support_state(cli, active.version) == 'outdated_unsupported':
            self.install(cli, cancellation=cancellation, progress=progress, waiting=waiting)
        if self.resolve(cli).source != 'managed':
            self.set_mode(cli, 'managed')

    def use_system(self, cli: str) -> None:
        """PATH의 CLI를 다시 먼저 쓴다. 관리형 사본은 남겨 둔다."""
        self.set_mode(cli, DEFAULT_MODE)

    def rollback(self, cli: str, *, cancellation: Event | None = None,
                 waiting: Callable[[], None] | None = None) -> ManagedVersion:
        cancellation = cancellation if cancellation is not None else Event()
        return self._managed.rollback(_known(cli), cancellation=cancellation,
                                      replacing=lambda: self._when_idle(cli, cancellation, waiting))

    def remove(self, cli: str, *, cancellation: Event | None = None,
               waiting: Callable[[], None] | None = None) -> None:
        cancellation = cancellation if cancellation is not None else Event()
        self._managed.remove(_known(cli), cancellation=cancellation,
                             replacing=lambda: self._when_idle(cli, cancellation, waiting))

    def login(self, cli: str, *, cancellation: Event | None = None,
              on_url: Callable[[str], None] | None = None) -> CliLogin:
        """브라우저 로그인을 끝까지 기다리고 새로 조회한 상태를 돌려준다. 취소하거나 실패해도 다시 조회한다."""
        resolved = self.resolve(cli)
        if resolved.path is None:
            return CliLogin('missing_cli', 'unknown')
        state = detect_login(resolved)
        if state == 'unknown':
            state = detect_login(resolved)  # 느린 첫 실행의 시간 초과를 로그아웃으로 보지 않게 한 번 더 묻는다.
        # codex login은 시작하자마자 저장된 로그인을 지운다. 취소하면 로그아웃된 채로 남으므로 로그아웃이 확인될 때만 시작한다.
        if state != 'logged_out':
            return CliLogin('already' if state == 'logged_in' else 'unverified', state)
        outcome = run_login(resolved, cancellation if cancellation is not None else Event(), on_url=on_url)
        return CliLogin(outcome, detect_login(resolved))

    def maintenance(self, *, check: bool) -> tuple[tuple[str, MaintenanceAction], ...]:
        """지금 뒤에서 할 일. check가 False면 자동 업데이트를 켠 CLI만 새 버전을 확인한다."""
        actions = []
        for cli in SUBSCRIPTION_CLIS:
            source = self.resolve(cli).source
            automatic = source == 'managed' and self.auto_update(cli)
            if source != 'missing' and (check or automatic) and self._checker.due(cli):
                actions.append((cli, 'check'))
            elif automatic and self._newer_than_seen(cli):
                actions.append((cli, 'install'))
        if any(action == 'install' for _, action in actions):
            with self._queue_idle() as idle:
                if not idle:
                    actions = [item for item in actions if item[1] != 'install']
        return tuple(actions)

    def _newer_than_seen(self, cli: str) -> bool:
        """최신 버전이 활성과 직전 버전보다 모두 새것인지. 되돌리면 새 버전이 직전 자리로 가므로 다시 깔지 않는다."""
        last = self._checker.last_result(cli)
        if last is None or last.latest_version is None:
            return False
        installed = self._managed.installed(cli)
        return all(version_key(last.latest_version) > version_key(item.version)
                   for item in (installed.active, installed.previous) if item)

    @contextmanager
    def _when_idle(self, cli: str, cancellation: Event, waiting: Callable[[], None] | None):
        while True:
            if cancellation.is_set():
                raise CliInstallError('cancelled', SUBSCRIPTION_CLIS[cli].install_guide)
            with self._queue_idle() as idle:
                if idle:
                    yield
                    return
            if waiting:
                waiting()
                waiting = None
            cancellation.wait(IDLE_POLL_SECONDS)

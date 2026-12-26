"""구독 CLI의 최신 버전 확인과 업데이트 안내. `translation.cli_update.<id>` 설정 키의 주인이다."""

from dataclasses import dataclass, replace
from datetime import datetime
import re
from typing import Callable, Literal

from .cli_releases import CliReleaseHttp, ReleaseHttp, latest_release
from .database import busy_timeout
from .settings import Settings
from .subscription_cli import SUBSCRIPTION_CLIS, ResolvedCli, version_key
from .update_check import RESULT_SAVE_TIMEOUT_SECONDS, CheckCancellation, _utc, check_due
from .update_http import UpdateCheckError

KEY_PREFIX = 'translation.cli_update.'


@dataclass(frozen=True)
class CliVersionCheck:
    """화면 표시용 기록. 설치는 이 값을 믿지 않고 채널을 다시 읽는다.

    실패해도 마지막으로 확인한 latest_version은 남는다.
    """

    checked_at: datetime
    latest_version: str | None
    failure_reason: str | None


@dataclass(frozen=True)
class CliUpdate:
    available: bool
    latest_version: str | None
    # install: 앱이 관리하는 사본을 ManagedClis.install로 바꾼다. manual: 사용자가 command를 직접 실행한다.
    action: Literal['install', 'manual']
    command: str | None
    guide_url: str


def _valid_version(value) -> bool:
    try:
        version_key(value)
    except ValueError:
        return False
    return True


class CliVersionChecker:
    """정상·영구 실패는 24시간, 일시 실패는 3시간 동안 다시 확인하지 않는다. 네트워크·형식 오류는 기록으로만 남긴다."""

    def __init__(self, settings: Settings, *, clock: Callable[[], datetime], http: ReleaseHttp | None = None):
        self._settings = settings
        self._clock = clock
        self._http = http

    def last_result(self, cli: str) -> CliVersionCheck | None:
        saved = self._settings.get(KEY_PREFIX + SUBSCRIPTION_CLIS[cli].id)
        if not isinstance(saved, dict) or set(saved) != {'checked_at', 'latest_version', 'failure_reason'}:
            return None
        try:
            checked_at = datetime.fromisoformat(saved['checked_at'])
        except (TypeError, ValueError):
            return None
        latest, reason = saved['latest_version'], saved['failure_reason']
        if (checked_at.tzinfo is None or (latest is not None and not _valid_version(latest))
                or (reason is not None and not (isinstance(reason, str)
                                                and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', reason)))):
            return None
        return CliVersionCheck(checked_at, latest, reason)

    def due(self, cli: str) -> bool:
        last = self.last_result(cli)
        return last is None or check_due(self._clock(), last.checked_at, last.failure_reason)

    def check(self, cli: str, cancellation: CheckCancellation | None = None) -> CliVersionCheck:
        """동기 I/O. 취소한 확인은 DB를 건드리지 않아 이전 기록이 그대로 남는다."""
        checked_at = _utc(self._clock())
        latest = reason = None
        try:
            if cancellation is not None and cancellation.is_set():
                raise UpdateCheckError('cancelled')
            http = self._http if self._http is not None else CliReleaseHttp()
            latest = latest_release(cli, http, cancellation).version
        except UpdateCheckError as error:
            reason = error.kind
        except Exception:
            # 예외 문구에는 경로나 원격 내용이 섞일 수 있어 저장하지 않는다.
            reason = 'check_failed'
        if reason == 'cancelled':
            return CliVersionCheck(checked_at, None, reason)
        result = CliVersionCheck(checked_at, latest, reason)

        def save():
            nonlocal result
            with busy_timeout(RESULT_SAVE_TIMEOUT_SECONDS):
                # 취소된 뒤에는 DB를 읽지도 않도록 이전 기록도 여기서 읽는다.
                previous = self.last_result(cli) if reason else None
                if previous:
                    result = replace(result, latest_version=previous.latest_version)
                self._settings.set(KEY_PREFIX + cli, {'checked_at': checked_at.isoformat(),
                                                      'latest_version': result.latest_version,
                                                      'failure_reason': reason})

        if cancellation is None:
            save()
        elif not cancellation.save(save):
            return CliVersionCheck(checked_at, None, 'cancelled')
        return result


def cli_update(resolved: ResolvedCli, installed_version: str | None, latest_version: str | None) -> CliUpdate:
    """시스템 PATH의 CLI는 바꾸지 않고 직접 업데이트 명령과 안내만 돌려준다."""
    cli = SUBSCRIPTION_CLIS[resolved.cli]
    available = (_valid_version(installed_version) and _valid_version(latest_version)
                 and version_key(latest_version) > version_key(installed_version))
    if resolved.source == 'system':
        return CliUpdate(available, latest_version, 'manual', cli.update_command, cli.install_guide)
    return CliUpdate(available, latest_version, 'install', None, cli.install_guide)

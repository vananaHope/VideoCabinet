"""구독 CLI 최신 버전 확인의 캐시 기간과 업데이트 안내. 네트워크를 쓰지 않는다."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from cli_channel_fakes import FakeChannel, OfflineChannel
from my_video_manager.cli_releases import CODEX_LATEST_URL
from my_video_manager.cli_update_check import CliVersionChecker, cli_update
from my_video_manager.settings import Settings
from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS, ResolvedCli
from my_video_manager.update_check import CheckCancellation
from my_video_manager.update_http import UpdateCheckError

NOW = datetime(2026, 12, 26, 9, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def settings(tmp_path):
    @contextmanager
    def connect():
        db = sqlite3.connect(tmp_path / 'settings.sqlite3')
        try:
            with db:
                yield db
        finally:
            db.close()
    return Settings(connect)


def checker(settings, channel, clock=None):
    return CliVersionChecker(settings, clock=clock or Clock(), http=channel)


@pytest.mark.parametrize('cli', tuple(SUBSCRIPTION_CLIS))
def test_success_is_cached_for_a_day(cli, settings):
    channel, clock = FakeChannel(), Clock()
    channel.publish(cli, '1.6.4', b'x')
    versions = checker(settings, channel, clock)
    assert versions.due(cli)
    result = versions.check(cli)
    assert (result.latest_version, result.failure_reason) == ('1.6.4', None)
    assert versions.last_result(cli) == result
    clock.now = NOW + timedelta(hours=23, minutes=59)
    assert not versions.due(cli)
    clock.now = NOW + timedelta(days=1)
    assert versions.due(cli)


@pytest.mark.parametrize('failure', ['network', 'timeout', 'http_503'])
def test_transient_failure_retries_after_three_hours_and_keeps_last_version(failure, settings):
    channel, clock = FakeChannel(), Clock()
    channel.publish('codex', '0.180.0', b'x')
    versions = checker(settings, channel, clock)
    versions.check('codex')
    channel.failures[CODEX_LATEST_URL] = UpdateCheckError(failure)
    clock.now = NOW + timedelta(days=2)
    result = versions.check('codex')  # 예외를 내지 않는다.
    assert (result.latest_version, result.failure_reason) == ('0.180.0', failure)
    assert versions.last_result('codex') == result
    clock.now = NOW + timedelta(days=2, hours=2, minutes=59)
    assert not versions.due('codex')
    clock.now = NOW + timedelta(days=2, hours=3)
    assert versions.due('codex')


@pytest.mark.parametrize('failure', ['invalid_release', 'unsafe_redirect', 'http_404'])
def test_lasting_failure_waits_a_day(failure, settings):
    channel, clock = FakeChannel(), Clock()
    channel.failures[CODEX_LATEST_URL] = UpdateCheckError(failure)
    versions = checker(settings, channel, clock)
    result = versions.check('codex')
    assert (result.latest_version, result.failure_reason) == (None, failure)
    clock.now = NOW + timedelta(hours=23)
    assert not versions.due('codex')
    clock.now = NOW + timedelta(days=1)
    assert versions.due('codex')


def test_unexpected_adapter_error_is_contained(settings):
    class Broken(OfflineChannel):
        def get(self, *args, **kwargs):
            raise RuntimeError('C:\\Users\\someone\\secret')

    result = checker(settings, Broken()).check('claude')
    assert result.failure_reason == 'check_failed'
    assert 'secret' not in str(settings.get('translation.cli_update.claude'))


def test_clock_moving_back_checks_again(settings):
    channel, clock = FakeChannel(), Clock()
    channel.publish('codex', '0.180.0', b'x')
    versions = checker(settings, channel, clock)
    versions.check('codex')
    clock.now = NOW - timedelta(minutes=1)
    assert versions.due('codex')


def test_each_cli_has_its_own_record(settings):
    channel = FakeChannel()
    channel.publish('codex', '0.180.0', b'x')
    versions = checker(settings, channel)
    versions.check('codex')
    assert not versions.due('codex')
    assert versions.due('claude') and versions.last_result('claude') is None


@pytest.mark.parametrize('saved', [
    'text', [], {'checked_at': NOW.isoformat(), 'latest_version': '1.0', 'failure_reason': None},
    {'checked_at': '2026-12-26T09:00:00', 'latest_version': None, 'failure_reason': None},
    {'checked_at': NOW.isoformat(), 'latest_version': None, 'failure_reason': 'Bad Reason!'},
    {'checked_at': NOW.isoformat(), 'latest_version': None},
    {'checked_at': 5, 'latest_version': None, 'failure_reason': None},
])
def test_damaged_record_reads_as_never_checked(saved, settings):
    settings.set('translation.cli_update.codex', saved)
    versions = checker(settings, OfflineChannel())
    assert versions.last_result('codex') is None
    assert versions.due('codex')


def test_cancelled_check_saves_nothing(settings):
    channel = FakeChannel()
    channel.publish('codex', '0.180.0', b'x')
    versions = checker(settings, channel)
    cancellation = CheckCancellation()
    cancellation.cancel()
    assert versions.check('codex', cancellation).failure_reason == 'cancelled'
    assert versions.last_result('codex') is None
    live = CheckCancellation()
    assert versions.check('codex', live).latest_version == '0.180.0'
    assert versions.last_result('codex').latest_version == '0.180.0'


@pytest.mark.parametrize('cancel_during_request', [False, True])
def test_cancelled_check_never_touches_the_settings_db(cancel_during_request):
    """앱은 cancel() 뒤 작업자를 기다리지 않고 DB를 닫을 수 있다."""
    cancellation = CheckCancellation()

    class ClosedSettings:
        def get(self, *args):
            raise AssertionError('취소 뒤 설정을 읽음')

        set = get

    class Channel(OfflineChannel):
        def get(self, *args, **kwargs):
            cancellation.cancel()
            return super().get(*args, **kwargs)

    if not cancel_during_request:
        cancellation.cancel()
    assert checker(ClosedSettings(), Channel()).check('codex', cancellation).failure_reason == 'cancelled'


@pytest.mark.parametrize('cli', tuple(SUBSCRIPTION_CLIS))
def test_system_cli_gets_only_manual_guidance(cli, tmp_path):
    spec = SUBSCRIPTION_CLIS[cli]
    update = cli_update(ResolvedCli(cli, 'system', tmp_path / cli), '1.0.0', '1.1.0')
    assert (update.available, update.action, update.command, update.guide_url) == (
        True, 'manual', spec.update_command, spec.install_guide)
    managed = cli_update(ResolvedCli(cli, 'managed', tmp_path / cli), '1.0.0', '1.1.0')
    assert (managed.available, managed.action, managed.command) == (True, 'install', None)


@pytest.mark.parametrize('installed, latest', [
    ('1.1.0', '1.1.0'), ('1.10.0', '1.9.0'), (None, '1.0.0'), ('1.0.0', None), ('x', '1.0.0')])
def test_no_update_offered_without_a_newer_known_version(installed, latest, tmp_path):
    assert not cli_update(ResolvedCli('codex', 'managed', tmp_path), installed, latest).available

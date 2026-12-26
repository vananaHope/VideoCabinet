"""구독 CLI 작업의 앱 수명: 뒤에서 돌리기, 진행 표시, 유휴 자동 업데이트, 종료."""
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMainWindow

from cli_channel_fakes import FakeChannel
from my_video_manager.cli_controls import CliControls
from my_video_manager.cli_manager import SubscriptionClis
from my_video_manager.update_http import UpdateCheckError
from qt_wait import wait_for
from test_cli_login import URL, fake_login, process_alive  # noqa: F401
from test_subscription_cli import path_dir  # noqa: F401
from test_translation import finish, setup, source  # noqa: F401


@pytest.fixture
def channel():
    channel = FakeChannel()
    channel.publish('codex', '3.0.0', b'three')
    return channel


@pytest.fixture
def controls(setup, path_dir, channel):  # noqa: F811
    QApplication.instance() or QApplication([])
    core, *_ = setup
    core.subscription_clis = SubscriptionClis(core.database.parent, core.settings, clock=core._clock,
                                              queue_idle=core._translations.idle, http=channel)
    host = QMainWindow()
    host.core = core
    controls = CliControls(host, startup_delay_ms=0, interval_ms=20)
    yield controls
    controls.wait_for_workers()
    host.deleteLater()


def idle(controls, cli='codex'):
    wait_for(lambda: controls.task(cli) is None)


def error(controls):
    outcome = controls.outcome('codex')
    return outcome.error if outcome else None


def test_one_task_per_cli_runs_behind_and_refreshes_the_status(controls):
    seen = []
    controls.changed.connect(lambda cli: seen.append(controls.task(cli)))
    assert controls.start('codex', 'install') and not controls.start('codex', 'status')
    idle(controls)
    assert (error(controls), controls.status('codex').managed_version) == ('', '3.0.0')
    assert any(task and task.received == task.total == 5 for task in seen)
    assert controls.start('codex', 'rollback')
    idle(controls)
    assert '이전 버전이 없습니다' in error(controls)
    assert controls.start('codex', 'remove')
    idle(controls)
    assert (error(controls), controls.status('codex').source) == ('', 'missing')
    with pytest.raises(ValueError):
        controls.start('codex', 'unknown')


@pytest.mark.parametrize('answer, outcome, state', [('approve', 'finished', 'logged_in'),
                                                   (None, 'cancelled', 'logged_out')])
def test_login_shows_the_url_and_ends_with_a_fresh_state(controls, fake_login, monkeypatch,  # noqa: F811
                                                         answer, outcome, state):
    fake = fake_login()
    monkeypatch.setenv('PATH', str(fake.home))
    assert controls.start('codex', 'login')
    wait_for(lambda: controls.task('codex').login_url == URL)
    if answer:
        fake.answer(answer)
    else:
        controls.cancel('codex')
    idle(controls)
    assert (controls.outcome('codex').result.outcome, controls.status('codex').login) == (outcome, state)


def test_automatic_update_applies_after_the_queue_goes_idle(controls, setup, channel):  # noqa: F811
    core, *_ = setup
    core.subscription_clis.install('codex')
    core.subscription_clis.set_auto_update('codex', True)
    channel.publish('codex', '4.0.0', b'four')
    source(core, core.videos()[0].id)
    plans = []
    controls._signals.planned.connect(plans.append)
    controls.schedule_startup()
    wait_for(lambda: controls.status('codex') is not None and len(plans) >= 5)
    status = controls.status('codex')
    assert (status.managed_version, status.last_check.latest_version) == ('3.0.0', '4.0.0')
    finish(core)
    wait_for(lambda: controls.status('codex').managed_version == '4.0.0')
    assert controls.status('codex').previous_version == '3.0.0'


def test_failed_automatic_update_is_not_downloaded_again_right_away(controls, setup, channel):  # noqa: F811
    core, *_ = setup
    core.subscription_clis.install('codex')
    core.subscription_clis.set_auto_update('codex', True)
    channel.failures[channel.publish('codex', '4.0.0', b'four')] = UpdateCheckError('network')
    plans = []
    controls._signals.planned.connect(plans.append)
    controls.schedule_startup()
    wait_for(lambda: error(controls))
    downloads, planned = len(channel.downloads), len(plans)
    wait_for(lambda: len(plans) >= planned + 5)
    assert plans[-1] == (('codex', 'install'),) and len(channel.downloads) == downloads
    # 직접 누른 업데이트는 막지 않는다.
    channel.failures.clear()
    wait_for(lambda: controls.start('codex', 'install'))
    idle(controls)
    assert controls.status('codex').managed_version == '4.0.0'


def test_shutdown_stops_the_login_cli_and_never_reopens_the_database(controls, setup, fake_login,  # noqa: F811
                                                                    monkeypatch):
    core, *_ = setup
    fake = fake_login()
    monkeypatch.setenv('PATH', str(fake.home))
    controls.start('codex', 'login')
    pids = fake.pids()
    changes = []
    controls.changed.connect(changes.append)
    controls.wait_for_workers()
    core.close()
    wait_for(lambda: not process_alive(pids['cli']) and not controls._threads)
    assert process_alive(pids['browser'])
    assert not controls.start('codex', 'status') and changes == []
    # 다시 열린 연결이 없으면 다른 연결이 DB를 혼자 쓸 수 있다.
    other = sqlite3.connect(core.database, timeout=0)
    assert other.execute('PRAGMA journal_mode = DELETE').fetchone() == ('delete',)
    other.close()


def test_shutdown_while_waiting_for_the_queue_keeps_the_active_copy(controls, setup, channel):  # noqa: F811
    core, *_ = setup
    core.subscription_clis.install('codex')
    channel.publish('codex', '4.0.0', b'four')
    source(core, core.videos()[0].id)
    controls.start('codex', 'install')
    wait_for(lambda: controls.task('codex').waiting)
    controls.wait_for_workers()
    assert not controls._threads
    assert core.subscription_clis.status('codex').managed_version == '3.0.0'

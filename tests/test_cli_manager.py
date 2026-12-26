"""구독 CLI 관리: 출처 설정, 번역 대기열과의 교체 순서, 자동 업데이트 판단, 로그인. 네트워크와 실제 CLI는 쓰지 않는다."""
from threading import Event

import pytest

from cli_channel_fakes import FakeChannel, OfflineChannel
from my_video_manager.cli_install import CliInstallError
from my_video_manager.cli_manager import SubscriptionClis
from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS, ResolvedCli
from my_video_manager.translation import TranslatedLine
from my_video_manager.translation_cli import SubscriptionCLITranslator
from test_cli_login import URL, fake_login, in_background  # noqa: F401
from test_subscription_cli import make_fake, make_launcher, path_dir  # noqa: F401
from test_translation import setup, source  # noqa: F401
from wait_helpers import CHILD_READY_TIMEOUT

CLIS = tuple(SUBSCRIPTION_CLIS)


@pytest.fixture
def channel():
    channel = FakeChannel()
    for cli in CLIS:
        channel.publish(cli, '3.0.0', b'three ' + cli.encode())
    return channel


@pytest.fixture
def managed(setup, path_dir, channel):  # noqa: F811
    """번역할 것이 없는 코어와, 같은 데이터 폴더·설정·대기열을 쓰고 가짜 채널에서 받는 관리자."""
    core, *_ = setup
    return core, SubscriptionClis(core.database.parent, core.settings, clock=core._clock,
                                  queue_idle=core._translations.idle, http=channel)


def wait_event(event):
    assert event.wait(CHILD_READY_TIMEOUT)


def test_settings_are_per_cli_and_survive_reopening(setup, path_dir):  # noqa: F811
    core, *_, reopen = setup
    clis = core.subscription_clis
    assert [(clis.mode(cli), clis.auto_update(cli)) for cli in CLIS] == [('auto', False)] * 3
    clis.set_mode('codex', 'managed')
    clis.set_auto_update('claude', True)
    clis = reopen().subscription_clis
    assert [clis.mode(cli) for cli in CLIS] == ['managed', 'auto', 'auto']
    assert [clis.auto_update(cli) for cli in CLIS] == [False, True, False]
    core.settings.set('translation.cli_source.codex', ['broken'])
    core.settings.set('translation.cli_auto_update.claude', 'yes')
    assert (clis.mode('codex'), clis.auto_update('claude')) == ('auto', False)
    for call in (lambda: clis.set_mode('codex', 'other'), lambda: clis.set_mode('openai_compatible', 'auto'),
                 lambda: clis.set_auto_update('codex', 1)):
        with pytest.raises(ValueError):
            call()


@pytest.mark.parametrize('cli', CLIS)
def test_mode_picks_the_executable_and_status_describes_it(cli, managed, path_dir):  # noqa: F811
    _, clis = managed
    assert (clis.status(cli).source, clis.status(cli).managed_version) == ('missing', None)
    clis.install(cli)
    assert clis.resolve(cli).source == 'managed'
    system = make_fake(path_dir, SUBSCRIPTION_CLIS[cli].executable, stdout='1.0.0')
    assert clis.resolve(cli) == ResolvedCli(cli, 'system', system)
    clis.check(cli)
    status = clis.status(cli)
    assert (status.source, status.version, status.managed_version) == ('system', '1.0.0', '3.0.0')
    assert status.update.available and status.update.action == 'manual'
    clis.set_mode(cli, 'managed')
    assert clis.resolve(cli).source == 'managed'


def test_translator_runs_the_managed_copy_without_self_update(setup, tmp_path, path_dir):  # noqa: F811
    core, *_ = setup
    stub = tmp_path / 'managed' / 'claude-stub.py'
    stub.parent.mkdir()
    stub.write_text('''
import json, os, sys
assert os.environ['DISABLE_AUTOUPDATER'] == '1'
targets = json.loads(sys.stdin.read().split('SUBTITLE_DATA_JSON:\\n', 1)[1])['targets']
print(json.dumps({'structured_output': {'glossary': [], 'lines': [{'id': t['id'], 'text': '관리형'} for t in targets]}}))
''', encoding='utf-8')
    launcher = make_launcher(stub.parent, 'claude', stub)
    translator = SubscriptionCLITranslator(tmp_path, resolve=lambda cli: ResolvedCli(cli, 'managed', launcher))
    line = TranslatedLine('one', 'Hello')
    assert [item.text for item in translator.translate((line,), 'en', cli='claude')] == ['관리형']


@pytest.mark.parametrize('status, kind', [(1, 'authentication'), (0, 'other'), (2, 'other')])
def test_antigravity_checks_login_before_a_call_that_would_wait_for_it(tmp_path, path_dir, status, kind):  # noqa: F811
    from my_video_manager.translation import TranslationError
    calls = tmp_path / 'calls'
    stub = tmp_path / 'agy-stub.py'
    stub.write_text(f'''
import sys
open({str(calls)!r}, 'a').write(' '.join(sys.argv[1:3]) + '\\n')
if sys.argv[1:] == ['login', '--status']:
    print('Error: not signed in' if {status} == 1 else '', file=sys.stderr)
    sys.exit({status})
sys.exit('boom')
''', encoding='utf-8')
    make_launcher(path_dir, 'agy', stub)
    translator = SubscriptionCLITranslator(tmp_path / 'data')
    for _ in range(2):
        with pytest.raises(TranslationError) as raised:
            translator.translate((TranslatedLine('one', 'Hello'),), 'en', cli='antigravity')
        assert raised.value.kind == kind
    # 실패하면 다음 호출에서 로그인을 다시 확인한다.
    expected = ['login --status'] if status == 1 else ['login --status', '--input-format stream-json']
    assert calls.read_text().splitlines() == expected * 2


def test_replacement_waits_for_the_running_batch_and_the_rest_of_the_queue(managed, setup, channel):  # noqa: F811
    core, clis = managed
    _, _, translator, *_ = setup
    clis.install('codex')
    channel.publish('codex', '4.0.0', b'four')
    started, release, waiting = Event(), Event(), Event()

    def respond(lines):
        started.set()
        wait_event(release)
        return tuple(TranslatedLine(line.id, '번역') for line in lines)

    translator.response = respond
    source(core, core.videos()[0].id)  # 다섯 줄을 두 줄씩 세 묶음으로 번역한다.
    batch = in_background(core.process_next_translation)
    wait_event(started)
    updated = in_background(lambda: clis.install('codex', waiting=waiting.set))
    wait_event(waiting)
    assert clis.status('codex').managed_version == '3.0.0'
    release.set()
    assert batch().state == 'queued'
    # 묶음 사이에도 대기열에 할 일이 남아 있으면 바꾸지 않는다.
    assert core.translation_ready() and clis.status('codex').managed_version == '3.0.0'
    while core.translation_ready():
        core.process_next_translation()
    assert updated().version == '4.0.0'
    assert clis.status('codex').previous_version == '3.0.0'


@pytest.mark.parametrize('action', ['install', 'rollback', 'remove'])
def test_waiting_replacement_can_be_cancelled(managed, channel, action):
    core, clis = managed
    clis.install('codex')
    channel.publish('codex', '4.0.0', b'four')
    clis.install('codex')
    channel.publish('codex', '5.0.0', b'five')
    source(core, core.videos()[0].id)
    cancellation = Event()
    with pytest.raises(CliInstallError) as raised:
        getattr(clis, action)('codex', cancellation=cancellation, waiting=cancellation.set)
    assert raised.value.kind == 'cancelled'
    status = clis.status('codex')
    assert (status.managed_version, status.previous_version) == ('4.0.0', '3.0.0')


def test_first_install_does_not_wait_and_translation_does_not_start_during_a_swap(managed):
    core, clis = managed
    source(core, core.videos()[0].id)
    clis.install('claude', waiting=lambda: pytest.fail('바꿀 사본이 없는데 기다렸다'))
    with core._translations.idle() as idle:
        assert not idle
        assert core.process_next_translation() is None  # 교체하는 동안에는 새 묶음을 시작하지 않는다.
    assert core.process_next_translation() is not None


def test_maintenance_checks_present_clis_and_updates_only_opted_in_managed_copies(managed, channel, path_dir):  # noqa: F811
    core, clis = managed
    assert clis.maintenance(check=True) == ()  # 설치되지 않은 CLI의 채널에는 묻지 않는다.
    system = make_fake(path_dir, 'claude', stdout='1.0.0')
    before = system.read_bytes()
    clis.install('codex')
    assert clis.maintenance(check=True) == (('codex', 'check'), ('claude', 'check'))
    assert clis.maintenance(check=False) == ()
    for cli in ('codex', 'claude'):
        clis.set_auto_update(cli, True)
    # 앱의 새 버전 확인을 꺼도 자동 업데이트를 켠 관리형 사본은 확인한다. 시스템 CLI는 아니다.
    assert clis.maintenance(check=False) == (('codex', 'check'),)
    for cli in ('codex', 'claude'):
        channel.publish(cli, '4.0.0', b'four')
        clis.check(cli)
    assert clis.maintenance(check=True) == (('codex', 'install'),)
    source(core, core.videos()[0].id)
    assert clis.maintenance(check=True) == ()
    while core.translation_ready():
        core.process_next_translation()
    assert clis.maintenance(check=True) == (('codex', 'install'),)
    clis.install('codex')
    assert clis.status('codex').previous_version == '3.0.0'
    assert clis.maintenance(check=True) == () and system.read_bytes() == before


def test_rolled_back_version_is_not_installed_again_until_a_newer_one(managed, channel):
    _, clis = managed
    clis.set_auto_update('codex', True)
    clis.install('codex')
    channel.publish('codex', '4.0.0', b'four')
    clis.install('codex')
    clis.check('codex')
    assert clis.rollback('codex').version == '3.0.0'
    assert clis.maintenance(check=True) == ()
    channel.publish('codex', '5.0.0', b'five')
    clis.check('codex')
    assert clis.maintenance(check=True) == (('codex', 'install'),)


@pytest.mark.parametrize('answer, expected', [
    ('approve', ('finished', 'logged_in')), ('deny', ('failed', 'logged_out')), (None, ('cancelled', 'logged_out'))])
def test_login_returns_the_state_read_afterwards(setup, path_dir, fake_login, monkeypatch, answer, expected):  # noqa: F811
    core, *_ = setup
    assert core.subscription_clis.login('codex').outcome == 'missing_cli'
    fake, cancellation, urls = fake_login(), Event(), []
    monkeypatch.setenv('PATH', str(fake.home))
    result = in_background(lambda: core.subscription_clis.login('codex', cancellation=cancellation, on_url=urls.append))
    fake.pids()
    if answer:
        fake.answer(answer)
    else:
        cancellation.set()
    done = result()
    assert (done.outcome, done.state) == expected and urls == [URL]


def test_login_never_restarts_a_signed_in_cli(setup, path_dir, fake_login, monkeypatch):  # noqa: F811
    core, *_ = setup
    fake = fake_login()
    monkeypatch.setenv('PATH', str(fake.home))
    fake.answer('signed-in')
    done = core.subscription_clis.login('codex')
    assert (done.outcome, done.state) == ('already', 'logged_in')
    assert not fake.started() and (fake.home / 'signed-in').exists()


def test_login_asks_again_when_the_state_is_unknown(setup, path_dir, fake_login, monkeypatch):  # noqa: F811
    from my_video_manager import cli_manager
    core, *_ = setup
    fake = fake_login()
    monkeypatch.setenv('PATH', str(fake.home))
    answers = ['unknown', 'logged_in']
    monkeypatch.setattr(cli_manager, 'detect_login', lambda resolved: answers.pop(0))
    assert core.subscription_clis.login('codex').outcome == 'already' and not fake.started()


def test_login_never_starts_while_the_state_stays_unknown(setup, path_dir, fake_login, monkeypatch):  # noqa: F811
    from my_video_manager import cli_manager
    core, *_ = setup
    fake = fake_login()
    monkeypatch.setenv('PATH', str(fake.home))
    monkeypatch.setattr(cli_manager, 'detect_login', lambda resolved: 'unknown')
    monkeypatch.setattr(cli_manager, 'run_login', lambda *args, **options: pytest.fail('로그인을 시작했습니다.'))
    done = core.subscription_clis.login('codex')
    assert (done.outcome, done.state) == ('unverified', 'unknown')


def test_status_uses_no_network(setup, path_dir):  # noqa: F811
    core, *_ = setup
    make_fake(path_dir, 'codex', stdout='codex-cli 0.128.0')
    clis = SubscriptionClis(core.database.parent, core.settings, clock=core._clock,
                            queue_idle=core._translations.idle, http=OfflineChannel())
    status = clis.status('codex')
    assert (status.version, status.support, status.login) == ('0.128.0', 'outdated_unsupported', 'logged_in')

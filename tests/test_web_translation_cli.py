"""번역 대화상자와 설정의 구독 CLI: 설치부터 로그인까지의 상태, 단추, 안내. 공식 채널과 CLI는 가짜다."""
import json
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QApplication, QMainWindow

from cli_channel_fakes import FakeChannel
from my_video_manager import cli_manager, web_translation_cli
from my_video_manager.cli_controls import CliControls
from my_video_manager.cli_manager import SubscriptionClis
from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS
from my_video_manager.update_http import UpdateCheckError
from my_video_manager.web_dialogs_models import DialogModel
from qt_wait import wait_for
from test_subscription_cli import make_fake, path_dir  # noqa: F401
from test_translation import finish, setup, source  # noqa: F401
from test_translation_connection import connected  # noqa: F401
from test_web_dialogs import state, within
from test_web_library_page import window_factory as base_window_factory  # noqa: F401
from test_web_translation import capture, choose, click, core, js, loaded, window_factory  # noqa: F401
from test_web_translation_api import idle_gemma
from wait_helpers import CHILD_READY_TIMEOUT

CLIS = tuple(SUBSCRIPTION_CLIS)
URL = 'https://auth.example/authorize?state=abc'


class FakeAccount:
    """CLI 실행을 대신한다. 관리형 버전은 폴더 이름에서, 시스템 버전은 system에서 읽는다."""

    def __init__(self):
        self.system, self.state = '9.0.0', 'logged_out'
        self.finish_login, self.result = Event(), 'finished'

    def version(self, resolved):
        if resolved.path is None:
            return None
        return resolved.path.parent.name.partition('-')[0] if resolved.source == 'managed' else self.system

    def login(self, resolved):
        return 'unknown' if resolved.path is None else self.state

    def run_login(self, resolved, cancellation, *, on_url=None):
        on_url(URL)
        while not self.finish_login.wait(0.01):
            if cancellation.is_set():
                return 'cancelled'
        if self.result == 'finished':
            self.state = 'logged_in'
        return self.result


@pytest.fixture
def account(monkeypatch):
    account = FakeAccount()
    monkeypatch.setattr(cli_manager, 'detect_version', account.version)
    monkeypatch.setattr(cli_manager, 'detect_login', account.login)
    monkeypatch.setattr(cli_manager, 'run_login', account.run_login)
    return account


@pytest.fixture
def channel():
    channel = FakeChannel()
    for cli in CLIS:
        channel.publish(cli, '3.0.0', b'three ' + cli.encode())
    return channel


def use_fakes(core, channel):  # noqa: F811
    core.subscription_clis = SubscriptionClis(core.database.parent, core.settings, clock=core._clock,
                                              queue_idle=core._translations.idle, http=channel)


@pytest.fixture
def dialog(setup, path_dir, account, channel, monkeypatch):  # noqa: F811
    """웹 화면 없이 번역 대화상자 모델만 연다. opened에는 브라우저로 연 주소가 쌓인다."""
    QApplication.instance() or QApplication([])
    core, *_ = setup  # noqa: F811
    use_fakes(core, channel)
    host = QMainWindow()
    host.core = core
    controls = CliControls(host)
    opened = []
    monkeypatch.setattr(web_translation_cli.QDesktopServices, 'openUrl', lambda url: opened.append(QUrl(url).toString()) or True)
    owner = SimpleNamespace(core=core, window=SimpleNamespace(clis=controls, gemma=idle_gemma(core)), publish=lambda: None)
    model = DialogModel(owner, 'translation')
    model.opened = opened
    settle(model)
    yield model
    controls.wait_for_workers()
    host.deleteLater()


def shown(dialog, cli='codex'):
    return next(item for item in dialog.snapshot()['translation_clis'] if item['id'] == cli)


def buttons(dialog, cli='codex'):
    return [action['id'] for action in shown(dialog, cli)['actions']]


def press(dialog, command, cli='codex', **values):
    """화면에 보이는 단추만 누른다."""
    assert command in ('refresh', 'auto-update') or command in buttons(dialog, cli)
    dialog.act('cli', {'cli': cli, 'command': command, **values})


def settle(dialog):
    wait_for(lambda: all(item['task'] is None for item in dialog.snapshot()['translation_clis']))


def notice(dialog, cli='codex'):
    found = shown(dialog, cli)['notice']
    return (found['tone'], found['message']) if found else ('', '')


def reopen(dialog):
    dialog.dispose()
    model = DialogModel(dialog.owner, 'translation')
    model.opened = dialog.opened
    return model


@pytest.mark.parametrize('cli', CLIS)
def test_one_press_goes_from_missing_through_install_and_login_to_ready(dialog, account, channel, cli):
    missing = shown(dialog, cli)
    assert (missing['source'], missing['login_label'], buttons(dialog, cli)) == ('missing', '', ['setup', 'guide'])
    paused, resume = Event(), Event()
    channel.after_chunk = lambda: (paused.set(), resume.wait(CHILD_READY_TIMEOUT))
    press(dialog, 'setup', cli)
    wait_for(paused.is_set)
    wait_for(lambda: shown(dialog, cli)['task']['percent'])
    downloading = shown(dialog, cli)['task']
    assert 0 < downloading['percent'] < 100 and '내려받는 중' in downloading['label'] and not downloading['locked']
    assert buttons(dialog, cli) == ['cancel']
    resume.set()
    # claude가 출력하는 주소는 코드를 붙여 넣는 방식이라 열어도 로그인이 끝나지 않는다.
    expected = ['cancel'] if cli == 'claude' else ['cancel', 'open-login']
    wait_for(lambda: '브라우저에서 로그인' in shown(dialog, cli)['task']['label'] and buttons(dialog, cli) == expected)
    during = shown(dialog, cli)
    assert (during['source_label'], during['version'], during['login']) == ('앱 관리형', '3.0.0', 'logged_out')
    if cli != 'claude':
        press(dialog, 'open-login', cli)
        assert dialog.opened == [URL]
    account.finish_login.set()
    settle(dialog)
    ready = shown(dialog, cli)
    assert (ready['login'], ready['login_label'], notice(dialog, cli)[0]) == ('logged_in', '로그인됨', 'success')
    assert buttons(dialog, cli) == ['remove']


def test_an_existing_login_is_used_without_starting_a_new_one(dialog, account, monkeypatch):
    account.state = 'logged_in'
    monkeypatch.setattr(cli_manager, 'run_login', lambda *args, **options: pytest.fail('로그인을 다시 시작했습니다.'))
    press(dialog, 'setup')
    settle(dialog)
    assert shown(dialog)['login'] == 'logged_in' and notice(dialog) == ('success', '설치했습니다.')


def test_cancelled_download_leaves_nothing_and_does_not_start_the_login(dialog, channel):
    paused, resume = Event(), Event()
    channel.after_chunk = lambda: (paused.set(), resume.wait(CHILD_READY_TIMEOUT))
    press(dialog, 'setup')
    wait_for(paused.is_set)
    press(dialog, 'cancel')
    assert (shown(dialog)['task']['label'], buttons(dialog)) == ('취소하는 중…', [])
    resume.set()
    settle(dialog)
    assert notice(dialog) == ('info', '내려받기를 취소했습니다.')
    assert (shown(dialog)['source'], buttons(dialog)) == ('missing', ['setup', 'guide'])
    press(dialog, 'refresh')
    settle(dialog)
    assert notice(dialog) == ('', '')  # 다시 확인하면 지난 결과를 남기지 않는다.


@pytest.mark.parametrize('result,tone,message', [
    ('cancelled', 'info', '취소'), ('timeout', 'warning', '10분'), ('failed', 'error', '‘codex login’'),
])
def test_login_that_does_not_finish_explains_what_to_do(dialog, account, result, tone, message):
    press(dialog, 'setup')
    wait_for(lambda: 'open-login' in buttons(dialog))
    if result == 'cancelled':
        press(dialog, 'cancel')
    else:
        account.result = result
        account.finish_login.set()
    settle(dialog)
    assert notice(dialog)[0] == tone and message in notice(dialog)[1]
    assert shown(dialog)['source'] == 'managed' and buttons(dialog)[0] == 'login'


def test_unknown_login_state_never_starts_a_login_that_could_erase_it(dialog, account):
    account.state = 'unknown'
    press(dialog, 'setup')
    settle(dialog)
    assert shown(dialog)['login_label'] == '로그인 확인 안 됨'
    assert notice(dialog)[0] == 'warning' and '저장된 로그인이 지워질 수' in notice(dialog)[1]


def test_failed_install_shows_the_reason_and_can_be_tried_again(dialog, channel):
    url = next(iter(channel.files))
    channel.failures[url] = UpdateCheckError('network')
    press(dialog, 'setup')
    settle(dialog)
    assert notice(dialog)[0] == 'error' and '다운로드가 끊겼습니다' in notice(dialog)[1]
    assert buttons(dialog) == ['setup', 'guide']
    press(dialog, 'guide')
    assert dialog.opened == [SUBSCRIPTION_CLIS['codex'].install_guide]


def test_managed_copy_updates_rolls_back_and_is_removed_after_confirmation(dialog, account, channel):
    account.state = 'logged_in'
    press(dialog, 'setup')
    settle(dialog)
    channel.publish('codex', '4.0.0', b'four')
    press(dialog, 'refresh')
    settle(dialog)
    assert (shown(dialog)['new_version'], buttons(dialog)) == ('4.0.0', ['install', 'remove'])
    press(dialog, 'install')
    settle(dialog)
    assert (shown(dialog)['version'], shown(dialog)['new_version']) == ('4.0.0', '')
    assert notice(dialog) == ('success', '4.0.0 버전으로 업데이트했습니다.')
    assert buttons(dialog) == ['rollback', 'remove']
    press(dialog, 'refresh')
    settle(dialog)
    assert notice(dialog) == ('info', '최신 버전입니다.')
    press(dialog, 'rollback')
    settle(dialog)
    assert (shown(dialog)['version'], notice(dialog)[1]) == ('3.0.0', '3.0.0 버전으로 되돌렸습니다.')
    press(dialog, 'remove')
    assert '로그인 정보' in dialog.snapshot()['confirmation'] and shown(dialog)['task'] is None
    dialog.act('confirm', {})
    settle(dialog)
    assert shown(dialog)['source'] == 'missing' and notice(dialog)[0] == 'success'


def test_latest_version_notice_needs_a_known_version(dialog, account, path_dir):  # noqa: F811
    launcher = make_fake(path_dir, 'codex')
    press(dialog, 'refresh')
    settle(dialog)
    account.system = None
    press(dialog, 'refresh')
    settle(dialog)
    assert (shown(dialog)['source'], notice(dialog)) == ('system', ('', ''))
    launcher.unlink()
    press(dialog, 'refresh')
    settle(dialog)
    assert (shown(dialog)['source'], notice(dialog)) == ('missing', ('', ''))


def test_failed_version_check_is_told(dialog, account, channel):
    account.state = 'logged_in'
    press(dialog, 'setup')
    settle(dialog)
    channel.failures.update({url: UpdateCheckError('network') for url in (*channel.documents, *channel.files)})
    press(dialog, 'refresh')
    settle(dialog)
    assert notice(dialog)[0] == 'warning' and '새 버전을 확인하지 못했습니다' in notice(dialog)[1]


def test_replacing_waits_for_the_translation_queue_and_can_be_cancelled(dialog, account, channel):
    core = dialog.core  # noqa: F811
    account.state = 'logged_in'
    press(dialog, 'setup')
    settle(dialog)
    channel.publish('codex', '4.0.0', b'four')
    press(dialog, 'refresh')
    settle(dialog)
    source(core, core.videos()[0].id)
    press(dialog, 'install')
    wait_for(lambda: '번역이 끝나면 바꿉니다' in shown(dialog)['task']['label'])
    assert shown(dialog)['version'] == '3.0.0'
    press(dialog, 'cancel')
    settle(dialog)
    assert (shown(dialog)['version'], notice(dialog)) == ('3.0.0', ('info', '업데이트를 취소했습니다.'))
    press(dialog, 'install')
    wait_for(lambda: '번역이 끝나면 바꿉니다' in shown(dialog)['task']['label'])
    finish(core)
    settle(dialog)
    assert shown(dialog)['version'] == '4.0.0'
    core.request_translation(core.videos()[0].id)
    for command, label in (('rollback', '되돌립니다'), ('remove', '제거합니다')):
        press(dialog, command)
        if command == 'remove':
            dialog.act('confirm', {})
        wait_for(lambda: f'번역이 끝나면 {label}' in shown(dialog)['task']['label'])
        press(dialog, 'cancel')
        settle(dialog)
        assert shown(dialog)['version'] == '4.0.0'


def test_automatic_update_toggle_is_saved_right_away(dialog):
    assert not shown(dialog)['auto_update']
    press(dialog, 'auto-update', enabled=True)
    assert shown(dialog)['auto_update'] and dialog.core.subscription_clis.auto_update('codex')
    with pytest.raises(ValueError):
        press(dialog, 'auto-update')


@pytest.mark.parametrize('cli', CLIS)
def test_system_cli_is_never_replaced_and_can_be_left_and_taken_back(dialog, account, channel, path_dir, cli):  # noqa: F811
    launcher = make_fake(path_dir, SUBSCRIPTION_CLIS[cli].executable)
    before = launcher.read_bytes()
    account.system, account.state = '2.99.0', 'logged_in'
    press(dialog, 'refresh', cli)
    settle(dialog)
    press(dialog, 'refresh', cli)
    settle(dialog)
    system = shown(dialog, cli)
    assert (system['source_label'], system['version'], system['new_version']) == ('시스템에 설치된 CLI 사용 중', '2.99.0', '3.0.0')
    assert SUBSCRIPTION_CLIS[cli].update_command in system['hint'] and buttons(dialog, cli) == ['managed']
    press(dialog, 'managed', cli)
    settle(dialog)
    assert (shown(dialog, cli)['source'], shown(dialog, cli)['version']) == ('managed', '3.0.0')
    assert buttons(dialog, cli) == ['system', 'remove']
    press(dialog, 'system', cli)
    settle(dialog)
    assert shown(dialog, cli)['source'] == 'system' and buttons(dialog, cli) == ['managed', 'remove']
    # 받아 둔 사본이 있으면 다시 받지 않고 바꾼다.
    downloads = len(channel.downloads)
    press(dialog, 'managed', cli)
    settle(dialog)
    assert shown(dialog, cli)['source'] == 'managed' and len(channel.downloads) == downloads
    assert launcher.read_bytes() == before


def test_cancelled_switch_keeps_the_system_cli(dialog, channel, path_dir):  # noqa: F811
    make_fake(path_dir, 'codex')
    press(dialog, 'refresh')
    settle(dialog)
    channel.after_chunk = lambda: dialog.owner.window.clis.cancel('codex')
    press(dialog, 'managed')
    settle(dialog)
    assert (shown(dialog)['source'], dialog.core.subscription_clis.mode('codex')) == ('system', 'auto')
    assert notice(dialog) == ('info', '전환을 취소했습니다.')


def test_outdated_cli_is_warned_about_with_the_way_out(dialog, account, path_dir):  # noqa: F811
    account.system = '0.1.0'
    make_fake(path_dir, 'codex')
    press(dialog, 'refresh')
    settle(dialog)
    outdated = shown(dialog)
    assert outdated['support'] == 'outdated_unsupported'
    assert SUBSCRIPTION_CLIS['codex'].minimum_version in outdated['warning'] and 'codex update' in outdated['warning']


def test_work_outlives_the_dialog_and_its_result_is_shown_once(dialog, channel):
    url = next(iter(channel.files))
    channel.failures[url] = UpdateCheckError('network')
    press(dialog, 'setup')
    closed = reopen(dialog)
    settle(closed)
    assert notice(closed)[0] == 'error'
    unseen = reopen(closed)  # 다른 CLI를 고른 채 닫아 결과를 보지 못했다.
    settle(unseen)
    assert notice(unseen)[0] == 'error'
    unseen.act('cli', {'cli': 'codex', 'command': 'seen'})
    again = reopen(unseen)
    settle(again)
    assert notice(again) == ('', '')


def test_automatic_update_failure_says_it_was_automatic(dialog, account, channel):
    account.state = 'logged_in'
    press(dialog, 'setup')
    settle(dialog)
    channel.publish('codex', '4.0.0', b'four')
    channel.failures[next(reversed(channel.files))] = UpdateCheckError('network')
    dialog.owner.window.clis.start('codex', 'install', automatic=True)
    settle(dialog)
    assert notice(dialog)[0] == 'error' and notice(dialog)[1].startswith('자동 업데이트하지 못했습니다.')


def test_switching_replaces_a_managed_copy_that_cannot_translate(dialog, account, channel, path_dir):  # noqa: F811
    account.state = 'logged_in'
    channel.publish('codex', '0.1.0', b'old')
    press(dialog, 'setup')
    settle(dialog)
    make_fake(path_dir, 'codex')
    press(dialog, 'refresh')
    settle(dialog)
    channel.publish('codex', '4.0.0', b'four')
    press(dialog, 'managed')
    settle(dialog)
    assert (shown(dialog)['source'], shown(dialog)['version'], shown(dialog)['warning']) == ('managed', '4.0.0', '')


def test_confirming_retries_translations_that_failed_while_the_dialog_was_open(dialog, setup):  # noqa: F811
    from my_video_manager.translation import TranslationError
    core, _, adapter, *_ = setup  # noqa: F811
    dialog.owner.pop = lambda **_: None
    dialog.owner.window.statusBar = lambda: SimpleNamespace(showMessage=lambda *_: None)
    source(core, core.videos()[0].id)
    adapter.error = TranslationError('authentication', '로그인 필요')
    core.process_next_translation()
    assert [entry.state for entry in core.translation_queue()] == ['failed']
    assert '1건을' in dialog.snapshot()['description']
    dialog.act('save', dialog.values)
    assert [entry.state for entry in core.translation_queue()] == ['queued']


def test_second_command_is_refused_while_one_is_running(dialog):
    press(dialog, 'setup')
    wait_for(lambda: 'open-login' in buttons(dialog))
    with pytest.raises(ValueError, match='끝난 뒤'):
        dialog.act('cli', {'cli': 'codex', 'command': 'install'})
    for values in ({'cli': 'other', 'command': 'refresh'}, {'cli': 'codex', 'command': 'status'}, {}):
        with pytest.raises(ValueError):
            dialog.act('cli', values)


def test_real_screen_installs_logs_in_and_shows_it_in_settings(window_factory, core, path_dir, account, channel):  # noqa: F811
    use_fakes(core, channel)
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    paused, resume = Event(), Event()
    channel.after_chunk = lambda: (paused.set(), resume.wait(CHILD_READY_TIMEOUT))

    def text():
        return js(window, 'document.querySelector("[data-cli]").textContent')

    def check():
        loaded(window)
        wait_for(lambda: '설치 안 됨' in text())
        capture(window, 'cli-missing')
        # JS click은 초점을 옮기지 않고, 활성 창이 아니면 focus()도 초점 이벤트를 내지 않는다. 사용자가 누를 때처럼 둘 다 준다.
        js(window, '''(button => {button.focus(); button.dispatchEvent(new FocusEvent('focusin', {bubbles: true}))})(
            [...document.querySelectorAll('[data-cli] button')].find(e => e.textContent === '설치하고 로그인'))''')
        click(window, '설치하고 로그인')
        wait_for(paused.is_set)
        wait_for(lambda: '내려받는 중' in text())
        # 누른 단추가 사라져도 초점은 CLI 묶음 안에 남는다.
        wait_for(lambda: js(window, 'document.activeElement.textContent') == '상태 새로고침')
        capture(window, 'cli-downloading')
        resume.set()
        wait_for(lambda: '브라우저에서 로그인' in text())
        capture(window, 'cli-login')
        account.finish_login.set()
        wait_for(lambda: '로그인됨' in text())
        capture(window, 'cli-ready')
        # 고른 방식의 상태만 보인다.
        choose(window, '번역 방식', 'claude')
        wait_for(lambda: '설치하고 로그인' in text())
        assert js(window, 'document.querySelectorAll("[data-cli]").length') == 1
        choose(window, '번역 방식', 'openai_compatible')
        assert not js(window, '!!document.querySelector("[data-cli]")')
        click(window, '취소')
    within(window.translations.settings, dialogs, check)
    window.navigate_web_tab('settings')
    wait_for(lambda: js(window, '!!document.querySelector("[data-category=translation]")'))
    js(window, 'document.querySelector("[data-category=translation]").click()')
    wait_for(lambda: '앱 관리형 · 3.0.0' in js(window, 'document.querySelector("[aria-label=\'번역 설정\']").textContent'))
    assert '로그인됨' in js(window, 'document.querySelector("[aria-label=\'번역 설정\']").textContent')
    assert json.loads(window.web_host.controllers['settings'].bridge.snapshot())['translationCliStatus']['source'] == 'managed'
    capture(window, 'settings-cli')

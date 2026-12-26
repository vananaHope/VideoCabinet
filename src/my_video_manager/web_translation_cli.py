"""번역 대화상자와 설정에 보이는 구독 CLI의 설치·로그인·업데이트 상태와 단추."""
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from .cli_controls import CliOutcome, CliTask
from .cli_manager import CliStatus
from .subscription_cli import SUBSCRIPTION_CLIS
from .web_translation_data import (TranslationCliActionData, TranslationCliData, TranslationCliNoticeData,
                                   TranslationCliTaskData)

NAMES = {'codex': 'Codex', 'claude': 'Claude', 'antigravity': 'Antigravity'}
SOURCES = {'system': '시스템에 설치된 CLI 사용 중', 'managed': '앱 관리형', 'missing': '설치 안 됨'}
LOGINS = {'logged_in': '로그인됨', 'logged_out': '로그인 필요', 'unknown': '로그인 확인 안 됨'}
CANCELLED = {'install': '업데이트를 취소했습니다.', 'rollback': '되돌리기를 취소했습니다.', 'remove': '제거를 취소했습니다.', 'managed': '전환을 취소했습니다.'}
# 화면이 바로 시작할 수 있는 작업. 제거는 확인 창을, 새로고침은 상태에 맞는 작업을 거친다.
STARTS = ('setup', 'login', 'managed', 'system', 'install', 'rollback')


def cli_data(controls, cli: str) -> TranslationCliData:
    """네트워크와 프로세스를 쓰지 않고 마지막으로 조회한 상태를 옮긴다."""
    status, task, outcome = controls.status(cli), controls.task(cli), controls.outcome(cli)
    data = TranslationCliData(
        id=cli, source='', source_label='확인 중…', version='', support='unknown', login='', login_label='',
        new_version='', auto_update=controls.clis.auto_update(cli), hint='', warning='',
        task=_task(cli, task) if task else None, notice=_notice(cli, outcome, status) if outcome else None, actions=[])
    if status is not None:
        data.update(source=status.source, source_label=SOURCES[status.source], version=status.version or '',
                    support=status.support, login=status.login,
                    login_label='' if status.source == 'missing' else LOGINS[status.login],
                    new_version=status.update.latest_version if status.update.available else '',
                    hint=_hint(status), warning=_warning(status), actions=_actions(status))
    if task is not None and _cancellable(task):
        data['actions'] = _task_actions(cli, task)
    return data


def _button(identifier, label, destructive=False) -> TranslationCliActionData:
    return TranslationCliActionData(id=identifier, label=label, destructive=destructive)


def _actions(status: CliStatus) -> list[TranslationCliActionData]:
    if status.source == 'missing':
        return [_button('setup', '설치하고 로그인'), _button('guide', '공식 설치 안내')]
    actions = []
    if status.login != 'logged_in':
        actions.append(_button('login', '로그인'))
    if status.source == 'system':
        actions.append(_button('managed', '앱 관리형으로 전환'))
    else:
        if status.update.available or status.support == 'outdated_unsupported':
            actions.append(_button('install', '지금 업데이트'))
        if status.previous_version:
            actions.append(_button('rollback', f'직전 버전({status.previous_version})으로 되돌리기'))
        if status.system_installed:
            actions.append(_button('system', '시스템 CLI로 전환'))
    if status.managed_version:
        actions.append(_button('remove', '앱 관리형 제거', destructive=True))
    return actions


def _hint(status: CliStatus) -> str:
    name, spec = NAMES[status.cli], SUBSCRIPTION_CLIS[status.cli]
    if status.source == 'missing':
        return (f'공식 배포처에서 {name} CLI(수백 MB)를 앱 데이터 폴더에 받은 뒤, 브라우저에서 구독 계정으로 로그인합니다. '
                f'터미널에서 설치한 ‘{spec.executable}’가 있으면 그것을 먼저 씁니다.')
    if status.source == 'system' and status.update.available and status.support != 'outdated_unsupported':
        return (f'앱은 시스템에 설치된 CLI를 바꾸지 않습니다. 업데이트하려면 터미널에서 ‘{spec.update_command}’를 실행하거나 '
                '앱 관리형으로 전환하세요.')
    return ''


def _warning(status: CliStatus) -> str:
    if status.source == 'missing' or status.support != 'outdated_unsupported':
        return ''
    fix = (f'터미널에서 ‘{SUBSCRIPTION_CLIS[status.cli].update_command}’를 실행하거나 앱 관리형으로 전환하세요.'
           if status.source == 'system' else '‘지금 업데이트’를 누르세요.')
    return f'이 버전으로는 번역할 수 없습니다. {status.minimum_version} 이상이 필요합니다. {fix}'


def _cancellable(task: CliTask) -> bool:
    return task.action not in ('status', 'check', 'system')


def _task(cli: str, task: CliTask) -> TranslationCliTaskData:
    percent = None
    if task.cancellation.is_set():
        label = '취소하는 중…'
    elif task.action == 'login':
        label = '브라우저에서 로그인을 마치면 여기에 바로 표시합니다.'
    elif task.action in ('install', 'setup', 'managed'):
        if task.waiting:
            label = '다 받았습니다. 진행 중인 번역이 끝나면 바꿉니다.'
        elif task.total:
            percent = task.received * 100 // task.total
            label = f'내려받는 중… {percent}% ({task.received / 1024 / 1024:.0f} / {task.total / 1024 / 1024:.0f} MB)'
        else:
            label = '받을 파일을 확인하는 중…'
    elif task.waiting:
        label = f'진행 중인 번역이 끝나면 {"되돌립니다" if task.action == "rollback" else "제거합니다"}.'
    else:
        label = {'status': '상태 확인 중…', 'check': '상태 확인 중…', 'rollback': '되돌리는 중…',
                 'remove': '제거하는 중…', 'system': '전환하는 중…'}[task.action]
    return TranslationCliTaskData(label=label, percent=percent, locked=not _cancellable(task))


def _task_actions(cli: str, task: CliTask) -> list[TranslationCliActionData]:
    if task.cancellation.is_set():
        return []
    actions = [_button('cancel', '로그인 취소' if task.action == 'login' else '취소')]
    if task.login_url and SUBSCRIPTION_CLIS[cli].login_url_finishes:
        actions.append(_button('open-login', '브라우저가 열리지 않았으면 열기'))
    return actions


def _notice(cli: str, outcome: CliOutcome, status: CliStatus | None) -> TranslationCliNoticeData | None:
    def notice(tone, message):
        return TranslationCliNoticeData(tone=tone, message=message)

    if outcome.cancelled:
        return notice('info', CANCELLED.get(outcome.action, '내려받기를 취소했습니다.'))
    if outcome.error:
        return notice('error', f'자동 업데이트하지 못했습니다. {outcome.error}' if outcome.automatic else outcome.error)
    if outcome.action == 'login':
        return notice(*_login_notice(cli, outcome.result))
    if outcome.action == 'check':
        if outcome.result.failure_reason:
            return notice('warning', '새 버전을 확인하지 못했습니다. 인터넷 연결을 확인하고 다시 시도하세요.')
        current = status is not None and status.version and not status.update.available
        return notice('info', '최신 버전입니다.') if current else None
    if outcome.action == 'install':
        return notice('success', f'{outcome.result.version} 버전으로 업데이트했습니다.')
    if outcome.action == 'rollback':
        return notice('success', f'{outcome.result.version} 버전으로 되돌렸습니다.')
    return notice('success', {
        'setup': '설치했습니다.', 'managed': '이제 앱 관리형 CLI로 번역합니다.', 'system': '이제 시스템에 설치된 CLI로 번역합니다.',
        'remove': '앱 관리형 CLI를 제거했습니다. 로그인 정보는 그대로 남습니다.'}[outcome.action])


def _login_notice(cli: str, login) -> tuple[str, str]:
    if login.state == 'logged_in':
        return 'success', '로그인돼 있습니다. 실패·보류한 번역은 확인을 누르면 다시 시도합니다.'
    command = ' '.join((SUBSCRIPTION_CLIS[cli].executable, *SUBSCRIPTION_CLIS[cli].login_arguments))
    return {
        'cancelled': ('info', '로그인을 취소했습니다.'),
        'timeout': ('warning', '10분 안에 로그인이 끝나지 않아 멈췄습니다. 다시 시도하세요.'),
        'failed': ('error', f'로그인하지 못했습니다. 다시 시도하고, 계속 실패하면 터미널에서 ‘{command}’을 실행하세요.'),
        'finished': ('warning', '로그인을 마쳤지만 상태를 확인하지 못했습니다. 상태를 새로고침하세요.'),
        'unverified': ('warning', '지금 로그인돼 있는지 확인하지 못해 시작하지 않았습니다. 새로 시작하면 저장된 로그인이 지워질 수 있습니다. '
                                  f'상태를 새로고침하고, 계속되면 CLI를 업데이트하거나 터미널에서 ‘{command}’을 실행하세요.'),
        'missing_cli': ('error', 'CLI를 찾지 못했습니다. 상태를 새로고침하세요.'),
    }[login.outcome]


def _open_browser(url: str):
    if not QDesktopServices.openUrl(QUrl(url)):
        raise ValueError('브라우저를 열지 못했습니다. Windows 설정에서 기본 브라우저를 확인하세요.')


class CliForm:
    """번역 대화상자의 구독 CLI. 작업은 앱 수명의 CliControls가 돌리므로 창을 닫아도 이어진다."""

    def __init__(self, model):
        self.model, self.controls = model, model.owner.window.clis
        self.seen = {}  # 고른 CLI만 화면에 보이므로 무엇을 보았는지는 화면이 알려 준다.
        for cli in SUBSCRIPTION_CLIS:
            self.controls.start(cli, 'status')

    def data(self) -> list[TranslationCliData]:
        return [cli_data(self.controls, cli) for cli in SUBSCRIPTION_CLIS]

    def act(self, cli, command, enabled=None):
        if cli not in SUBSCRIPTION_CLIS:
            raise ValueError('지원하지 않는 구독 CLI입니다.')
        if command == 'cancel':
            self.controls.cancel(cli)
        elif command == 'seen':
            self.seen[cli] = self.controls.outcome(cli)
        elif command == 'auto-update':
            self.controls.clis.set_auto_update(cli, enabled)
        elif command == 'guide':
            _open_browser(SUBSCRIPTION_CLIS[cli].install_guide)
        elif command == 'open-login':
            if (task := self.controls.task(cli)) and task.login_url:
                _open_browser(task.login_url)
        elif command == 'refresh':
            status = self.controls.status(cli)
            self.controls.forget_outcome(cli)
            # 설치하지 않은 CLI의 최신 버전은 쓸 곳이 없다.
            self._start(cli, 'status' if status is None or status.source == 'missing' else 'check')
        elif command == 'remove':
            self.model.confirm(f'앱이 받은 {NAMES[cli]} CLI를 제거할까요?\n지금 버전과 이전 버전을 모두 지웁니다. 로그인 정보와 '
                               '시스템에 설치된 CLI는 그대로 둡니다.', lambda: self._start(cli, 'remove'),
                               title='앱 관리형 CLI 제거', destructive=True)
        elif command in STARTS:
            self._start(cli, command)
        else:
            raise ValueError('지원하지 않는 CLI 작업입니다.')

    def _start(self, cli, action):
        if not self.controls.start(cli, action):
            raise ValueError('진행 중인 CLI 작업이 끝난 뒤 다시 시도하세요.')

    def close(self):
        """보인 결과를 지운다. 보지 못한 결과와 닫은 뒤에 끝나는 작업의 결과는 다음에 열 때 보인다."""
        for cli, outcome in self.seen.items():
            if self.controls.outcome(cli) is outcome:
                self.controls.forget_outcome(cli)

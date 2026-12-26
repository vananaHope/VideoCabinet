"""구독 CLI 3종의 고정 정보, 실행 파일 찾기, 버전·로그인 상태 조회. 상태를 갖지 않는다."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Callable, Literal

LoginState = Literal['logged_in', 'logged_out', 'unknown']
SupportState = Literal['supported', 'outdated_unsupported', 'unknown']
Source = Literal['system', 'managed', 'missing']


def _read_codex_login(returncode: int, output: str) -> LoginState:
    # 앞에 WARNING 줄이 붙을 수 있어 줄 위치가 아니라 문구로 판정한다.
    if returncode == 0:
        return 'logged_in'
    return 'logged_out' if returncode == 1 and 'Not logged in' in output else 'unknown'


def _read_claude_login(returncode: int, output: str) -> LoginState:
    start = output.find('{')
    if start < 0:
        return 'unknown'
    try:
        status, _ = json.JSONDecoder().raw_decode(output, start)
    except ValueError:
        return 'unknown'
    logged_in = status.get('loggedIn') if isinstance(status, dict) else None
    if logged_in is True and returncode == 0:
        return 'logged_in'
    return 'logged_out' if logged_in is False else 'unknown'


def _read_antigravity_login(returncode: int, output: str) -> LoginState:
    # 1.5.28 미만은 login 하위 명령이 없어 exit 2로 끝난다. 그때는 알 수 없음이다.
    if returncode == 0:
        return 'logged_in'
    return 'logged_out' if returncode == 1 and 'not signed in' in output else 'unknown'


@dataclass(frozen=True)
class SubscriptionCli:
    id: str
    executable: str
    # 번역기가 넘기는 플래그를 모두 받는 첫 버전 (docs/internals/subtitles.md에 실측 근거).
    minimum_version: str
    login_status_arguments: tuple[str, ...]
    login_arguments: tuple[str, ...]
    read_login: Callable[[int, str], LoginState]
    install_guide: str
    update_command: str
    # 앱이 관리하는 사본이 스스로 갱신하지 않게 한다. 시스템 설치본에는 넣지 않는다.
    self_update_off: dict[str, str] = field(default_factory=dict)
    # 로그인 중 출력하는 주소를 열어도 로그인이 끝나는지. 아니면 코드를 CLI에 붙여 넣어야 한다.
    login_url_finishes: bool = True
    # 로그인이 없을 때 번역 호출이 오류로 끝나지 않고 로그인을 기다린다.
    waits_for_login: bool = False


SUBSCRIPTION_CLIS: dict[str, SubscriptionCli] = {cli.id: cli for cli in (
    SubscriptionCli('codex', 'codex', '0.129.0', ('login', 'status'), ('login',), _read_codex_login,
                    'https://developers.openai.com/codex/cli/', 'codex update'),
    SubscriptionCli('claude', 'claude', '2.1.259', ('auth', 'status'), ('auth', 'login'),
                    _read_claude_login,
                    'https://code.claude.com/docs/en/setup', 'claude update',
                    {'DISABLE_AUTOUPDATER': '1'}, login_url_finishes=False),
    SubscriptionCli('antigravity', 'agy', '1.5.23', ('login', '--status'), ('login',),
                    _read_antigravity_login,
                    'https://antigravity.google/docs/cli/install', 'agy update',
                    # 1.6.2 전에는 정확히 'true'만 인식한다.
                    {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}, waits_for_login=True),
)}
SHARED_BLOCKED_ENV_NAMES = frozenset((
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
))
ANTIGRAVITY_BLOCKED_ENV_NAMES = frozenset((
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AGY_ADC_AUTH",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_GEMINI_BASE_URL",
    "CLOUD_CODE_URL",
    "JETSKI_SERVICE_ENDPOINT_URL",
    "JETSKI_OAUTH_TOKEN",
))
ANTIGRAVITY_BLOCKED_ENV_PREFIXES = ("AGY_LLM_GATEWAY_",)

SOURCE_ORDER: dict[str, tuple[str, ...]] = {
    'auto': ('system', 'managed'),
    'managed': ('managed', 'system'),
    'system': ('system',),
}
_VERSION = re.compile(r'(?<![\d.])(\d{1,9})\.(\d{1,9})\.(\d{1,9})(?![\d])')


def cli_environment(cli: str, *, managed: bool = False) -> dict[str, str]:
    """구독 인증만 쓰도록 공급자별 API 키·ADC·게이트웨이 환경변수를 뺀 자식 환경."""
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    blocked_names = (SHARED_BLOCKED_ENV_NAMES | ANTIGRAVITY_BLOCKED_ENV_NAMES
                     if cli == "antigravity" else SHARED_BLOCKED_ENV_NAMES)
    blocked_prefixes = ANTIGRAVITY_BLOCKED_ENV_PREFIXES if cli == "antigravity" else ()
    for name in list(environment):
        upper = name.upper()
        if upper in blocked_names or (blocked_prefixes and upper.startswith(blocked_prefixes)):
            environment.pop(name, None)
    if managed:
        environment.update(SUBSCRIPTION_CLIS[cli].self_update_off)
    return environment


@dataclass(frozen=True)
class ResolvedCli:
    cli: str
    source: Source
    path: Path | None


def resolve_cli(cli: str, mode: str, managed_path: Callable[[str], Path | None]) -> ResolvedCli:
    """mode 순서대로 시스템 PATH와 앱 관리형 사본을 찾는다. managed_path는 ManagedClis.executable."""
    for source in SOURCE_ORDER[mode]:
        if source == 'system':
            found = shutil.which(SUBSCRIPTION_CLIS[cli].executable)
            if found:
                return ResolvedCli(cli, 'system', Path(found))
        else:
            path = managed_path(cli)
            if path is not None:
                return ResolvedCli(cli, 'managed', path)
    return ResolvedCli(cli, 'missing', None)


def version_key(text: str) -> tuple[int, int, int]:
    match = re.fullmatch(r'(\d{1,9})\.(\d{1,9})\.(\d{1,9})', text) if isinstance(text, str) else None
    if match is None:
        raise ValueError('invalid version')
    return tuple(int(part) for part in match.groups())


def support_state(cli: str, version: str | None) -> SupportState:
    try:
        installed = version_key(version)
    except ValueError:
        return 'unknown'
    return 'outdated_unsupported' if installed < version_key(SUBSCRIPTION_CLIS[cli].minimum_version) else 'supported'


def detect_version(resolved: ResolvedCli, timeout: float = 10) -> str | None:
    result = _probe(resolved, ('--version',), timeout)
    if result is None or result[0] != 0:
        return None
    match = _VERSION.search(result[1])
    return '.'.join(str(int(part)) for part in match.groups()) if match else None


def detect_login(resolved: ResolvedCli, timeout: float = 10) -> LoginState:
    cli = SUBSCRIPTION_CLIS[resolved.cli]
    result = _probe(resolved, cli.login_status_arguments, timeout)
    if result is None:
        return 'unknown'
    returncode, output, error = result
    return cli.read_login(returncode, output + "\n" + error)


def _probe(resolved: ResolvedCli, arguments: tuple[str, ...], timeout: float) -> tuple[int, str, str] | None:
    """짧은 비대화형 조회. 실행 실패·시간 초과는 None이다. Windows에서는 끝나면 프로세스 트리를 남기지 않는다."""
    if resolved.path is None:
        return None
    job, process = None, None
    try:
        flags = 0
        if sys.platform == "win32":
            from .windows_job import WindowsJob
            job = WindowsJob()
            flags = subprocess.CREATE_NO_WINDOW | 0x4
        process = subprocess.Popen((str(resolved.path), *arguments), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   encoding="utf-8", errors="replace",
                                   env=cli_environment(resolved.cli, managed=resolved.source == 'managed'),
                                   creationflags=flags)
        if job:
            job.attach_and_resume(process.pid)
        output, error = process.communicate(timeout=timeout)
        return process.returncode, output, error
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return None
    finally:
        # Job을 닫으면 손자까지 함께 끝난다.
        if job:
            job.close()
        if process:
            if process.poll() is None:
                process.kill()
            process.communicate()
            process.stdout.close()
            process.stderr.close()

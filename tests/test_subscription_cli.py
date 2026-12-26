"""구독 CLI 찾기·버전·로그인 조회. 실제 CLI 대신 임시 PATH의 가짜 실행 파일을 쓴다."""
import json
from pathlib import Path
import sys
import time

import pytest

from my_video_manager.subscription_cli import (
    SUBSCRIPTION_CLIS, ResolvedCli, cli_environment, detect_login, detect_version, resolve_cli,
    support_state, version_key,
)

CLIS = tuple(SUBSCRIPTION_CLIS)
VERSION_OUTPUT = {
    'codex': 'codex-cli {}',
    'claude': '{} (Claude Code)',
    'antigravity': '{}',
}


def make_fake(directory: Path, name: str, *, stdout='', stderr='', code=0, sleep=0.0, record=None) -> Path:
    """sys.executable로 stub을 실행하는 런처. Linux는 실행 스크립트, Windows는 .cmd다."""
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / f'{name}-stub.py'
    stub.write_text(
        'import json, os, sys, time\n'
        f'record = {str(record) if record else None!r}\n'
        'if record:\n'
        '    open(record, "w", encoding="utf-8").write(json.dumps({"args": sys.argv[1:], "env": dict(os.environ)}))\n'
        f'time.sleep({sleep!r})\n'
        f'sys.stdout.write({stdout!r})\n'
        f'sys.stderr.write({stderr!r})\n'
        f'sys.exit({code!r})\n', encoding='utf-8')
    return make_launcher(directory, name, stub)


def make_launcher(directory: Path, name: str, stub: Path) -> Path:
    if sys.platform == 'win32':
        launcher = directory / f'{name}.cmd'
        launcher.write_text(f'@"{sys.executable}" "{stub}" %*\r\n', encoding='utf-8')
    else:
        launcher = directory / name
        # exec로 바꿔 끼워 손자 프로세스가 남지 않게 한다.
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n', encoding='utf-8')
        launcher.chmod(0o755)
    return launcher


@pytest.fixture
def path_dir(tmp_path, monkeypatch):
    directory = tmp_path / 'bin'
    directory.mkdir()
    monkeypatch.setenv('PATH', str(directory))
    return directory


def resolved(cli, launcher, source='system'):
    return ResolvedCli(cli, source, launcher)


@pytest.mark.parametrize('cli', CLIS)
def test_auto_prefers_path_and_falls_back_to_managed(cli, path_dir, tmp_path):
    managed = tmp_path / 'managed' / f'{cli}.exe'
    system = make_fake(path_dir, SUBSCRIPTION_CLIS[cli].executable)
    found = resolve_cli(cli, 'auto', lambda _: managed)
    assert (found.source, found.path) == ('system', system)
    system.unlink()
    found = resolve_cli(cli, 'auto', lambda _: managed)
    assert (found.source, found.path) == ('managed', managed)
    assert resolve_cli(cli, 'auto', lambda _: None) == ResolvedCli(cli, 'missing', None)


@pytest.mark.parametrize('cli', CLIS)
def test_managed_and_system_modes(cli, path_dir, tmp_path):
    managed = tmp_path / 'managed' / f'{cli}.exe'
    system = make_fake(path_dir, SUBSCRIPTION_CLIS[cli].executable)
    assert resolve_cli(cli, 'managed', lambda _: managed).source == 'managed'
    assert resolve_cli(cli, 'managed', lambda _: None) == ResolvedCli(cli, 'system', system)
    assert resolve_cli(cli, 'system', lambda _: managed) == ResolvedCli(cli, 'system', system)
    system.unlink()
    assert resolve_cli(cli, 'system', lambda _: managed).source == 'missing'


def test_resolver_asks_for_the_cli_being_resolved(path_dir):
    asked = []
    resolve_cli('antigravity', 'managed', lambda cli: asked.append(cli))
    assert asked == ['antigravity']


@pytest.mark.parametrize('cli', CLIS)
def test_version_detection_and_minimum_support(cli, path_dir):
    minimum = SUBSCRIPTION_CLIS[cli].minimum_version
    major, minor, patch = version_key(minimum)
    below = f'{major}.{minor}.{patch - 1}' if patch else f'{major}.{minor - 1}.999'
    above = f'{major}.{minor + 1}.0'
    for version, expected in ((below, 'outdated_unsupported'), (minimum, 'supported'), (above, 'supported')):
        launcher = make_fake(path_dir, cli, stdout=VERSION_OUTPUT[cli].format(version) + '\n')
        found = detect_version(resolved(cli, launcher))
        assert found == version
        assert support_state(cli, found) == expected


@pytest.mark.parametrize('stdout, code', [('no version here\n', 0), ('codex-cli 0.180.0\n', 3)])
def test_unreadable_or_failed_version_is_unknown(path_dir, stdout, code):
    launcher = make_fake(path_dir, 'codex', stdout=stdout, code=code)
    assert detect_version(resolved('codex', launcher)) is None
    assert support_state('codex', None) == 'unknown'


def test_version_order_is_numeric():
    assert version_key('0.99.0') < version_key('0.129.0') < version_key('0.180.0')
    assert support_state('codex', '0.99.0') == 'outdated_unsupported'
    assert support_state('codex', 'not-a-version') == 'unknown'


@pytest.mark.parametrize('cli, stdout, stderr, code, expected', [
    ('codex', 'Logged in using ChatGPT\n', '', 0, 'logged_in'),
    ('codex', '', 'WARNING: proceeding\nNot logged in\n', 1, 'logged_out'),
    ('codex', '', 'boom\n', 1, 'unknown'),
    ('claude', json.dumps({'loggedIn': True, 'authMethod': 'claude.ai'}, indent=2), '', 0, 'logged_in'),
    ('claude', json.dumps({'loggedIn': False}), '', 1, 'logged_out'),
    ('claude', 'not json', '', 1, 'unknown'),
    ('antigravity', 'Signed in as someone\n', '', 0, 'logged_in'),
    ('antigravity', '', 'Error: not signed in; run agy login\n', 1, 'logged_out'),
    ('antigravity', '', "error: unexpected argument 'login' found\n", 2, 'unknown'),
])
def test_login_detection(path_dir, cli, stdout, stderr, code, expected, tmp_path):
    record = tmp_path / 'record.json'
    launcher = make_fake(path_dir, cli, stdout=stdout, stderr=stderr, code=code, record=record)
    assert detect_login(resolved(cli, launcher)) == expected
    assert tuple(json.loads(record.read_text(encoding='utf-8'))['args']) == SUBSCRIPTION_CLIS[cli].login_status_arguments


def test_missing_or_broken_executable_is_unknown(tmp_path):
    missing = ResolvedCli('codex', 'system', tmp_path / 'nothing-here')
    assert detect_version(missing) is None
    assert detect_login(missing) == 'unknown'
    assert detect_login(ResolvedCli('codex', 'missing', None)) == 'unknown'


def test_probe_timeout_returns_unknown_and_stops_the_process(path_dir, tmp_path):
    record = tmp_path / 'record.json'
    launcher = make_fake(path_dir, 'codex', stdout='codex-cli 0.180.0', sleep=60, record=record)
    started = time.monotonic()
    assert detect_version(resolved('codex', launcher), timeout=1) is None
    assert time.monotonic() - started < 10
    assert record.exists()  # 실제로 실행된 뒤 시간 초과로 끝났다.


@pytest.mark.parametrize('cli', CLIS)
def test_managed_copy_runs_with_self_update_off_and_without_api_keys(cli, path_dir, tmp_path, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'x')
    monkeypatch.setenv('GEMINI_API_KEY', 'x')
    monkeypatch.setenv('AGY_LLM_GATEWAY_URL', 'x')
    monkeypatch.delenv('DISABLE_AUTOUPDATER', raising=False)
    monkeypatch.delenv('AGY_CLI_DISABLE_AUTO_UPDATE', raising=False)
    record = tmp_path / 'record.json'
    launcher = make_fake(path_dir, cli, stdout='1.0.0', record=record)
    for source, expected in (('managed', SUBSCRIPTION_CLIS[cli].self_update_off), ('system', {})):
        detect_version(resolved(cli, launcher, source))
        env = {k.upper(): v for k, v in json.loads(record.read_text(encoding='utf-8'))['env'].items()}
        assert 'OPENAI_API_KEY' not in env and env['PYTHONIOENCODING'] == 'utf-8'
        assert ('GEMINI_API_KEY' in env) == (cli != 'antigravity')
        assert ('AGY_LLM_GATEWAY_URL' in env) == (cli != 'antigravity')
        for name in ('DISABLE_AUTOUPDATER', 'AGY_CLI_DISABLE_AUTO_UPDATE'):
            assert env.get(name) == expected.get(name)


def test_self_update_off_values_match_each_cli():
    assert cli_environment('claude', managed=True)['DISABLE_AUTOUPDATER'] == '1'
    assert cli_environment('antigravity', managed=True)['AGY_CLI_DISABLE_AUTO_UPDATE'] == 'true'

"""실행·설정 공개 API로 모델 인자, 이어받기, 줄별 출처를 검증한다."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event
import time
from types import SimpleNamespace
import unicodedata
from urllib.parse import urlunsplit

from wait_helpers import CHILD_READY_TIMEOUT

import pytest

from my_video_manager.app_logging import file_log_handler
from my_video_manager.core import AppCore
from my_video_manager.opencode_go import HTTPResponse, OpenCodeGoTranslator
from my_video_manager.secret_store import Secret, SecretStore, SecretStoreError
from my_video_manager.translation import TranslationError, TranslationCancelled
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation_cli import classify_cli_failure, SubscriptionCLITranslator
from my_video_manager.translation_models import MODEL_CHOICES
from test_translation import Media, Transcriber, Translator, source, finish
from test_translation_cli import fake_cli
from antigravity_failure_cases import (
    OBSERVED, observed_case_from_log, parse_failure_log,
    ACCOUNT_CREDITS, ACCOUNT_REJECTION, ACCOUNT_REJECTION_STDERR, ACCOUNT_TEMPORARY, CAPACITY_503, CREDITS_403,
    CREDITS_503, CREDITS_EXHAUSTED, EXECUTOR_MODEL_ERROR, INVALID_MODEL_COLON, INVALID_MODEL_PERIOD,
    MODEL_RESOURCE_EXHAUSTED, MODEL_UNSUPPORTED, UNSUPPORTED_PREVIEW_DEFAULT,
)
from test_opencode_go import server, LocalTransport, completion, LINES


class HTTP:
    def __init__(self):
        self.requests = []
        self.status = 200
        self.waiting, self.release = Event(), Event()
        self.delay = False

    def request(self, method, url, **kwargs):
        payload = json.loads(kwargs['body']) if kwargs['body'] else None
        self.requests.append((method, url, kwargs['headers'], payload))
        if self.delay:
            self.waiting.set()
            assert kwargs['cancellation'].wait(5)
            raise TranslationCancelled
        if self.status != 200:
            return HTTPResponse(self.status, {'Retry-After': '120'}, b'{"error":"quota_exceeded"}')
        if method == 'GET':
            return HTTPResponse(200, {}, b'{"data":[{"id":"custom-model"}]}')
        if payload.get('max_tokens') == 16:
            return HTTPResponse(200, {}, json.dumps(completion()).encode())
        prompt = payload['messages'][0]['content']
        targets = json.JSONDecoder().raw_decode(prompt.split('SUBTITLE_DATA_JSON:\n')[1])[0]['targets']
        return HTTPResponse(200, {}, json.dumps(completion(json.dumps({'lines': [
            {'id': line['id'], 'text': 'Go ' + line['text']} for line in targets]}))).encode())


@pytest.fixture
def connected(tmp_path):
    return _connected_at(tmp_path)


def _connected_at(tmp_path):
    http, cli, store = HTTP(), Translator(), SecretStore(tmp_path / 'data')
    clock = [datetime(2026, 10, 15, tzinfo=timezone.utc)]
    def reopen(adapter=cli):
        return AppCore(media=Media(), clock=lambda: clock[0], database=tmp_path / 'data/library.sqlite3',
                       transcriber=Transcriber(), translator=adapter, translation_batch_size=2,
                       translation_secret_store=store, translation_transport=http)
    core = reopen()
    for i in range(2):
        path = tmp_path / f'{i}.mkv'
        path.write_bytes(str(i).encode())
        core.add_file(path)
    return core, http, cli, store, clock, reopen


@pytest.mark.usefixtures('portable_dpapi')
def test_model_policy_passes_contract_expiry_as_iso_date(connected):
    # #232: 만료일은 표시용 문자열이 아니라 ISO 날짜로 넘기고 모양은 화면이 만든다.
    core, clock = connected[0], connected[4]
    def deepseek():
        go = next(p for p in core.translation_settings()['providers'] if p['id'] == 'opencode_go')
        return next(m for m in go['models'] if m['id'] == 'deepseek-v4.1-flash')
    model = deepseek()
    assert model['valid_until'] == '2026-10-31' and '2026' not in model['policy']
    assert model['policy'] == '학습 미사용 · 보존 0일' and model['policy_warning'] == '' and not model['expired_warning']
    clock[0] = datetime(2026, 11, 1, tzinfo=timezone.utc)
    model = deepseek()
    assert model['valid_until'] == '2026-10-31' and model['expired_warning'] and model['warning']
    assert model['policy_warning'].startswith('주의:')
    glm = next(m for p in core.translation_settings()['providers'] if p['id'] == 'opencode_go'
               for m in p['models'] if m['id'] == 'glm-5.3')
    assert glm['valid_until'] is None


def save(core, identifier='codex', model=None, effort=None, *, fallback=True, key_action='keep', key=''):
    selections = core.translation_settings()['selections']
    selected = next(s for s in selections if s['provider'] == identifier)
    if model is not None:
        selected['model'] = model
    if effort is not None:
        selected['effort'] = effort
    return core.save_translation_settings(identifier, selections, fallback, key_action=key_action, key=key)


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('identifier,default', [
    ('codex', 'gpt-5.6-terra'), ('claude', 'claude-sonnet-5-5'), ('antigravity', 'gemini-4-neon-high'),
])
@pytest.mark.parametrize('model,effort', [(None, ''), ('my-custom-model', 'max'), ('', ''), ('', 'low')])
def test_actual_cli_arguments_for_unset_explicit_and_cli_default(connected, tmp_path, identifier, default, model, effort):
    _, _, _, _, _, reopen = connected
    capture = tmp_path / 'arguments.json'
    script = '''
import json, sys
from pathlib import Path
args = sys.argv[1:]
Path(CAPTURE).write_text(json.dumps(args))
raw_stdin = sys.stdin.read()
prompt = json.loads(raw_stdin.splitlines()[0])['message']['content'] if '--input-format' in args else raw_stdin
data = json.loads(prompt.split('SUBTITLE_DATA_JSON:\\n')[1])
result = {'lines': [{'id': row['id'], 'text': '번역'} for row in data['targets']]}
if '--output-last-message' in args:
    Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(result), encoding='utf-8')
elif '--input-format' in args:
    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': result}}))
else:
    print(json.dumps({'structured_output': result}))
'''.replace('CAPTURE', repr(str(capture)))
    # xdist 부하에서 저우선순위 자식의 시작을 기다린다. 시간 초과 계약은 timeout=0.2로 따로 검증한다.
    adapter = fake_cli(tmp_path, script, cli=identifier, timeout=CHILD_READY_TIMEOUT)
    core = reopen(adapter)
    if model is None:
        core.set_translation_cli(identifier)
    else:
        save(core, identifier, model, effort)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'queued'
    args = json.loads(capture.read_text())
    flag = '-m' if identifier == 'codex' else '--model'
    if model == '':
        assert flag not in args
    else:
        assert args[args.index(flag) + 1] == (default if model is None else model)
    if identifier == 'codex':
        assert (f'model_reasoning_effort={effort}' in args) == bool(effort)
        assert '--ignore-user-config' in args
    else:
        assert ('--effort' in args) == bool(effort)
        if effort:
            assert args[args.index('--effort') + 1] == effort
        if identifier == 'antigravity':
            assert '--input-format' in args and '--settings' in args and '--sandbox' in args


@pytest.mark.usefixtures('portable_dpapi')
def test_antigravity_suffixed_model_clears_conflicting_effort_on_save(connected):
    core = connected[0]
    notice = save(core, 'antigravity', 'gemini-4-neon-high', 'low')
    assert '기본' in notice
    selected = next(s for s in core.translation_settings()['selections'] if s['provider'] == 'antigravity')
    assert selected['model'] == 'gemini-4-neon-high' and selected['effort'] == ''
    notice = save(core, 'antigravity', 'gemini-3.8-flash-high', 'medium')
    assert '기본' in notice
    selected = next(s for s in core.translation_settings()['selections'] if s['provider'] == 'antigravity')
    assert selected['model'] == 'gemini-3.8-flash-high' and selected['effort'] == ''


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('identifier,message', [
    ('codex', 'The model does not exist'),
    ('codex', 'Unsupported model custom'),
    ('codex', 'Invalid value for --effort'),
    ('codex', 'reasoning_effort is not supported'),
    ('antigravity', '--model gemini-4-neon-high conflicts with --effort=low'),
    ('antigravity', 'model nonexistent-model is not recognized'),
    ('antigravity', 'model unavailable-503 is not recognized as a known model or custom model in settings'),
    ('antigravity', 'UNAVAILABLE: model foo-503 is not supported'),
])
def test_cli_configuration_error_is_failed_not_held(connected, tmp_path, identifier, message):
    *_, reopen = connected
    # 시간 초과 대신 실제 구성 오류 응답을 판정하도록 xdist 자식 시작에 30초를 허용한다.
    adapter = fake_cli(tmp_path, f'import sys\nprint({message!r}, file=sys.stderr)\nsys.exit(1)',
                       cli=identifier, timeout=CHILD_READY_TIMEOUT)
    core = reopen(adapter)
    save(core, identifier, key_action='replace', key='test-key')
    source(core, core.videos()[0].id)
    result = core.process_next_translation()
    assert result.state == 'failed' and result.retry_at is None
    assert '모델을 쓸 수 없음' in result.error
    assert message in result.error_detail
    assert not connected[1].requests
    assert not result.notice


def _antigravity_error_cli(tmp_path, error, stderr='', code=1):
    script = (f'import json, sys\nprint(json.dumps({{"event": "result", "result": {{"status": "ERROR", "error": {error!r}}}}}))\n'
              f'print({stderr!r}, file=sys.stderr, end="")\nsys.exit({code})')
    return fake_cli(tmp_path, script, cli='antigravity', timeout=CHILD_READY_TIMEOUT)


# agy 1.5.24 실측 stderr(종료 코드 3). 기본(CLI 기본값) 모델은 --model을 생략한다.
EXECUTOR_STDERR = (f'error: {EXECUTOR_MODEL_ERROR}\nAGY_ERROR: {{"short_error":"{EXECUTOR_MODEL_ERROR}",'
                   '"status":"UNKNOWN","error_code":2,"code_kind":"grpc","retryable":false}\n')
NEON = 'gemini-4-neon-high'
# (진단, 저장 모델, 이어받기, 기대 상태, Go 요청 수, 재시도 시각 있음, stderr, 종료 코드, antigravity CLI 대기 행 수)
ANTIGRAVITY_QUEUE_CASES = [
    (CAPACITY_503, NEON, True, 'queued', 1, False, '', 1, 0),
    (CAPACITY_503, NEON, False, 'failed', 0, False, '', 1, 0),
    ({'code': 503, 'status': 'UNAVAILABLE', 'message': 'The model is overloaded.'}, NEON, True, 'queued', 1, False, '', 1, 0),
    (ACCOUNT_TEMPORARY, NEON, True, 'queued', 1, False, '', 1, 0),
    (ACCOUNT_TEMPORARY, NEON, False, 'failed', 0, False, '', 1, 0),
    ('UNAVAILABLE (code 503): No capacity available for model invalid-model', 'invalid-model', True, 'queued', 1, False, '', 1, 0),
    ('UNAVAILABLE (code 503): No capacity available for models/custom-code:429', 'custom-code:429', False, 'failed', 0, False, '', 1, 0),
    (CREDITS_EXHAUSTED, NEON, True, 'queued', 1, False, '', 1, 1),
    (CREDITS_EXHAUSTED, NEON, False, 'held', 0, True, '', 1, 1),
    (ACCOUNT_CREDITS, NEON, True, 'queued', 1, False, '', 1, 1),
    (ACCOUNT_CREDITS, NEON, False, 'held', 0, True, '', 1, 1),
    (MODEL_RESOURCE_EXHAUSTED, NEON, False, 'held', 0, True, '', 1, 1),
    (MODEL_UNSUPPORTED, NEON, True, 'failed', 0, False, '', 1, 0),
    ('UNAVAILABLE (code 503): model foo is not supported', 'foo', True, 'failed', 0, False, '', 1, 0),
    (ACCOUNT_REJECTION, NEON, True, 'failed', 0, False, '', 1, 0),
    ('unavailable model code:503', 'code:503', True, 'failed', 0, False, '', 1, 0),
    (EXECUTOR_MODEL_ERROR, '', True, 'failed', 0, False, EXECUTOR_STDERR, 3, 0),
    # 교차 검토 3b36b5a Major 1: 계정 거부에 구조화 stderr(retryable:false)나 'Do not retry.'가 붙어도 구성 오류다.
    (ACCOUNT_REJECTION, NEON, True, 'failed', 0, False, ACCOUNT_REJECTION_STDERR + '\n', 3, 0),
    (ACCOUNT_REJECTION + ' Do not retry.', NEON, True, 'failed', 0, False, '', 1, 0),
    # Major 2: 크레딧 잔액 부족은 503·403 상태가 있어도 한도(CLI 대기 행을 남긴다).
    (CREDITS_503, NEON, True, 'queued', 1, False, '', 1, 1),
    (CREDITS_503, NEON, False, 'held', 0, True, '', 1, 1),
    (CREDITS_403, NEON, True, 'queued', 1, False, '', 1, 1),
    (CREDITS_403, NEON, False, 'held', 0, True, '', 1, 1),
    # Major 3: 이름 뒤 문장부호, 기본(CLI 기본값) 모델 이름 속 조각은 용량 부족 그대로 이어받는다. 같은 이름의 명시적 거부는 실패.
    (INVALID_MODEL_PERIOD, 'invalid-model', True, 'queued', 1, False, '', 1, 0),
    (INVALID_MODEL_COLON, 'invalid-model', True, 'queued', 1, False, '', 1, 0),
    (UNSUPPORTED_PREVIEW_DEFAULT, '', True, 'queued', 1, False, '', 1, 0),
    ('model invalid-model is not supported.', 'invalid-model', True, 'failed', 0, False, '', 1, 0),
    ('model unsupported-preview is not recognized as a known model or custom model in settings', '', True, 'failed', 0, False, '', 1, 0),
]


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('error,model,fallback,state,go_requests,retry,stderr,code,backoff', ANTIGRAVITY_QUEUE_CASES,
                         ids=[f'{i:02d}' for i in range(len(ANTIGRAVITY_QUEUE_CASES))])
def test_antigravity_failure_queue_outcomes(connected, tmp_path, error, model, fallback, state, go_requests, retry,
                                            stderr, code, backoff, caplog, cli_environment):
    caplog.set_level(logging.INFO)
    *_, reopen = connected
    core = reopen(_antigravity_error_cli(tmp_path, error, stderr, code))
    save(core, 'antigravity', model, '', fallback=fallback, key_action='replace', key='test-key')
    source(core, core.videos()[0].id)
    result = core.process_next_translation()
    assert result.state == state
    assert len(connected[1].requests) == go_requests
    assert (result.retry_at is not None) == retry
    # 이어받기를 켰는데도 실패로 끝나는 것은 구성 오류뿐이다.
    assert ('모델을 쓸 수 없음' in (result.error or '')) == (state == 'failed' and fallback)
    if go_requests:
        assert result.completed_lines == 2 and 'OpenCode Go로 이어서 번역' in result.notice
    with sqlite3.connect(tmp_path / 'data/library.sqlite3') as db:
        rows = db.execute("SELECT COUNT(*) FROM translation_cli_backoff WHERE cli='antigravity'").fetchone()[0]
    assert rows == backoff
    record, = failure_records(caplog)
    assert record['cli'] == 'antigravity'
    assert record['model'] == model
    assert record['status'] == 'ERROR' and record['exit_code'] == code
    if isinstance(error, dict):
        assert json.loads(record['error']) == error
    else:
        assert record['error'] == (error.replace('unsupported-preview', 'unsupported-[가림]') if not model else error)
    assert classify_cli_failure(record['classification_input'], cli='antigravity', model=model) == record['classification']
    assert record['classification'] == ('usage_limit' if backoff else
                                        'configuration' if fallback and not go_requests else 'other')
    assert record['fallback'] is (fallback and state != 'failed')
    assert len(record['stderr']) == len(stderr.splitlines())
    if stderr:
        plain, structured = record['stderr']
        assert plain == stderr.splitlines()[0]
        assert json.loads(structured.removeprefix('AGY_ERROR: ')) == json.loads(
            stderr.splitlines()[1].removeprefix('AGY_ERROR: '))


def failure_records(caplog):
    prefix = 'subscription_cli_failure '
    return [json.loads(record.getMessage()[len(prefix):]) for record in caplog.records
            if record.levelno == logging.INFO and record.getMessage().startswith(prefix)]


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('cli,status', [('codex', 'turn.failed'), ('claude', 'error'), ('antigravity', 'ERROR')])
def test_cli_failure_log_is_bounded_and_private(connected, tmp_path, cli_environment, monkeypatch, caplog, cli, status):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv('VC_DIAG_TEST', 'private-environment-value')
    monkeypatch.setattr(Transcriber, 'result', TranscriberResult(
        'en', (TranscriptSegment(0, 1, 'private-subtitle'),), model='large-v3'))
    long_error = 'quota exceeded ' * 150
    output = {'lines': [{'text': 'private-translation'}]}
    envelope = {
        'codex': {'type': 'turn.failed', 'error': {'message': long_error}},
        'claude': {'type': 'result', 'subtype': 'error', 'is_error': True, 'result': long_error,
                   'structured_output': output},
        'antigravity': {'event': 'result', 'result': {'status': 'ERROR', 'error': long_error,
                                                      'structured_output': output}},
    }[cli]
    marker = 'private'
    script = f"""import json, os, sys
prompt = sys.stdin.read()
print(json.dumps({envelope!r}))
print({long_error!r}, file=sys.stderr)
print('Authorization: Bearer {marker}-bearer', file=sys.stderr)
print('Cookie: session={marker}-cookie', file=sys.stderr)
print('sk-{marker}-api-key', file=sys.stderr)
print('credentials: C:/elsewhere/private-path.json', file=sys.stderr)
print('error:', os.environ['VC_DIAG_TEST'], file=sys.stderr)
print('error: private-subtitle', file=sys.stderr)
print(prompt, file=sys.stderr)
sys.exit(2)
"""
    core = connected[-1](fake_cli(tmp_path, script, cli=cli))
    save(core, cli, 'my-custom-model', fallback=False)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'held'
    record, = failure_records(caplog)
    assert classify_cli_failure(record.pop('classification_input'), cli=cli) == 'usage_limit'
    assert record.pop('input_classifications') == {'antigravity': 'usage_limit', 'shared': 'usage_limit'}
    assert record == dict(cli=cli, status=status, model='my-custom-model', exit_code=2,
                          error=long_error[:1024], stderr=[long_error[:1024]] + ['[가림]'] * 4
                          + ['error: [가림]', 'error: [가림]', '[가림]'],
                          classification='usage_limit', fallback=False)
    assert 'private-' not in caplog.text and 'Translate subtitle data' not in caplog.text


def test_antigravity_last_envelope_and_structured_stderr_are_safe(connected, tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("VC_DIAG_SHORT_SECRET", "qZ9")
    caplog.set_level(logging.INFO)
    result = {'status': 'ERROR', 'error': 'model unsupported', 'structured_output': {
        'lines': [{'text': 'private-translation'}]}}
    diagnostic = {'status': 'INVALID_ARGUMENT', 'short_error': 'error: private-translation',
                  'cookie': 'private-cookie', 'code': 400, 'message': ' '.join(('Bearer', 'private-token'))}
    script = f"""import json, sys
print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'error': 'private-old'}}}}))
print(json.dumps({{'event': 'result', 'result': {result!r}}}))
print('AGY_ERROR: ' + json.dumps({diagnostic!r}), file=sys.stderr)
print('error: qZ9', file=sys.stderr)
"""
    core = connected[-1](fake_cli(tmp_path, script, cli='antigravity'))
    save(core, 'antigravity', NEON)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'failed'
    record, = failure_records(caplog)
    assert record['exit_code'] == 0 and record['status'] == 'ERROR'
    assert record['error'] == 'model unsupported' and record['classification'] == 'configuration'
    line, secret = record['stderr']
    assert secret == 'error: [가림]'
    assert line.startswith('AGY_ERROR: ')
    assert json.loads(line.removeprefix('AGY_ERROR: ')) == {
        'status': 'INVALID_ARGUMENT', 'short_error': 'error: [가림]', 'code': 400, 'message': '[가림]'}
    assert 'private-' not in caplog.text


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('identifier', ['codex', 'claude', 'antigravity'])
@pytest.mark.parametrize('kind,attempts', [('usage_limit', 1), ('other', 1), ('format', 3)])
def test_fallback_only_remaining_lines_persists_route_and_provenance(connected, identifier, kind, attempts, caplog):
    caplog.set_level(logging.INFO)
    core, http, cli, store, _, reopen = connected
    store.save('fake-key-1234')
    core.set_translation_cli(identifier)
    video = core.videos()[0]
    transcript = source(core, video.id)
    assert core.process_next_translation().completed_lines == 2
    cli.error = TranslationError(kind, '실패')
    result = core.process_next_translation()
    assert result.completed_lines == 4
    reason = {'usage_limit': '사용량 한도', 'other': 'CLI 오류', 'format': '형식 오류 재시도 소진'}[kind]
    assert reason in result.notice and 'OpenCode Go로 이어서 번역' in result.notice
    assert reason in core.subtitle_queue_items()[0].error
    assert len(cli.calls) == 1 + attempts
    core = reopen()
    result = core.process_next_translation()
    assert result.state == 'completed'
    assert reason in result.notice
    assert reason in core.subtitle_queue_items()[0].error
    assert len(cli.calls) == 1 + attempts
    assert {h['x-opencode-session'] for _, _, h, _ in http.requests} == {http.requests[0][2]['x-opencode-session']}
    assert len(http.requests) == 2
    assert [record['fallback'] for record in failure_records(caplog)] == [False] * (attempts - 1) + [True]
    providers = core.translation_line_providers(video.id)
    assert [providers[line.id] for line in transcript.lines] == [identifier] * 2 + ['opencode_go'] * 3
    assert [line.text.startswith('Go ') for line in core.translation(video.id).lines] == [False] * 2 + [True] * 3


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('registered,enabled', [(False, True), (True, False)])
def test_fallback_requires_key_and_enabled(connected, registered, enabled):
    core, http, cli, store, _, _ = connected
    if registered:
        store.save('key')
    save(core, fallback=enabled)
    source(core, core.videos()[0].id)
    cli.error = TranslationError('usage_limit', '한도')
    assert core.process_next_translation().state == 'held'
    assert not http.requests


@pytest.mark.usefixtures('portable_dpapi')
def test_go_primary_all_batches_distinct_job_session_and_no_unknown_effort(connected):
    core, http, cli, _, _, _ = connected
    notice = save(core, 'opencode_go', 'custom-model', 'high', key_action='replace', key='test-key-1234')
    assert '기본' in notice
    for video in core.videos():
        source(core, video.id)
    finish(core)
    assert not cli.calls and len(http.requests) == 6
    sessions = [h['x-opencode-session'] for _, _, h, _ in http.requests]
    assert sessions[0] == sessions[1] == sessions[2]
    assert sessions[3] == sessions[4] == sessions[5] != sessions[0]
    assert all(p['model'] == 'custom-model' and 'reasoning_effort' not in p for _, _, _, p in http.requests)


@pytest.mark.usefixtures('portable_dpapi')
def test_fallback_go_limit_honors_server_retry_time_and_resumes_go(connected):
    core, http, cli, store, clock, _ = connected
    store.save('key')
    source(core, core.videos()[0].id)
    cli.error = TranslationError('usage_limit', '한도')
    http.status = 429
    result = core.process_next_translation()
    assert result.state == 'held' and result.retry_at == clock[0] + timedelta(seconds=120)
    assert not core.translation_ready()
    clock[0] += timedelta(seconds=121)
    http.status = 200
    finish(core)
    assert len(cli.calls) == 1


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('during_go', [False, True])
def test_user_cancel_never_falls_back_and_cleans_processing(connected, during_go):
    core, http, cli, store, _, reopen = connected
    store.save('key')
    started = Event()
    class CancelCLI:
        def translate(self, *args, cancellation, **kwargs):
            started.set()
            assert cancellation.wait(5)
            raise TranslationCancelled
    if during_go:
        save(core, 'opencode_go')
        http.delay = True
        started = http.waiting
    else:
        core = reopen(CancelCLI())
    source(core, core.videos()[0].id)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(core.process_next_translation)
        assert started.wait(5)
        core.stop_translation_processing()
        assert future.result(2).completed_lines == 0
    assert len(http.requests) == int(during_go)
    assert core.translation_queue()[0].state == 'queued'


@pytest.mark.usefixtures('portable_dpapi')
def test_model_key_edit_validation_persistence_and_no_secret_in_snapshot(connected):
    core, _, _, store, _, reopen = connected
    assert save(core, 'codex', 'custom-codex', 'max', key_action='replace', key='secret-1234') == ''
    save(core, 'claude', 'custom-claude', 'high')
    core = reopen()
    state = core.translation_settings()
    assert [(s['model'], s['effort']) for s in state['selections'][:2]] == [('custom-codex', 'max'), ('custom-claude', 'high')]
    assert 'secret-1234' not in json.dumps(state) and state['key_masked'] == '****1234'
    assert b'secret-1234' not in core.database.read_bytes()
    assert b'secret-1234' not in store.path.read_bytes()
    with pytest.raises(ValueError):
        save(core, 'opencode_go', '', key_action='delete')
    assert store.read().reveal() == 'secret-1234'
    assert core.translation_cli == 'claude'
    save(core, key_action='delete')
    assert not core.translation_settings()['key_masked']
    assert not core.translation_settings()['fallback']


def test_local_server_key_check_and_known_effort_payload(server):
    server.reply = 200, {}, json.dumps(completion()).encode()
    choice = replace(MODEL_CHOICES[0], reasoning_efforts=('low', 'high'))
    adapter = OpenCodeGoTranslator(lambda: Secret('fake-key'), session_id='job', transport=LocalTransport(server.server_port),
                                   choices=(choice,), effort='high')
    adapter.translate(LINES, 'en')
    assert json.loads(server.requests[-1][2])['reasoning_effort'] == 'high'
    assert adapter.check_key().status == 'valid'
    assert json.loads(server.requests[-1][2])['max_tokens'] == 16
    assert server.requests[0][1]['X-Opencode-Session'] != server.requests[1][1]['X-Opencode-Session']


@pytest.mark.usefixtures('portable_dpapi')
def test_key_storage_failure_rolls_back_settings_and_does_not_repeat_decrypt(connected, monkeypatch):
    core, _, _, store, _, _ = connected
    store.save('original-key-1234')
    reads = []
    original = store.read
    def read():
        reads.append(True)
        return original()
    monkeypatch.setattr(store, 'read', read)
    before = core.translation_settings()
    core.translation_settings()
    assert len(reads) == 1
    def fail(key):
        raise SecretStoreError('키를 암호화해 저장하지 못했습니다.')
    monkeypatch.setattr(store, 'save', fail)
    with pytest.raises(SecretStoreError):
        save(core, 'claude', 'changed-model', key_action='replace', key='new-key-5678')
    assert core.translation_settings() == before
    assert original().reveal() == 'original-key-1234'


@pytest.mark.usefixtures('portable_dpapi')
def test_unreadable_key_can_be_replaced_or_deleted(connected):
    core, _, _, store, _, _ = connected
    store.path.parent.mkdir(parents=True)
    store.path.write_bytes(b'invalid encrypted data')
    assert core.translation_settings()['key_error']
    save(core, key_action='replace', key='recovered-key-1234')
    assert store.read().reveal() == 'recovered-key-1234'
    store.path.write_bytes(b'invalid encrypted data')
    save(core, key_action='delete')
    assert store.read() is None


@pytest.mark.usefixtures('portable_dpapi')
def test_retranslation_keeps_old_visible_provider_until_atomic_commit(connected):
    core, http, _, store, _, _ = connected
    video = core.videos()[0]
    transcript = source(core, video.id)
    finish(core)
    store.save('key')
    core.set_translation_cli('opencode_go')
    core.request_translation(video.id)
    core.process_next_translation()
    assert set(core.translation_line_providers(video.id).values()) == {'codex'}
    finish(core)
    assert set(core.translation_line_providers(video.id).values()) == {'opencode_go'}
    core.set_translation_cli('claude')
    core.edit_transcript_line(video.id, transcript.lines[0].id, 'edited')
    finish(core)
    provenance = core.translation_line_providers(video.id)
    assert provenance[transcript.lines[0].id] == 'claude'
    assert {provenance[l.id] for l in transcript.lines[1:]} == {'opencode_go'}


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('status,expected', [(401, '키 또는 접근 권한'), (503, '서버가 일시적으로')])
def test_primary_go_error_preserves_safe_provider_specific_message(connected, status, expected):
    core, http, _, store, _, _ = connected
    store.save('key')
    core.set_translation_cli('opencode_go')
    source(core, core.videos()[0].id)
    # 한도 응답이 아닌 실제 실패를 주입한다.
    token = '-'.join(('sk', 'private', 'token'))
    def fail(*args, **kwargs):
        return HTTPResponse(status, {}, f'{{"error":"server diagnostic {token}"}}'.encode())
    http.request = fail
    result = core.process_next_translation()
    assert result.state == 'failed' and result.retry_at is None
    assert expected in result.error and token not in result.error_detail
    assert f'HTTP {status}: server diagnostic' in result.error_detail


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('identifier', ['codex', 'claude', 'antigravity', 'opencode_go'])
def test_running_job_freezes_provider_model_effort_across_restart(connected, identifier):
    core, http, cli, store, _, reopen = connected
    store.save('key')
    calls = []
    original = cli.translate
    def translate(*args, **kwargs):
        calls.append((kwargs['cli'], kwargs['model'], kwargs['effort']))
        return original(*args, **kwargs)
    cli.translate = translate
    save(core, identifier, model='first-model', effort='high')
    first, second = core.videos()
    source(core, first.id)
    source(core, second.id)
    core.process_next_translation()
    save(core, identifier, model='next-model', effort='low')
    core.set_translation_cli('claude' if identifier == 'opencode_go' else 'opencode_go')
    core = reopen()
    core.process_next_translation()
    core.process_next_translation()
    if identifier == 'opencode_go':
        assert [p['model'] for _, _, _, p in http.requests] == ['first-model'] * 3
        assert not calls
    else:
        assert calls == [(identifier, 'first-model', 'high')] * 3
        assert not http.requests
    finish(core)
    if identifier == 'opencode_go':
        assert all(c[0] == 'claude' for c in calls)
    else:
        assert len(http.requests) == 3
    core.set_translation_cli(identifier)
    core.request_translation(first.id)
    finish(core)
    if identifier == 'opencode_go':
        assert [p['model'] for _, _, _, p in http.requests[-3:]] == ['next-model'] * 3
    else:
        assert calls[-3:] == [(identifier, 'next-model', 'low')] * 3


@pytest.mark.usefixtures('portable_dpapi')
def test_manual_translation_removes_machine_provenance(connected):
    core = connected[0]
    video = core.videos()[0]
    transcript = source(core, video.id)
    finish(core)
    line = transcript.lines[0]
    core.edit_translation_line(video.id, line.id, '직접 고친 번역')
    assert core.review_lines(video.id)[0].translation_reviewed
    assert not core.translation_line_providers(video.id)[line.id]


@pytest.mark.usefixtures('portable_dpapi')
def test_fallback_uses_go_model_from_job_start_and_backoff_keeps_notice(connected):
    core, http, cli, store, _, _ = connected
    store.save('key')
    save(core, 'opencode_go', model='first-go-model')
    core.set_translation_cli('codex')
    first, second = core.videos()
    source(core, first.id)
    core.process_next_translation()
    save(core, 'opencode_go', model='next-go-model')
    core.set_translation_cli('codex')
    cli.error = TranslationError('usage_limit', 'quota')
    finish(core)
    assert [p['model'] for _, _, _, p in http.requests] == ['first-go-model'] * 2
    source(core, second.id)
    result = core.process_next_translation()
    assert '사용량 한도' in result.notice  # 이미 보류된 CLI를 건너뛴 작업도 원인을 남긴다.
    assert http.requests[-1][3]['model'] == 'next-go-model'
    assert len(cli.calls) == 2

@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('status', [400, 402, 404, 500])
def test_go_failure_diagnostics_survive_queue_storage(connected, status):
    core, http, _, store, _, _ = connected
    store.save('fake-key')
    save(core, 'opencode_go')
    http.status = status
    source(core, core.videos()[0].id)
    result = core.process_next_translation()
    assert f'HTTP {status}' in result.error_detail
    assert result.error == result.error_detail
    assert core.subtitle_queue_items()[0].error == result.error_detail


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('language', ['en', 'ko'])
@pytest.mark.parametrize('persistent,batch_size', [(False, 20), (True, 20), (True, 10)])
def test_go_response_timeout_shrinks_then_uses_existing_retry_and_recovery(tmp_path, language, persistent, batch_size):
    class SlowHTTP(HTTP):
        def __init__(self):
            super().__init__()
            self.sizes = []
            self.persistent = persistent

        def request(self, method, url, **kwargs):
            prompt = json.loads(kwargs['body'])['messages'][0]['content']
            targets = json.JSONDecoder().raw_decode(prompt.split('SUBTITLE_DATA_JSON:\n')[1])[0]['targets']
            self.sizes.append(len(targets))
            if len(targets) > 10 or self.persistent:
                raise TimeoutError('private transport diagnostic')
            return super().request(method, url, **kwargs)

    transcriber = Transcriber()
    transcriber.result = TranscriberResult(language, tuple(
        TranscriptSegment(i, i + 1, f'Line {i}') for i in range(20)), model="large-v3")
    http = SlowHTTP()
    core = AppCore(database=tmp_path / 'data/library.sqlite3', media=Media(), transcriber=transcriber,
                   clock=lambda: datetime(2026, 10, 15, tzinfo=timezone.utc),
                   translation_transport=http, translation_batch_size=batch_size)
    path = tmp_path / 'video.mkv'
    path.write_bytes(b'video')
    core.add_file(path)
    save(core, 'opencode_go', key_action='replace', key='test-key')
    video = core.videos()[0]
    source(core, video.id)
    result = core.process_next_translation()
    if persistent:
        assert http.sizes == ([20, 10] if batch_size == 20 else [10])
        assert result.state == 'failed' and result.retry_at is None
        assert result.error == 'OpenCode Go 응답 시간이 초과되었습니다.'
        assert core.subtitle_queue_items()[0].error == result.error
        assert not core.translation_ready()
        http.persistent = False
        core.request_translation(video.id)
    else:
        assert http.sizes == [20, 10]
        assert result.state == 'queued' and result.completed_lines == 10
    finish(core)
    assert len(core.translation(video.id).lines) == 20
    assert set(core.translation_line_providers(video.id).values()) == {'opencode_go'}


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('kind,detail', [
    ('connection', 'OpenCode Go에 연결하지 못했습니다.'),
    ('connection', 'OpenCode Go에 연결하지 못했습니다. (추가 진단)'),
    ('connection', '별도 진단 token={}'.format('private-value')),
    ('format', '응답의 줄 ID 또는 형식이 올바르지 않습니다. (추가 진단)'),
])
def test_queue_error_deduplicates_summary_and_keeps_distinct_redacted_detail(connected, kind, detail):
    core, _, cli, _, _, _ = connected
    source(core, core.videos()[0].id)
    cli.error = TranslationError(kind, detail)
    result = core.process_next_translation()
    display = core.subtitle_queue_items()[0].error
    assert display.count(result.error) == 1
    if detail.startswith(result.error):
        assert display == detail
    else:
        assert display == result.error + ' · 별도 진단 token=[가림]'
    assert 'private-value' not in display


@pytest.mark.usefixtures('portable_dpapi')
def test_go_queue_error_redacts_path_without_duplicate_summary(connected):
    core, http, _, store, _, _ = connected
    store.save('fake-key')
    save(core, 'opencode_go')
    message = 'Invalid URL (POST /v1/chat/completions)'
    http.request = lambda *args, **kwargs: HTTPResponse(
        404, {}, json.dumps({'error': {'message': message}}).encode())
    source(core, core.videos()[0].id)
    result = core.process_next_translation()
    assert result.state == 'failed'
    assert result.error == result.error_detail
    assert message in result.error_detail
    display = core.subtitle_queue_items()[0].error
    assert display.count('OpenCode Go 요청에 실패했습니다.') == 1
    assert display.count('HTTP 404: Invalid URL (POST ') == 1
    assert display.count('[가림]') == 1
    assert '/v1/chat/completions' not in display


@pytest.mark.usefixtures('portable_dpapi')
def test_go_timeout_keeps_cli_fallback_notice(connected):
    core, http, cli, store, _, _ = connected
    store.save('key')
    source(core, core.videos()[0].id)
    cli.error = TranslationError('timeout', 'CLI timeout')
    def fail(*args, **kwargs):
        raise TimeoutError('private diagnostic')
    http.request = fail
    result = core.process_next_translation()
    assert result.state == 'failed'
    assert 'CLI 응답 시간 초과' in result.notice
    assert core.subtitle_queue_items()[0].error == result.error + ' · ' + result.notice


@pytest.fixture
def cli_environment(monkeypatch):
    # 실행기에 필요한 Windows 환경만 물려주고 기계별 CLI·인증 설정을 고립시킨다.
    environment = {key: os.environ[key] for key in ('SystemRoot', 'TEMP', 'TMP', 'PATH', 'USERPROFILE', 'HOME') if key in os.environ}
    environment.update(CLAUDE_EFFORT='high', NODE_TLS_REJECT_UNAUTHORIZED='0',
                       NUMBER_OF_PROCESSORS='16', FORCE_COLOR='1', VC_MODEL=NEON)
    monkeypatch.setattr(os, 'environ', environment)


CODEX_LIMIT_NOTICE = "You've hit your usage limit. Upgrade to Pro (https://openai.com/pricing)"


def test_google_error_detail_keeps_only_reason_codes(connected, tmp_path, caplog, cli_environment):
    caplog.set_level(logging.INFO)
    reason = {'reason': 'RATE_LIMIT_EXCEEDED'}
    payload = {'error': {'details': [dict(reason, metadata='private-path'), {'reason': 'private free text'}]}}
    core = connected[-1](_antigravity_error_cli(tmp_path, payload))
    save(core, 'antigravity', NEON, fallback=False)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'held'
    record, = failure_records(caplog)
    assert json.loads(record['error']) == {'error': {'details': [reason]}}
    raw, _, agy, _, _ = observed_case_from_log('subscription_cli_failure ' + json.dumps(record))
    assert 'RATE_LIMIT_EXCEEDED' in raw and agy == 'usage_limit'
    assert 'private-' not in caplog.text and 'private free text' not in caplog.text


@pytest.mark.parametrize('cli', ['antigravity', 'codex'])
def test_shared_file_record_contains_only_diagnostics(connected, tmp_path, caplog, monkeypatch, cli_environment, cli):
    caplog.set_level(logging.INFO)
    subtitle = '여름\n햇살'
    limit = 'quota exceeded'
    monkeypatch.setattr(Transcriber, 'result', TranscriberResult(
        'en', (TranscriptSegment(0, 1, subtitle), TranscriptSegment(1, 2, limit),
               TranscriptSegment(2, 3, 'elevenchars from caption')), model='large-v3'))
    credentials = [
        ('KEY={}', 'first'), ('OPENAI_KEY={}', 'second'), ('AWS_SECRET_ACCESS_KEY={}', 'third'),
        ('"api_key": "{}"', 'fourth'), ('"password": "{}"', 'fifth'),
        ('"Authorization": "Basic {}"', 'sixth'), ('Authorization: "Basic {}"', 'seventh'),
        ('x-goog-api-key {}', 'eighth'), ("'access_token': '{}'", 'ninth'), ('password is {}', 'tenth'),
    ]
    fragments = [template.format(ordinal + 'Private') for template, ordinal in credentials]
    fragments.extend([r'C:\Users\Jane Doe\config', r'\\fileserver\private shareName\config', '/home/Jane Doe/config',
                      '여름 햇살', unicodedata.normalize('NFD', subtitle.replace('\n', ' ')), 'ELEVENCHARS',
                      'Only in error', 'Translated delta', 'Unexpected sibling', 'Final file text'])
    error = limit + ': ' + '; '.join(fragments)
    step = {'event': 'step_update', 'text_delta': 'Translated delta'}
    result = {'event': 'result', 'result': {'status': 'ERROR', 'error': error, 'extra': 'Unexpected sibling'}}
    codex = {'type': 'turn.failed', 'error': {'message': error}}
    events = [step, result] if cli == 'antigravity' else [codex]
    script = f"""import json, sys
from pathlib import Path
if '--output-last-message' in sys.argv:
    Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text(json.dumps({{'lines': [{{'text': 'Final file text'}}]}}))
for event in {events!r}: print(json.dumps(event))
print({error!r}, file=sys.stderr)
sys.exit(1)
"""
    core = connected[-1](fake_cli(tmp_path, script, cli=cli))
    save(core, cli, NEON, fallback=False)
    source(core, core.videos()[0].id)
    path = tmp_path / 'logs/app.log'
    handler = file_log_handler(path)
    logger = logging.getLogger('my_video_manager')
    logger.addHandler(handler)
    try:
        assert core.process_next_translation().state == 'held'
    finally:
        logger.removeHandler(handler)
        handler.close()
    line, = path.read_text(encoding='utf-8').splitlines()
    record = parse_failure_log(line)
    assert record == failure_records(caplog)[0]
    assert limit in observed_case_from_log(line)[0]
    decoded = json.dumps(record, ensure_ascii=False)
    for value in ('Private', 'Jane', 'Doe', 'fileserver', 'shareName', '여름', '햇살', 'ELEVENCHARS',
                  'Only in error', 'Translated delta', 'Unexpected sibling', 'Final file text'):
        assert value not in unicodedata.normalize('NFC', decoded)


@pytest.mark.parametrize('failure_point', [None, 'capture', 'write'])
def test_diagnostic_exception_preserves_cli_backoff(connected, tmp_path, caplog, monkeypatch, failure_point):
    caplog.set_level(logging.INFO)
    def fail(*args, **kwargs):
        raise TypeError('diagnostic failed')
    if failure_point == 'capture':
        monkeypatch.setattr('my_video_manager.translation_cli._failure_diagnostic', fail)
    elif failure_point == 'write':
        monkeypatch.setattr('my_video_manager.translation_cli_diagnostic.CliFailureDiagnostic.log', fail)
    core = connected[-1](_antigravity_error_cli(tmp_path, 'Your AI credits balance is too low {{}}'))
    save(core, 'antigravity', NEON, fallback=False)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'held' and not connected[1].requests
    with sqlite3.connect(tmp_path / 'data/library.sqlite3') as db:
        assert db.execute('SELECT cli FROM translation_cli_backoff').fetchall() == [('antigravity',)]
    if failure_point is None:
        record, = failure_records(caplog)
        assert record['classification'] == 'usage_limit'


def test_file_log_redacts_embedded_captions_translations_and_short_secrets(
        connected, tmp_path, cli_environment, caplog, monkeypatch):
    caption = 'Model not found'
    translated = '넷플릭스 구독 한도를 넘어서 로그인이 안 돼요'
    monkeypatch.setattr(Transcriber, 'result', TranscriberResult(
        'en', (TranscriptSegment(0, 1, caption),), model='large-v3'))
    monkeypatch.setenv('REVIEW_PASSWORD', 'login')
    monkeypatch.setenv('VC_TOKEN', '183726')
    monkeypatch.setenv('NODE_TLS_REJECT_UNAUTHORIZED', '0')
    caplog.set_level(logging.INFO)
    first = f'error: failed to translate line 7: {caption} (HTTP 429)'
    second = f'error: failed to translate line 8: {translated} (HTTP 429)'
    stderr = '\n'.join((first, second, 'error: 한도를초과한로그인이사용량구독자',
                        'error: supplied text: SIGN IN  FIRST, THEN TRY AGAIN LATER',
                        "Rejected supplied value 'login'", 'error: rejected 452', 'error: 183726-hour limit reached', 'HTTP 503'))
    monkeypatch.setenv('FAKE_PIN_TOKEN', '452')
    events = [{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': translated}},
              {'type': 'item.completed', 'item': {'type': 'error', 'message': 'error', 'text': 'Sign in first, then try again later'}},
              {'type': 'turn.failed', 'error': {'message': second}}]
    script = f'import json, sys\nfor e in {events!r}: print(json.dumps(e))\nprint({stderr!r}, file=sys.stderr)\nsys.exit(1)'
    core = connected[-1](fake_cli(tmp_path, script))
    save(core, 'codex', NEON, fallback=False)
    source(core, core.videos()[0].id)
    path = tmp_path / 'logs/app.log'
    handler = file_log_handler(path)
    logger = logging.getLogger('my_video_manager')
    logger.addHandler(handler)
    try:
        assert core.process_next_translation().state == 'failed'
    finally:
        logger.removeHandler(handler)
        handler.close()
    line, = path.read_text(encoding='utf8').splitlines()
    record = parse_failure_log(line)
    assert record['classification'] == 'configuration'
    detail = '\n'.join([record['error'], record['classification_input'], *record['stderr']]).lower()
    for private in ('model', 'not found', '구독', '한도', '로그인', '사용량', 'sign in', 'first', 'try again', 'later', 'login', '452', '183726'):
        assert private not in detail
    assert record['stderr'][-1] == 'HTTP 503'
    assert all('HTTP 429' in text for text in (record['error'], *record['stderr'][:2]))
    assert classify_cli_failure(record['stderr'][-2]) == 'usage_limit'


@pytest.mark.usefixtures('portable_dpapi')
def test_fallback_records_route_while_go_waits(connected, tmp_path, caplog):
    core, http, cli, store, _, _ = connected
    store.save('test-key')
    http.status = 429
    save(core, 'opencode_go')
    first, second = core.videos()
    source(core, first.id)
    assert core.process_next_translation().state == 'held'
    requests = len(http.requests)
    save(core, 'antigravity', NEON)
    source(core, second.id)
    cli.error = TranslationError('other', 'backend error')
    caplog.set_level(logging.INFO)
    assert core.process_next_translation().state == 'held'
    record, = failure_records(caplog)
    assert record['fallback'] is True and len(http.requests) == requests
    with sqlite3.connect(tmp_path / 'data/library.sqlite3') as db:
        assert db.execute("SELECT provider FROM translation_routes").fetchall() == [('opencode_go',)]


def test_bounded_input_keeps_decisive_tail(connected, tmp_path, caplog, cli_environment):
    caplog.set_level(logging.INFO)
    tail = 'Your AI credits balance is too low'
    diagnostic = 'backend busy. ' * 700 + tail
    core = connected[-1](_antigravity_error_cli(tmp_path, diagnostic))
    save(core, 'antigravity', NEON, fallback=False)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'held'
    record, = failure_records(caplog)
    raw, _, agy, _, _ = observed_case_from_log('subscription_cli_failure ' + json.dumps(record))
    assert tail not in diagnostic[:4096] and raw in diagnostic and len(raw) <= 4096
    assert tail in raw and agy == 'usage_limit'


@pytest.mark.parametrize('case,cli', [('middle', 'antigravity'), ('object', 'antigravity'),
                                     ('claude', 'claude'), ('last-result', 'antigravity')])
def test_large_failure_envelope_replays(connected, tmp_path, caplog, cli_environment, case, cli):
    caplog.set_level(logging.INFO)
    padding = 'x' * 20000
    error = 'HTTP 429'
    status = 'ERROR'
    if case == 'middle':
        error = 'x' * 10000 + ' Your AI credits balance is too low ' + 'x' * 10000
    elif case == 'object':
        error = {'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED', 'message': padding}}
    events = [{'event': 'result', 'result': {'status': status, 'error': error, 'extra': padding}}]
    if case == 'last-result':
        events.insert(0, {'event': 'result', 'result': {'status': 'SUCCESS'}})
    elif case == 'claude':
        status = 'CANCELED'
        events = [{'is_error': True, 'subtype': status, 'result': error, 'extra': padding}]
    script = f'import json, sys\nfor event in {events!r}: print(json.dumps(event))\nsys.exit(1)'
    core = connected[-1](fake_cli(tmp_path, script, cli=cli))
    save(core, cli, NEON, fallback=False)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'held'
    record, = failure_records(caplog)
    assert record['status'] == status and record['classification'] == 'usage_limit'
    row = observed_case_from_log('subscription_cli_failure ' + json.dumps(record))
    if case == 'object':
        assert json.loads(record['error'])['error']['code'] == 429 and 'RESOURCE_EXHAUSTED' in row[0]
    elif case == 'middle':
        assert 'Your AI credits balance is too low' in record['error'] and 'Your AI credits balance is too low' in row[0]
    else:
        assert record['error'] == error and error in row[0]


@pytest.mark.parametrize('cli,events,stderr,kind,detail', [
    ('codex', [], 'task-quota exceeded; Disk-usage limit reached', 'usage_limit',
     'task-quota exceeded; Disk-usage limit reached'),
    ('codex', [{'type': 'turn.failed', 'error': {'message': CODEX_LIMIT_NOTICE}}],
     CODEX_LIMIT_NOTICE, 'usage_limit', str({'message': CODEX_LIMIT_NOTICE}) + '\n' + CODEX_LIMIT_NOTICE),
    ('codex', [{'type': 'item.completed', 'item': {'type': 'error', 'message': 'error'}},
               {'type': 'error', 'message': CODEX_LIMIT_NOTICE},
               {'type': 'turn.failed', 'error': {'message': 'server error'}}],
     '', 'usage_limit', "You've hit your usage limit. Upgrade to Pro (https://openai.com/pricing)\n{'message': 'server error'}"),
    ('claude', [{'type': 'result', 'is_error': True, 'result': 'input token count exceeds the available context'}],
     '', 'other', 'input token count exceeds the available context'),
    ('antigravity', [{'event': 'result', 'result': {'error': 'Your AI credits balance is too low'}},
                     {'event': 'result', 'result': {'status': 'SUCCESS'}}],
     'Retry in 1 minute (gRPC 8/14/16)', 'usage_limit',
     'Your AI credits balance is too low\nRetry in 1 minute (gRPC 8/14/16)'),
    *[('antigravity', [], f'Google error: {{"error":{{"code":{code},"message":"backend error"}}}}',
       kind, f'Google error: {{"error":{{"code":{code},"message":"backend error"}}}}')
      for code, kind in [(429, 'usage_limit'), (503, 'other')]],
])
def test_log_preserves_classification_input(connected, tmp_path, caplog, cli_environment, monkeypatch,
                                           cli, events, stderr, kind, detail):
    monkeypatch.setattr(Transcriber, 'result', TranscriberResult('en', tuple(
        TranscriptSegment(i, i + 1, word) for i, word in enumerate(['I', 'AI', 'Oh.'])), model='large-v3'))
    caplog.set_level(logging.INFO)
    script = f'import json, sys\nfor e in {events!r}: print(json.dumps(e))\nprint({stderr!r}, file=sys.stderr)\nsys.exit(1)'
    core = connected[-1](fake_cli(tmp_path, script, cli=cli))
    save(core, cli, NEON, fallback=False)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == ('held' if kind == 'usage_limit' else 'failed')
    record, = failure_records(caplog)
    assert record['model'] == NEON
    if stderr == CODEX_LIMIT_NOTICE:
        assert record['error'] == CODEX_LIMIT_NOTICE
    assert record['classification_input'] == detail
    assert record['stderr'] == ([stderr] if stderr else [])
    assert classify_cli_failure(detail, cli=cli, model=NEON) == record['classification'] == kind


def test_truncated_and_escaped_content_in_envelope_and_stderr(connected, tmp_path, caplog, cli_environment, monkeypatch):
    subtitle = 'He said "private caption" just now'
    prefix = subtitle[:12]
    escaped = json.dumps(subtitle)[1:-1]
    monkeypatch.setattr(Transcriber, 'result', TranscriberResult(
        'en', (TranscriptSegment(0, 1, subtitle),), model='large-v3'))
    caplog.set_level(logging.INFO)
    result = {'status': 'error ' + escaped, 'error': 'invalid input: ' + prefix + '...'}
    user, password = 'name', 'private'
    token = 'vc-secret-value'
    help_url = urlunsplit(('https', f'{user}:{password}@openai.com', '/help', f'session={password}', ''))
    stderr = ('error: ' + escaped + '\nerror: ' + prefix + '...\n'
              f'HTTP 429: token={token} see {help_url}')
    script = f'import json, sys\nprint(json.dumps({{"event": "result", "result": {result!r}}}))\nprint({stderr!r}, file=sys.stderr)\nsys.exit(1)'
    core = connected[-1](fake_cli(tmp_path, script, cli='antigravity'))
    save(core, 'antigravity', NEON, fallback=False)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'held'
    record, = failure_records(caplog)
    assert record['status'] == 'error [가림]' and record['error'] == 'invalid input: [가림]...'
    assert record['stderr'] == ['error: [가림]', 'error: [가림]...', 'HTTP 429: [가림] see https://[가림]@openai.com/help']
    assert 'He said' not in caplog.text and 'private' not in caplog.text and 'vc-secret' not in caplog.text


@pytest.fixture
def timeout_cli(monkeypatch):
    def make(directory, provider, diagnostic):
        ready = directory / 'stderr-ready'
        script = (f'import sys, time\nfrom pathlib import Path\n'
                  f'print({diagnostic!r}, file=sys.stderr, flush=True)\n'
                  f'Path({str(ready)!r}).touch()\ntime.sleep(600)')
        started = time.monotonic()
        ticks = iter([started])

        def clock():
            first = next(ticks, None)
            if first is not None:
                return first
            return started + CHILD_READY_TIMEOUT if ready.exists() else time.monotonic() + CHILD_READY_TIMEOUT / 2

        monkeypatch.setattr('my_video_manager.translation_cli.time', SimpleNamespace(monotonic=clock))
        return fake_cli(directory, script, cli=provider)
    return make


def test_partial_output_deadline_follows_child_readiness(tmp_path, timeout_cli):
    from my_video_manager import translation_cli
    adapter = timeout_cli(tmp_path, 'claude', 'still waiting')
    clock = translation_cli.time.monotonic
    deadline = clock() + adapter.timeout
    assert clock() < deadline
    (tmp_path / 'stderr-ready').touch()
    assert clock() >= deadline


@pytest.mark.parametrize('mode,kind', [('timeout', 'timeout'), ('missing', 'missing_cli'), ('launch', 'other')])
def test_cli_process_failure_log(connected, tmp_path, caplog, cli_environment, mode, kind, timeout_cli):
    caplog.set_level(logging.INFO)
    if mode == 'timeout':
        adapter = timeout_cli(tmp_path, 'claude', 'error: still waiting')
    elif mode == 'missing':
        os.environ['PATH'] = str(tmp_path)
        adapter = SubscriptionCLITranslator(tmp_path)
    else:
        broken = tmp_path / 'broken.exe'
        broken.write_bytes(b'invalid executable image')
        adapter = SubscriptionCLITranslator(tmp_path, commands={'claude': [str(broken)]})
    core = connected[-1](adapter)
    save(core, 'claude', NEON, fallback=False)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'failed'
    record, = failure_records(caplog)
    assert record['cli'] == 'claude' and record['model'] == NEON
    assert record['classification'] == kind and not record['fallback']
    assert record['exit_code'] is None
    assert record['stderr'] == (['error: still waiting'] if mode == 'timeout' else [])


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('cli,model,detail,allow_fallback,state,requests,backoff,kind', [
    ('antigravity', '', EXECUTOR_MODEL_ERROR, True, 'failed', 0, False, 'configuration'),
    ('antigravity', NEON, CREDITS_EXHAUSTED, False, 'held', 0, True, 'usage_limit'),
    ('antigravity', NEON, CREDITS_EXHAUSTED, True, 'queued', 1, True, 'usage_limit'),
    ('antigravity', NEON, CAPACITY_503, True, 'queued', 1, False, 'other'),
    ('antigravity', NEON, 'error: still waiting', False, 'failed', 0, False, 'timeout'),
    ('codex', 'gpt-5.6-terra', CODEX_LIMIT_NOTICE, True, 'queued', 1, True, 'usage_limit'),
    ('claude', 'claude-sonnet-5-5', 'authentication required', False, 'failed', 0, False, 'authentication'),
])
def test_failure_log_round_trip(tmp_path, caplog, cli_environment, timeout_cli,
                               cli, model, detail, allow_fallback, state, requests, backoff, kind):
    def run(directory, provider, selected_model, script):
        directory.mkdir()
        _, http, _, _, _, reopen = _connected_at(directory)
        adapter = (timeout_cli(directory, provider, script) if kind == 'timeout'
                   else fake_cli(directory, script, cli=provider))
        core = reopen(adapter)
        save(core, provider, selected_model, '', fallback=allow_fallback, key_action='replace', key='test-key')
        source(core, core.videos()[0].id)
        path = directory / 'logs/app.log'
        handler = file_log_handler(path)
        logger = logging.getLogger('my_video_manager')
        logger.addHandler(handler)
        try:
            result = core.process_next_translation()
        finally:
            logger.removeHandler(handler)
            handler.close()
        log_line, = (line for line in path.read_text(encoding='utf-8').splitlines() if 'subscription_cli_failure ' in line)
        with sqlite3.connect(directory / 'data/library.sqlite3') as db:
            waits = db.execute('SELECT cli, retry_at FROM translation_cli_backoff ORDER BY cli').fetchall()
        return (result.state, len(http.requests), waits), log_line

    caplog.set_level(logging.INFO)
    if kind == 'timeout':
        script = detail
    else:
        events = {
            'antigravity': [{'event': 'result', 'result': {'error': detail}},
                            {'event': 'result', 'result': {'status': 'SUCCESS'}}],
            'codex': [{'type': 'error', 'message': detail}, {'type': 'turn.failed', 'error': 'request failed'}],
            'claude': [{'is_error': True, 'result': detail}],
        }[cli]
        script = f'import json, sys\nfor event in {events!r}: print(json.dumps(event))\nsys.exit(1)'
    original, line = run(tmp_path / 'original', cli, model, script)
    assert original[:2] == (state, requests)
    assert [entry[0] for entry in original[2]] == ([cli] if backoff else [])
    record = parse_failure_log(line)
    assert record['classification'] == kind and record['fallback'] is (allow_fallback and kind != 'configuration')
    timed_out = record['exit_code'] is None and record['classification'] == 'timeout'
    if timed_out:
        assert record['stderr'] == [detail] and record['classification_input'] == ''
        selected = record['model']
        replay_script = '\n'.join(record['stderr'])
    else:
        row = observed_case_from_log(line)
        assert row == observed_case_from_log(line[line.index('subscription_cli_failure '):])
        raw, selected, agy, shared, origin = row
        assert (raw, selected, origin) == (record['classification_input'], model, OBSERVED)
        assert agy == classify_cli_failure(raw, cli='antigravity', model=selected)
        assert shared == classify_cli_failure(raw)
        replay_script = f'import sys\nprint({raw!r}, file=sys.stderr)\nsys.exit(1)'
    replay, replay_line = run(tmp_path / 'replay', record['cli'], selected, replay_script)
    assert replay == original
    replay_record = parse_failure_log(replay_line)
    assert replay_record['classification'] == record['classification']
    if timed_out:
        assert replay_record['exit_code'] is None and replay_record['stderr'] == record['stderr']

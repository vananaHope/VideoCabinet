"""실행·설정 공개 API로 모델 인자, 실패 기록, 줄별 출처를 검증한다."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import os
import sqlite3
from threading import Event
import time
from types import SimpleNamespace
import unicodedata
from urllib.parse import urlunsplit

from wait_helpers import CHILD_READY_TIMEOUT

import pytest

from my_video_manager.app_logging import file_log_handler
from my_video_manager.core import AppCore
from my_video_manager.translation import TranslationError, TranslationCancelled
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation_cli import classify_cli_failure, SubscriptionCLITranslator
from test_translation import Media, Transcriber, Translator, source, finish
from test_translation_cli import fake_cli
from antigravity_failure_cases import (
    OBSERVED, observed_case_from_log, parse_failure_log,
    ACCOUNT_CREDITS, ACCOUNT_REJECTION, ACCOUNT_REJECTION_STDERR, ACCOUNT_TEMPORARY, CAPACITY_503, CREDITS_403,
    CREDITS_503, CREDITS_EXHAUSTED, EXECUTOR_MODEL_ERROR, INVALID_MODEL_COLON, INVALID_MODEL_PERIOD,
    MODEL_RESOURCE_EXHAUSTED, MODEL_UNSUPPORTED, UNSUPPORTED_PREVIEW_DEFAULT,
)


@pytest.fixture
def connected(tmp_path):
    return _connected_at(tmp_path)


def _connected_at(tmp_path):
    cli = Translator()

    def reopen(adapter=cli):
        return AppCore(media=Media(), clock=lambda: datetime(2026, 10, 15, tzinfo=timezone.utc),
                       database=tmp_path / 'data/library.sqlite3', transcriber=Transcriber(), translator=adapter,
                       translation_batch_size=2)
    core = reopen()
    for i in range(2):
        path = tmp_path / f'{i}.mkv'
        path.write_bytes(str(i).encode())
        core.add_file(path)
    return core, cli, reopen


def save(core, identifier, model=None, effort=None):
    selections = core.translation_settings()['selections']
    selected = next(s for s in selections if s['provider'] == identifier)
    if model is not None:
        selected['model'] = model
    if effort is not None:
        selected['effort'] = effort
    return core.save_translation_settings(identifier, selections)


@pytest.mark.parametrize('identifier,default', [
    ('codex', 'gpt-5.6-terra'), ('claude', 'claude-sonnet-5-5'), ('antigravity', 'gemini-4-neon-high'),
])
@pytest.mark.parametrize('model,effort', [(None, ''), ('my-custom-model', 'max'), ('', ''), ('', 'low')])
def test_actual_cli_arguments_for_unset_explicit_and_cli_default(connected, tmp_path, identifier, default, model, effort):
    *_, reopen = connected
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
    save(core, identifier)
    source(core, core.videos()[0].id)
    result = core.process_next_translation()
    assert result.state == 'failed' and result.retry_at is None
    assert '모델을 쓸 수 없음' in result.error
    assert message in result.error_detail


def _antigravity_error_cli(tmp_path, error, stderr='', code=1):
    script = (f'import json, sys\nprint(json.dumps({{"event": "result", "result": {{"status": "ERROR", "error": {error!r}}}}}))\n'
              f'print({stderr!r}, file=sys.stderr, end="")\nsys.exit({code})')
    return fake_cli(tmp_path, script, cli='antigravity', timeout=CHILD_READY_TIMEOUT)


# agy 1.5.24 실측 stderr(종료 코드 3). 기본(CLI 기본값) 모델은 --model을 생략한다.
EXECUTOR_STDERR = (f'error: {EXECUTOR_MODEL_ERROR}\nAGY_ERROR: {{"short_error":"{EXECUTOR_MODEL_ERROR}",'
                   '"status":"UNKNOWN","error_code":2,"code_kind":"grpc","retryable":false}\n')
NEON = 'gemini-4-neon-high'
# (진단, 저장 모델, 분류, stderr, 종료 코드)
ANTIGRAVITY_QUEUE_CASES = [
    (CAPACITY_503, NEON, 'other', '', 1),
    ({'code': 503, 'status': 'UNAVAILABLE', 'message': 'The model is overloaded.'}, NEON, 'other', '', 1),
    (ACCOUNT_TEMPORARY, NEON, 'other', '', 1),
    ('UNAVAILABLE (code 503): No capacity available for model invalid-model', 'invalid-model', 'other', '', 1),
    ('UNAVAILABLE (code 503): No capacity available for models/custom-code:429', 'custom-code:429', 'other', '', 1),
    (CREDITS_EXHAUSTED, NEON, 'usage_limit', '', 1),
    (ACCOUNT_CREDITS, NEON, 'usage_limit', '', 1),
    (MODEL_RESOURCE_EXHAUSTED, NEON, 'usage_limit', '', 1),
    (MODEL_UNSUPPORTED, NEON, 'configuration', '', 1),
    ('UNAVAILABLE (code 503): model foo is not supported', 'foo', 'configuration', '', 1),
    (ACCOUNT_REJECTION, NEON, 'configuration', '', 1),
    ('unavailable model code:503', 'code:503', 'configuration', '', 1),
    (EXECUTOR_MODEL_ERROR, '', 'configuration', EXECUTOR_STDERR, 3),
    # 교차 검토 3b36b5a Major 1: 계정 거부에 구조화 stderr(retryable:false)나 'Do not retry.'가 붙어도 구성 오류다.
    (ACCOUNT_REJECTION, NEON, 'configuration', ACCOUNT_REJECTION_STDERR + '\n', 3),
    (ACCOUNT_REJECTION + ' Do not retry.', NEON, 'configuration', '', 1),
    # Major 2: 크레딧 잔액 부족은 503·403 상태가 있어도 한도(CLI 대기 행을 남긴다).
    (CREDITS_503, NEON, 'usage_limit', '', 1),
    (CREDITS_403, NEON, 'usage_limit', '', 1),
    # Major 3: 이름 뒤 문장부호, 기본(CLI 기본값) 모델 이름 속 조각은 용량 부족 그대로다. 같은 이름의 명시적 거부는 구성 오류.
    (INVALID_MODEL_PERIOD, 'invalid-model', 'other', '', 1),
    (INVALID_MODEL_COLON, 'invalid-model', 'other', '', 1),
    (UNSUPPORTED_PREVIEW_DEFAULT, '', 'other', '', 1),
    ('model invalid-model is not supported.', 'invalid-model', 'configuration', '', 1),
    ('model unsupported-preview is not recognized as a known model or custom model in settings', '', 'configuration', '', 1),
]


@pytest.mark.parametrize('error,model,classification,stderr,code', ANTIGRAVITY_QUEUE_CASES,
                         ids=[f'{i:02d}' for i in range(len(ANTIGRAVITY_QUEUE_CASES))])
def test_antigravity_failure_queue_outcomes(connected, tmp_path, error, model, classification, stderr, code, caplog,
                                            cli_environment):
    caplog.set_level(logging.INFO)
    *_, reopen = connected
    core = reopen(_antigravity_error_cli(tmp_path, error, stderr, code))
    save(core, 'antigravity', model, '')
    source(core, core.videos()[0].id)
    result = core.process_next_translation()
    limited = classification == 'usage_limit'
    assert result.state == ('held' if limited else 'failed') and result.completed_lines == 0
    assert (result.retry_at is not None) == limited
    assert ('모델을 쓸 수 없음' in result.error) == (classification == 'configuration')
    with sqlite3.connect(tmp_path / 'data/library.sqlite3') as db:
        rows = db.execute("SELECT COUNT(*) FROM translation_cli_backoff WHERE cli='antigravity'").fetchone()[0]
    assert rows == limited
    record, = failure_records(caplog)
    assert record['cli'] == 'antigravity'
    assert record['model'] == model
    assert record['status'] == 'ERROR' and record['exit_code'] == code
    if isinstance(error, dict):
        assert json.loads(record['error']) == error
    else:
        assert record['error'] == (error.replace('unsupported-preview', 'unsupported-[가림]') if not model else error)
    assert classify_cli_failure(record['classification_input'], cli='antigravity', model=model) == classification
    assert record['classification'] == classification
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
    save(core, cli, 'my-custom-model')
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'held'
    record, = failure_records(caplog)
    assert classify_cli_failure(record.pop('classification_input'), cli=cli) == 'usage_limit'
    assert record.pop('input_classifications') == {'antigravity': 'usage_limit', 'shared': 'usage_limit'}
    assert record == dict(cli=cli, status=status, model='my-custom-model', exit_code=2,
                          error=long_error[:1024], stderr=[long_error[:1024]] + ['[가림]'] * 4
                          + ['error: [가림]', 'error: [가림]', '[가림]'],
                          classification='usage_limit')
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


def test_user_cancel_keeps_the_job_queued_and_cleans_processing(connected):
    *_, reopen = connected
    started = Event()
    class CancelCLI:
        def translate(self, *args, cancellation, **kwargs):
            started.set()
            assert cancellation.wait(5)
            raise TranslationCancelled
    core = reopen(CancelCLI())
    source(core, core.videos()[0].id)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(core.process_next_translation)
        assert started.wait(5)
        core.stop_translation_processing()
        assert future.result(2).completed_lines == 0
    assert core.translation_queue()[0].state == 'queued'


def test_model_edit_validation_and_persistence(connected):
    core, _, reopen = connected
    assert save(core, 'codex', 'custom-codex', 'max') == ''
    save(core, 'claude', 'custom-claude', 'high')
    core = reopen()
    state = core.translation_settings()
    assert [(s['model'], s['effort']) for s in state['selections'][:2]] == [('custom-codex', 'max'), ('custom-claude', 'high')]
    with pytest.raises(ValueError):
        save(core, 'codex', '공백 있는 이름')
    with pytest.raises(ValueError):
        core.save_translation_settings('opencode_go', state['selections'])
    assert core.translation_settings() == state and core.translation_cli == 'claude'


def test_only_registered_providers_can_be_chosen(connected):
    core = connected[0]
    clis = ['codex', 'claude', 'antigravity']
    state = core.translation_settings()
    assert [p['id'] for p in state['providers']] == [*clis, 'openai_compatible', 'gemma_local']
    assert [s['provider'] for s in state['selections']] == clis
    with pytest.raises(ValueError):
        core.set_translation_cli('opencode_go')


@pytest.mark.parametrize('stored', ['opencode_go', '', None, ['codex'], {'cli': 'codex'}, 7])
def test_unregistered_stored_provider_is_read_as_codex(connected, stored):
    core, cli, reopen = connected
    core.settings.set('translation.cli', stored)
    core = reopen()
    assert core.translation_cli == core.translation_settings()['provider'] == 'codex'
    video = core.videos()[0].id
    source(core, video)
    finish(core)
    assert set(core.translation_line_providers(video).values()) == {'codex'}


def test_job_pinned_to_an_unregistered_provider_resumes_with_codex(connected):
    core, _, reopen = connected
    video = core.videos()[0].id
    transcript = source(core, video)
    core.set_translation_cli('claude')
    assert core.process_next_translation().completed_lines == 2
    with sqlite3.connect(core.database) as db:
        assert db.execute("UPDATE translation_job_options SET provider='removed_later'").rowcount == 1
    core = reopen()
    finish(core)
    providers = core.translation_line_providers(video)
    assert [providers[line.id] for line in transcript.lines] == ['claude'] * 2 + ['codex'] * 3


def test_retranslation_keeps_old_visible_provider_until_atomic_commit(connected):
    core = connected[0]
    video = core.videos()[0]
    transcript = source(core, video.id)
    finish(core)
    core.set_translation_cli('antigravity')
    core.request_translation(video.id)
    core.process_next_translation()
    assert set(core.translation_line_providers(video.id).values()) == {'codex'}
    finish(core)
    assert set(core.translation_line_providers(video.id).values()) == {'antigravity'}
    core.set_translation_cli('claude')
    core.edit_transcript_line(video.id, transcript.lines[0].id, 'edited')
    finish(core)
    provenance = core.translation_line_providers(video.id)
    assert provenance[transcript.lines[0].id] == 'claude'
    assert {provenance[l.id] for l in transcript.lines[1:]} == {'antigravity'}


@pytest.mark.parametrize('identifier,other', [('codex', 'claude'), ('claude', 'antigravity'), ('antigravity', 'codex')])
def test_running_job_freezes_provider_model_effort_across_restart(connected, identifier, other):
    core, cli, reopen = connected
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
    core.set_translation_cli(other)
    core = reopen()
    core.process_next_translation()
    core.process_next_translation()
    assert calls == [(identifier, 'first-model', 'high')] * 3
    finish(core)
    assert [call[0] for call in calls[3:]] == [other] * 3
    core.set_translation_cli(identifier)
    core.request_translation(first.id)
    finish(core)
    assert calls[-3:] == [(identifier, 'next-model', 'low')] * 3


def test_manual_translation_removes_machine_provenance(connected):
    core = connected[0]
    video = core.videos()[0]
    transcript = source(core, video.id)
    finish(core)
    line = transcript.lines[0]
    core.edit_translation_line(video.id, line.id, '직접 고친 번역')
    assert core.review_lines(video.id)[0].translation_reviewed
    assert not core.translation_line_providers(video.id)[line.id]


@pytest.mark.parametrize('kind,detail', [
    ('timeout', 'CLI 응답 시간이 초과되었습니다.'),
    ('timeout', 'CLI 응답 시간이 초과되었습니다. (추가 진단)'),
    ('timeout', '별도 진단 token={}'.format('private-value')),
    ('format', '응답의 줄 ID 또는 형식이 올바르지 않습니다. (추가 진단)'),
])
def test_queue_error_deduplicates_summary_and_keeps_distinct_redacted_detail(connected, kind, detail):
    core, cli, _ = connected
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
    save(core, 'antigravity', NEON)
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
    save(core, cli, NEON)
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
    save(core, 'antigravity', NEON)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'held'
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
    save(core, 'codex', NEON)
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


def test_bounded_input_keeps_decisive_tail(connected, tmp_path, caplog, cli_environment):
    caplog.set_level(logging.INFO)
    tail = 'Your AI credits balance is too low'
    diagnostic = 'backend busy. ' * 700 + tail
    core = connected[-1](_antigravity_error_cli(tmp_path, diagnostic))
    save(core, 'antigravity', NEON)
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
    save(core, cli, NEON)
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
    save(core, cli, NEON)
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
    save(core, 'antigravity', NEON)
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
    save(core, 'claude', NEON)
    source(core, core.videos()[0].id)
    assert core.process_next_translation().state == 'failed'
    record, = failure_records(caplog)
    assert record['cli'] == 'claude' and record['model'] == NEON
    assert record['classification'] == kind
    assert record['exit_code'] is None
    assert record['stderr'] == (['error: still waiting'] if mode == 'timeout' else [])


@pytest.mark.parametrize('cli,model,detail,state,kind', [
    ('antigravity', '', EXECUTOR_MODEL_ERROR, 'failed', 'configuration'),
    ('antigravity', NEON, CREDITS_EXHAUSTED, 'held', 'usage_limit'),
    ('antigravity', NEON, CAPACITY_503, 'failed', 'other'),
    ('antigravity', NEON, 'error: still waiting', 'failed', 'timeout'),
    ('codex', 'gpt-5.6-terra', CODEX_LIMIT_NOTICE, 'held', 'usage_limit'),
    ('claude', 'claude-sonnet-5-5', 'authentication required', 'failed', 'authentication'),
])
def test_failure_log_round_trip(tmp_path, caplog, cli_environment, timeout_cli,
                               cli, model, detail, state, kind):
    def run(directory, provider, selected_model, script):
        directory.mkdir()
        *_, reopen = _connected_at(directory)
        adapter = (timeout_cli(directory, provider, script) if kind == 'timeout'
                   else fake_cli(directory, script, cli=provider))
        core = reopen(adapter)
        save(core, provider, selected_model, '')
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
        return (result.state, waits), log_line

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
    assert original[0] == state
    assert [entry[0] for entry in original[1]] == ([cli] if state == 'held' else [])
    record = parse_failure_log(line)
    assert record['classification'] == kind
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

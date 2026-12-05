"""실행·설정 공개 API로 모델 인자, 이어받기, 줄별 출처를 검증한다."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sqlite3
import sys
from threading import Event

from wait_helpers import CHILD_READY_TIMEOUT

import pytest

from my_video_manager.core import AppCore
from my_video_manager.opencode_go import HTTPResponse, OpenCodeGoTranslator
from my_video_manager.secret_store import Secret, SecretStore, SecretStoreError
from my_video_manager.translation import TranslationError, TranslationCancelled
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation_models import MODEL_CHOICES
from test_translation import Media, Transcriber, Translator, source, finish
from test_translation_cli import fake_cli
from antigravity_failure_cases import (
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
                                            stderr, code, backoff):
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


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('identifier', ['codex', 'claude', 'antigravity'])
@pytest.mark.parametrize('kind,attempts', [('usage_limit', 1), ('other', 1), ('format', 3)])
def test_fallback_only_remaining_lines_persists_route_and_provenance(connected, identifier, kind, attempts):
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
    def fail(*args, **kwargs):
        return HTTPResponse(status, {}, b'{"error":"server diagnostic sk-private-token"}')
    http.request = fail
    result = core.process_next_translation()
    assert result.state == 'failed' and result.retry_at is None
    assert expected in result.error and 'sk-private-token' not in result.error_detail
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
    ('connection', '별도 진단 token=private-value'),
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

"""분류 규칙의 대안과 공유용 진단 사이의 계약."""
from dataclasses import asdict
import json
import logging
import os
import time

import pytest

from antigravity_failure_cases import observed_case_from_log
from my_video_manager.app_logging import file_log_handler
from my_video_manager.translation_cli import _failure_diagnostic, classify_cli_failure, cli_failure_detail
from my_video_manager.translation_cli_diagnostic import CANDIDATE_LIMIT, capture_failure, _Redactor


def rule_examples():
    fake_key = '-'.join(('sk', 'fake'))
    examples = [
        'model_not_found', 'The model schema is not recognized', 'not a valid model', 'specify a valid model',
        'has no "experimental" effort', 'out of usage', 'out of extra usage', 'your workspace is out of credits',
        'too many requests', "you\'ve hit your limit!", '로그인이 필요합니다', 'authentication', 'unauthorized',
        'individual quota reached', 'ai credit balance is too low', 'out of credits', 'out of ai credits',
        'out of quota', 'exhausted quota', 'model quota currently exhausted', 'no capacity available',
        'not logged in', 'not signed in', '구독 월간 한도', '사용량 한도', 'HTTP 401', 'UNAUTHENTICATED',
        'RESOURCE_EXHAUSTED (429)', 'UNAVAILABLE: The model is overloaded. (code 503)',
        '503 Service Unavailable', 'invalid API key · Please run /login', f'invalid api_key: {fake_key}',
        'invalid api-key expired', 'invalid token, try again',
    ]
    for subject in ('model', 'reasoning_effort', 'effort'):
        for cue in ('not found', 'not supported', 'unsupported', 'invalid', 'does not exist', 'not have access',
                    'not recognized', 'conflicts with', 'conflict with', 'not specified', 'not available'):
            examples.append(f'{subject} {cue}')
        for cue in ('unknown', 'invalid', 'unsupported', 'unavailable'):
            examples.extend((f'{cue} {subject}', f'{cue}_{subject}'))
    for plan in ('usage', 'session', 'weekly', 'daily', 'monthly', 'monthly spend', '5-hour', '5 hour',
                 'opus', 'sonnet', 'workspace credit'):
        for before in ('hit your', 'reached the', 'exceeded'):
            examples.append(f'{before} {plan} limit')
        examples.extend((f'{plan} limit reached', f'{plan} limit exceeded'))
    for separator in ('_', '-', ' '):
        for a, b in [('usage', 'limit'), ('rate', 'limit'), ('quota', 'exceeded'), ('quota', 'exhausted'),
                     ('resource', 'exhausted')]:
            examples.append(a + separator + b)
    for context in ('HTTP', 'HTTP/2', 'HTTP/1.1', 'status', 'error', 'status code', 'error code'):
        for sep in (' ', ': ', '='):
            examples.append(context + sep + '429')
    for action in ('log in', 'login', 'sign in', 'authenticate'):
        examples.extend((action + ' required', action + ' first'))
    for name in ('api key', 'api-key', 'api_key', 'apikey', 'token', 'bearer token'):
        examples.append(f'invalid {name}')
    for target in ('account', 'plan', 'tier', 'subscription', 'project', 'organization'):
        for prep in ('for', 'to', 'on', 'in'):
            for article in ('this', 'your'):
                examples.append(f'UNAVAILABLE (code 503): model not available {prep} {article} {target}')
    for retry in ('try again', 'later', 'retry', 'reset', 'quota', 'credits', 'temporarily', 'do not retry',
                  "don't retry", 'never retry', 'not retryable', 'no retry'):
        examples.append(f'UNAVAILABLE (code 503): model is not available for your account, {retry}')
    for prefix in ('exhausted', 'exceeded'):
        for owner in ('', 'your ', 'the '):
            examples.append(f'{prefix} {owner}quota')
            examples.append(f'{prefix} {owner}current quota')
    return sorted(set(examples))


@pytest.mark.parametrize('cli', ['antigravity', 'codex', 'claude'])
@pytest.mark.parametrize('via_stderr', [False, True])
def test_classifier_alternatives_replay_both_columns(tmp_path, monkeypatch, cli, via_stderr):
    monkeypatch.setattr(os, 'environ', {'TEST_SECRET': 'model', 'CUSTOM_PREFIX': 'gemini-4-neon'})
    model = 'gemini-4-neon-high'
    examples = rule_examples()
    assert len(examples) >= 140
    mismatches = []
    for example in examples:
        event = {'antigravity': {'event': 'result', 'result': {'status': 'ERROR', 'error': example}},
                 'codex': {'type': 'error', 'message': example},
                 'claude': {'is_error': True, 'result': example}}[cli]
        stdout, stderr = ('', example) if via_stderr else (json.dumps(event), '')
        raw = cli_failure_detail(cli, stdout, stderr)
        record = _failure_diagnostic(cli, model, 1, stdout, stderr, '', raw, tmp_path / 'response')
        classification = classify_cli_failure(raw, cli=cli, model=model)
        data = dict(cli=cli, **asdict(record), classification=classification, fallback=False)
        try:
            row = observed_case_from_log('subscription_cli_failure ' + json.dumps(data))
        except ValueError:
            mismatches.append((example, record.classification_input))
            continue
        assert row[1:4] == (model, classify_cli_failure(raw, cli='antigravity', model=model), classify_cli_failure(raw))
    assert not mismatches, mismatches


@pytest.mark.parametrize('cli', ['codex', 'claude'])
def test_shared_provider_logs_reject_wrong_antigravity_column(cli):
    detail = 'UNAVAILABLE (code 503): model is not available for your account, try again'
    record = capture_failure('', classification_input=detail)
    data = dict(cli=cli, **asdict(record), classification='configuration', fallback=False)
    assert observed_case_from_log('subscription_cli_failure ' + json.dumps(data))[2:4] == ('other', 'configuration')
    data['classification_input'] = detail.split(',')[0]
    with pytest.raises(ValueError, match='두 공급자 열'):
        observed_case_from_log('subscription_cli_failure ' + json.dumps(data))


@pytest.mark.parametrize('secret', ['model', 'low'])
def test_model_ids_and_public_clues_survive_host_settings(monkeypatch, secret):
    monkeypatch.setattr(os, 'environ', dict(TEST_SECRET=secret, CUSTOM_PREFIX='gemini-4-neon', MY_FLAG='available'))
    for model in ('gemini-4-neon-high', 'example/model', 'provider/model-name'):
        detail = 'UNAVAILABLE (code 503): model ' + model + ' Your AI credits balance is too low'
        record = capture_failure(model, classification_input=detail)
        if secret in model:
            assert record.model == '[가림]' and model not in record.classification_input
        else:
            assert record.model == model
        assert record.input_classifications == dict(antigravity='usage_limit', shared=classify_cli_failure(detail))
        assert '503' in record.classification_input
    for path in ('/home/alice', '../secrets', 'provider/auth.json', r'C:\Users\Jane Doe\config', secret):
        assert capture_failure(path).model == '[가림]'
    assert secret not in capture_failure('', stderr=f'error: {secret}').stderr[0]
    detail = 'model not available'
    assert capture_failure('', classification_input=detail).classification_input == detail


def test_secret_context_paths_and_bounded_candidates(monkeypatch):
    monkeypatch.setattr(os, 'environ', {})
    # 허용 문구 표에 없는 키와 비교해도 키 모양 자체의 방어를 검증한다.
    for value in ('verification code: 429 503', '"verification_code": "429\t503"', 'OTP=429-503',
                  '-'.join(('sk', 'secret.model_not_found')), 'sk-' + 'a' * CANDIDATE_LIMIT + '.429'):
        sample = capture_failure('', stderr='error: ' + value)
        assert not any(word in sample.stderr[0] for word in ('429', '503', 'model_not_found'))
    assert '429' not in capture_failure('', stderr='Invalid API key 429').stderr[0]
    assert '503' not in capture_failure('', stderr='KEY="503 ' + 'padding ' * 3000 + '"').stderr[0]
    for wording in ('Invalid API key · Please run /login', 'Error: invalid token provided'):
        assert capture_failure('', error=wording).error == wording
    for sep in ('. ', ', ', ' (', ': '):
        value = r'Failed reading C:\Users\Jane Doe\app' + sep + 'HTTP 429 quota exceeded'
        assert 'HTTP 429 quota exceeded' in capture_failure('', error=value).error
    observed_sizes = []
    original = _Redactor.gap
    def measure(text):
        observed_sizes.append(len(text))
        return original(text)
    monkeypatch.setattr(_Redactor, 'gap', staticmethod(measure))
    capture_failure('', classification_input='private ' * CANDIDATE_LIMIT)
    assert max(observed_sizes) <= CANDIDATE_LIMIT


def test_real_file_keeps_serialized_authentication_diagnostic(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    path = tmp_path / 'app.log'
    handler = file_log_handler(path)
    logger = logging.getLogger('my_video_manager')
    logger.addHandler(handler)
    try:
        detail = 'Invalid bearer token'
        capture_failure('', error=detail, classification_input=detail).log('claude', 'authentication', False)
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert observed_case_from_log(path.read_text(encoding='utf8'))[0] == detail


def test_wide_structured_diagnostic_keeps_whole_reason_codes():
    reasons = ['MODEL_CAPACITY_EXHAUSTED', 'API_KEY_INVALID', 'SERVICE_DISABLED', 'RESOURCE_EXHAUSTED']
    fields = {'code': 503, 'status': 'UNAVAILABLE', 'details': [{'reason': item} for item in reasons * 8]}
    payload = {key: dict(fields) for key in ('error', 'message', 'short_error')}
    started = time.monotonic()
    record = capture_failure('', error=payload, stderr='Google error: ' + json.dumps(payload))
    assert time.monotonic() - started < 0.5
    for line in (record.error, record.stderr[0]):
        assert len(line) <= 1024
        obj = json.loads(line.removeprefix('Google error: '))
        for key in payload:
            assert obj[key]['code'] == 503 and obj[key]['status'] == 'UNAVAILABLE'
            codes = [item['reason'] for item in obj[key]['details']]
            assert codes and codes == (reasons * 8)[:len(codes)]


def test_nondecisive_verbatim_subtitle_is_hidden():
    text = 'Please try again later'
    assert capture_failure('', stderr=text + '\nerror: ' + text, response_content=[text]).stderr == (
        '[가림]', 'error: [가림]')


@pytest.mark.parametrize('text', ['Your AI credits balance is too low', 'usage limit reached'])
def test_verbatim_limit_diagnostic_still_replays(text):
    record = capture_failure('', response_content=[text], error=text, classification_input='error: ' + text)
    data = dict(cli='antigravity', **asdict(record), classification='usage_limit', fallback=False)
    assert record.error == text
    assert observed_case_from_log('subscription_cli_failure ' + json.dumps(data))[0] == 'error: ' + text


def test_path_components_and_private_reason_codes_are_not_diagnostics(monkeypatch):
    monkeypatch.setattr(os, 'environ', {'VC_TOKEN': 'neon'})
    assert capture_failure('gemini-4-neon-high').model == '[가림]'
    for path in (r'C:\Users\John (model)\file', r'C:\Users\Jane, login\file', r'\\host\Jane. model\file',
                 r'C:\Users\Jane\file (quota exceeded)', r'C:\Users\Jane\file, not found.txt',
                 r'C:\Users\Jane\file. HTTP 429.json'):
        for http in ('HTTP 429', 'HTTP/1.1 429'):
            record = capture_failure('C:fake/private', stderr=f'Failed reading {path}: {http}')
            assert record.model == '[가림]' and record.stderr == ('Failed reading [가림]: ' + http,)
    fake_access_id = ''.join(('AKIA', 'FAKEKEY', '1234567'))
    reasons = [{'reason': code} for code in ('FAKE_PRIVATE_CREDENTIAL_731', fake_access_id, 'API_KEY_INVALID')]
    error = capture_failure('', error={'details': reasons}).error
    assert json.loads(error) == {'details': [{'reason': 'API_KEY_INVALID'}]}


def test_redacted_model_is_not_a_replay_identifier():
    original = r'Failed reading C:\Users\Jane Doe\app: not found'
    record = capture_failure('C:fake/private', classification_input=original)
    data = dict(cli='antigravity', **asdict(record), classification='other', fallback=False)
    assert record.model == '[가림]'
    assert observed_case_from_log('subscription_cli_failure ' + json.dumps(data))[1:4] == ('', 'other', 'other')

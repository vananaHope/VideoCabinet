"""범용 API 설정·대기열·연결 확인을 공개 코어 API와 실제 로컬 HTTP 서버로 검증한다."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from threading import Event, Timer
import time

import pytest

from my_video_manager.api_key_store import ApiKeyStore, ApiKeyStoreError
from my_video_manager.core import AppCore
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation_models import API_PRESETS, API_PROVIDER
from my_video_manager.translation_source import ONSCREEN
from test_api_key_store import FailingProtector, ReversibleProtector
from test_onscreen_subtitles import FakeMedia, FakeOcr
from test_onscreen_translation import read_screen
from test_openai_compatible import KEY, completion, no_proxy_environment, second_server, server  # noqa: F401
from test_translation import Transcriber, Translator, finish, source


def targets(request):
    prompt = json.loads(request[3])['messages'][0]['content']
    return json.JSONDecoder().raw_decode(prompt.split('SUBTITLE_DATA_JSON:\n')[1])[0]['targets']


def translated(request):
    return completion(json.dumps({'lines': [{'id': line['id'], 'text': 'API ' + line['text']}
                                            for line in targets(request)]}))


def models(*names):
    return 200, {}, {'data': [{'id': name} for name in names]}


@pytest.fixture
def media():
    return FakeMedia()


@pytest.fixture
def reopen(tmp_path, media, server):  # noqa: F811
    server.default = translated
    cli = Translator()

    def open_core(protector=ReversibleProtector()):
        core = AppCore(media=media, clock=lambda: datetime(2026, 12, 26, tzinfo=timezone.utc),
                       database=tmp_path / 'data/library.sqlite3', transcriber=Transcriber(), translator=cli,
                       ocr_engine=FakeOcr(('en',)), api_keys=ApiKeyStore(tmp_path / 'data', protector=protector))
        core.cli = cli
        return core
    return open_core


@pytest.fixture
def core(reopen, tmp_path):
    core = reopen()
    path = tmp_path / 'a.mkv'
    path.write_bytes(b'a')
    core.add_file(path)
    return core


@pytest.fixture
def video(core):
    return core.videos()[0].id


def configure(core, server, **changes):  # noqa: F811
    core.save_translation_api_settings(**{**dict(preset='custom', base_url=server.url, model='local-model'), **changes})
    core.set_translation_cli(API_PROVIDER)


def speech(core, count, language='en'):
    core._subtitles._transcriber.result = TranscriberResult(
        language, tuple(TranscriptSegment(i, i + 1, f'Line {i}') for i in range(count)), model='test')


@pytest.mark.parametrize('language,kind', [('en', 'translation'), ('ko', 'refinement')])
def test_queue_runs_in_configured_batches_and_records_provider(core, video, server, reopen, language, kind):  # noqa: F811
    speech(core, 5, language)
    configure(core, server, batch_size=2)
    lines = source(core, video, language).lines
    if kind == 'refinement' and not core.translation_queue():
        core.request_refinement(video)
    first = core.process_next_translation()
    assert (first.kind, first.state, first.completed_lines, first.total_lines) == (kind, 'queued', 2, 5)
    assert set(core.translation_line_providers(video).values()) == {API_PROVIDER, None}

    # 다시 켜도 저장한 줄부터 잇는다.
    core = reopen()
    assert finish(core)[-1].state == 'completed'
    assert [len(targets(request)) for request in server.requests] == [2, 2, 1]
    assert {json.loads(request[3])['model'] for request in server.requests} == {'local-model'}
    assert [line.text for line in core.translation(video).lines] == [f'API {line.text}' for line in lines]
    assert core.translation_line_providers(video) == {line.id: API_PROVIDER for line in lines}
    assert core.cli.calls == []


def test_onscreen_translation_runs_and_records_provider(core, video, media, server):  # noqa: F811
    configure(core, server, batch_size=2)
    lines = read_screen(core, media, video)
    results = finish(core)
    assert [(entry.source, entry.state) for entry in results] == [(ONSCREEN, 'queued'), (ONSCREEN, 'completed')]
    assert [line.text for line in core.translation(video, source=ONSCREEN).lines] == [f'API {line.text}' for line in lines]
    assert core.translation_line_providers(video, source=ONSCREEN) == {line.id: API_PROVIDER for line in lines}


@pytest.mark.parametrize('preset', [item for item in API_PRESETS if item.base_url], ids=lambda item: item.id)
def test_presets_save_with_their_own_address(core, preset):
    values = dict(preset=preset.id, base_url=preset.base_url, model='model')
    if preset.requires_key:
        with pytest.raises(ValueError, match='API 키가 필요'):
            core.save_translation_api_settings(**values)
        assert not core.translation_api_settings()['saved']
        with pytest.raises(ValueError, match='https://여야'):
            core.save_translation_api_settings(**{**values, 'base_url': preset.base_url.replace('https', 'http')},
                                               api_key=KEY)
        core.save_translation_api_settings(**values, api_key=KEY)
    else:
        core.save_translation_api_settings(**values)
    saved = core.translation_api_settings()
    assert (saved['preset'], saved['base_url'], saved['model']) == (preset.id, preset.base_url, 'model')
    assert saved['key'] == (dict(server=saved['server'], masked='****1234') if preset.requires_key else None)
    assert saved['local'] is not preset.requires_key and saved['base_url'].startswith(saved['server'])


@pytest.mark.parametrize('changes', [
    dict(preset='unknown'), dict(preset=None), dict(base_url=''), dict(base_url='http://192.168.0.2:11434'),
    dict(model=''), dict(model=' '), dict(model='a\nb'), dict(model=None), dict(model='m' * 301),
    *(dict(request_interval=value) for value in (-0.1, float('nan'), float('inf'), 601, '1', None, True)),
    *(dict(batch_size=value) for value in (0, -1, 201, 1.5, '80', None, True)),
])
def test_invalid_settings_are_rejected_and_keep_the_saved_ones(core, server, changes):  # noqa: F811
    configure(core, server, request_interval=1.5, batch_size=30)
    before = core.translation_api_settings()
    with pytest.raises(ValueError):
        configure(core, server, **changes)
    assert core.translation_api_settings() == before


@pytest.mark.parametrize('model', ['~openai/gpt-latest', 'qwen2.5@q4_k_m', '/models/my llama.gguf', '한국어-모델'])
def test_server_specific_model_ids_are_accepted(core, server, model):  # noqa: F811
    configure(core, server, model=model)
    assert core.translation_api_settings()['model'] == model


def test_failed_key_save_keeps_previous_settings(core, server, reopen):  # noqa: F811
    configure(core, server)
    before = core.translation_api_settings()
    with pytest.raises(ApiKeyStoreError):
        reopen(FailingProtector()).save_translation_api_settings(
            preset='openai', base_url='https://api.openai.com/v1', model='other', api_key=KEY)
    assert core.translation_api_settings() == before


def test_key_is_masked_and_never_sent_to_another_server(core, video, server, second_server):  # noqa: F811
    second_server.default = translated
    speech(core, 3)
    configure(core, server, api_key=KEY, batch_size=1)
    source(core, video)
    core.process_next_translation()
    assert server.requests[0][2]['Authorization'] == f'Bearer {KEY}'
    settings = core.translation_api_settings()
    first = dict(server=settings['server'], masked='****1234')
    assert settings['key'] == first and KEY not in json.dumps(settings)
    assert not any(KEY.encode() in path.read_bytes() for path in core.database.parent.rglob('*') if path.is_file())

    # 새 키 없이 서버만 바꾼다. 진행 중인 작업도 옛 키를 새 서버로 보내지 않는다.
    configure(core, second_server, batch_size=1)
    core.process_next_translation()
    assert 'Authorization' not in second_server.requests[0][2]
    settings = core.translation_api_settings()
    assert settings['key'] == first and settings['server'] != first['server']

    # 원래 서버로 돌아오면 저장한 키를 다시 쓴다. 지우면 다음 요청부터 보내지 않는다.
    configure(core, server, batch_size=1)
    server.responses.append(models('local-model'))
    assert core.check_translation_api().status == 'connected'
    assert server.requests[-1][2]['Authorization'] == f'Bearer {KEY}'
    core.delete_translation_api_key()
    assert core.process_next_translation().state == 'completed'
    assert 'Authorization' not in server.requests[-1][2]


def test_unset_settings_fail_with_guidance_instead_of_using_another_provider(core, video):
    core.set_translation_cli(API_PROVIDER)
    source(core, video)
    result = core.process_next_translation()
    assert (result.state, result.error) == ('failed', '범용 API 설정이 없습니다. 설정에서 Base URL과 모델을 저장하세요.')
    assert core.cli.calls == []


def test_server_failure_fails_without_switching_provider_and_keeps_saved_lines(core, video, server):  # noqa: F811
    configure(core, server, batch_size=2)
    source(core, video)
    core.process_next_translation()
    server.default = (500, {'Retry-After': '0'}, {'error': {'message': 'down'}})
    result = core.process_next_translation()
    assert (result.state, result.completed_lines, result.retry_at) == ('failed', 2, None)
    assert 'API 서버 오류' in result.error
    assert not core.translation_ready() and core.cli.calls == []


def test_timed_out_batches_shrink_until_the_server_can_answer(core, video, server):  # noqa: F811
    server.default = lambda request: (408, {}, {}) if len(targets(request)) > 10 else translated(request)
    speech(core, 40)
    configure(core, server, batch_size=40)
    source(core, video)
    result = core.process_next_translation()
    assert (result.state, result.completed_lines) == ('queued', 10)
    assert [len(targets(request)) for request in server.requests] == [40, 20, 10]


def test_saving_another_server_releases_the_previous_limit_hold(core, video, server, second_server):  # noqa: F811
    server.default = (429, {'Retry-After': '0'}, {'error': {'message': 'slow down'}})
    second_server.default = translated
    configure(core, server)
    source(core, video)
    held = core.process_next_translation()
    assert held.state == 'held' and held.retry_at and '구독' not in held.error
    assert not core.translation_ready()
    configure(core, second_server)
    assert core.process_next_translation().state == 'completed'


@pytest.mark.parametrize('failure', [429, 500])
def test_changing_server_during_a_retry_wait_continues_on_the_new_server(core, video, server, second_server, failure):  # noqa: F811
    failed = Event()

    def fail(request):
        failed.set()
        return failure, {'Retry-After': '1'}, {}
    server.default, second_server.default = fail, translated
    configure(core, server, api_key=KEY)
    source(core, video)
    with ThreadPoolExecutor() as pool:
        running = pool.submit(core.process_next_translation)
        assert failed.wait(5)
        configure(core, second_server, model='second-model')
        result = running.result(10)
    assert (result.state, result.error) == ('queued', None)
    assert len(server.requests) == 1
    assert finish(core)[-1].state == 'completed'
    assert json.loads(second_server.requests[0][3])['model'] == 'second-model'


@pytest.mark.parametrize('failure,change', [(401, 'key'), (404, 'server')])
def test_failure_of_replaced_settings_is_retried_with_the_new_ones(core, video, server, second_server, failure, change):  # noqa: F811
    second_server.default = translated

    def change_then_fail(request):
        server.default = translated
        if change == 'key':
            configure(core, server, api_key='replacement-key-5678')
        else:
            configure(core, second_server)
        return failure, {}, {}
    server.default = change_then_fail
    configure(core, server, api_key=KEY)
    source(core, video)
    result = core.process_next_translation()
    assert (result.state, result.error) == ('queued', None)
    assert finish(core)[-1].state == 'completed'
    if change == 'key':
        assert server.requests[-1][2]['Authorization'] == 'Bearer replacement-key-5678'
    else:
        assert len(second_server.requests) == 1


def test_unreadable_key_blocks_remote_but_not_local_servers(core, video, server, reopen):  # noqa: F811
    configure(core, server, api_key=KEY)
    core.save_translation_api_settings(preset='openai', base_url='https://api.openai.com/v1', model='m', api_key=KEY)
    core = reopen(FailingProtector())  # 데이터 폴더를 다른 Windows 사용자로 옮긴 상태
    settings = core.translation_api_settings()
    assert settings['key'] is None and '다시 등록' in settings['key_error']
    assert core.check_translation_api().status == 'api_key_storage'
    configure(core, server)
    source(core, video)
    assert core.process_next_translation().state == 'completed'
    assert 'Authorization' not in server.requests[-1][2]


def test_minimum_interval_spaces_every_request(core, video, server):  # noqa: F811
    server.default = lambda request: ((500, {'Retry-After': '0'}, {}) if len(server.requests) == 2
                                      else translated(request))
    speech(core, 3)
    configure(core, server, batch_size=1, request_interval=0.4)
    source(core, video)
    started = time.monotonic()
    assert finish(core)[-1].state == 'completed'
    assert len(server.requests) == 4  # 재시도도 한 번의 요청이다.
    assert time.monotonic() - started >= 3 * 0.4


@pytest.mark.parametrize('action,state,requests', [('stop', 'queued', 1), ('shorten', 'completed', 2)])
def test_interval_wait_ends_when_stopped_or_shortened(core, video, server, action, state, requests):  # noqa: F811
    speech(core, 2)
    configure(core, server, batch_size=1, request_interval=600)
    source(core, video)
    core.process_next_translation()
    act = {'stop': core.stop_translation_processing, 'shorten': lambda: configure(core, server, batch_size=1)}[action]
    timer = Timer(0.2, act)
    timer.start()
    started = time.monotonic()
    result = core.process_next_translation()
    assert time.monotonic() - started < 5
    timer.join()
    assert (result.state, len(server.requests)) == (state, requests)


@pytest.mark.parametrize('response,status,names', [
    (models('b', 'a'), 'connected', ('b', 'a')),
    ((401, {}, {'error': {'message': f'bad {KEY}'}}), 'api_key_rejected', ()),
    ((404, {}, {}), 'models_unsupported', ()),
])
def test_connection_check_distinguishes_results_without_saving(core, server, second_server, response, status, names):  # noqa: F811
    configure(core, second_server, request_interval=600)
    before = core.translation_api_settings()
    server.default = response
    result = core.check_translation_api(base_url=server.url, api_key=KEY)
    assert (result.status, result.models) == (status, names)
    assert KEY not in repr(result)
    assert server.requests[0][:2] == ('GET', '/v1/models')
    assert server.requests[0][2]['Authorization'] == f'Bearer {KEY}'
    assert core.translation_api_settings() == before and second_server.requests == []


def test_connection_check_reports_missing_and_invalid_input(core):
    with pytest.raises(ValueError, match='Base URL'):
        core.check_translation_api()
    with pytest.raises(ValueError, match='https://여야'):
        core.check_translation_api(base_url='http://example.com')
    assert core.check_translation_api(base_url='https://example.com').status == 'api_key_missing'


def test_choosing_the_api_saves_both_parts_or_nothing(core, server):  # noqa: F811
    clis = ['codex', 'claude', 'antigravity']
    settings = core.translation_settings()
    assert [p['id'] for p in settings['providers']] == [*clis, API_PROVIDER, 'gemma_local']
    assert [s['provider'] for s in settings['selections']] == clis
    before = core.translation_api_settings()
    api = dict(preset='custom', base_url=server.url, model='m')
    invalid = [{**s, 'model': 'no spaces'} for s in settings['selections']]
    for selections, changes, message in ((settings['selections'], dict(model=''), '모델 ID를 입력'),
                                         (invalid, {}, '모델 ID 형식')):
        with pytest.raises(ValueError, match=message):
            core.save_translation_settings(API_PROVIDER, selections, {**api, **changes})
        assert (core.translation_cli, core.translation_api_settings()) == ('codex', before)
    core.save_translation_settings(API_PROVIDER, settings['selections'], api)
    saved = core.translation_api_settings()
    assert (core.translation_cli, saved['model']) == (API_PROVIDER, 'm')
    core.save_translation_settings('claude', settings['selections'])
    assert (core.translation_cli, core.translation_api_settings()) == ('claude', saved)


@pytest.fixture
def controls(qapp, core):
    from PySide6.QtWidgets import QMainWindow
    from my_video_manager.translation_controls import TranslationControls
    host = QMainWindow()
    host.core, host.player = core, None
    controls = TranslationControls(host)
    controls.timer.stop()
    yield controls
    controls.shutdown()
    host.deleteLater()


def test_background_check_reports_on_the_window_thread_and_drops_cancelled_results(controls, server):  # noqa: F811
    from threading import current_thread, main_thread
    from qt_wait import wait_for
    results = []

    def done(result, error):
        assert current_thread() is main_thread()
        results.append((result and result.models, error))
    server.default = models('one')
    controls.check_api(done, base_url=server.url)
    wait_for(lambda: not controls.api_checks)
    assert results == [(('one',), '')]
    controls.check_api(done, base_url='http://example.com')
    wait_for(lambda: not controls.api_checks)
    assert len(results) == 2 and results[1][0] is None and 'https://여야' in results[1][1]

    # 결과가 이미 도착해 전달만 남았어도 취소하면 버린다.
    late = controls.check_api(done, base_url=server.url)
    assert late.wait(5000)
    late.cancel()
    # 취소한 확인이 아직 끝나지 않았어도 새 확인을 시작한다.
    server.default = 'hang'
    stuck = controls.check_api(done, base_url=server.url)
    wait_for(lambda: len(server.requests) == 3)
    stuck.cancel()
    server.default = models('two')
    controls.check_api(done, base_url=server.url)
    wait_for(lambda: not controls.api_checks)
    assert results[2:] == [(('two',), '')]


def test_running_check_stops_with_the_app(controls, server):  # noqa: F811
    from qt_wait import wait_for
    results = []
    server.default = 'hang'
    controls.check_api(lambda *result: results.append(result), base_url=server.url)
    wait_for(lambda: len(server.requests) == 1)
    controls.shutdown()
    assert server.disconnected.wait(5)
    wait_for(lambda: not controls.api_checks)
    assert results == []

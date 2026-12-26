"""Gemma 로컬 번역의 설정·대기열·받아쓰기와의 GPU 교대·종료를 공개 코어 API와 가짜 llama-server로 검증한다."""
from datetime import datetime, timezone
import json
from pathlib import Path
from threading import Event, Thread

import pytest

from my_video_manager.core import AppCore
from my_video_manager.gemma_assets import GemmaAssets
from my_video_manager.llama_server import LlamaServer
from my_video_manager.runtime_assets import GEMMA_PRESETS
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation_models import CLI_PROVIDERS, GEMMA_PROVIDER
from my_video_manager.translation_source import ONSCREEN
from test_gemma_assets import channel, preset, runtime  # noqa: F401
from test_llama_server import FAKE, PYTHON, eventually, refuses_connections
from test_onscreen_subtitles import FakeMedia, FakeOcr
from test_onscreen_translation import read_screen
from test_translation import Transcriber, Translator, finish, source
from wait_helpers import CHILD_READY_TIMEOUT

LIGHT, BALANCED = GEMMA_PRESETS[0].id, GEMMA_PRESETS[1].id
SETTINGS = dict(model=LIGHT, device='cpu', batch_size=2, context_size=8192, temperature=0.3)


class WaitingTranscriber(Transcriber):
    """시작을 알리고, 막아 두었으면 풀 때까지 기다린다."""

    def __init__(self):
        self.started, self.release = Event(), Event()
        self.release.set()

    def transcribe(self, *args, **kwargs):
        self.started.set()
        assert self.release.wait(CHILD_READY_TIMEOUT)
        return self.result


class Setup:
    """가짜 파일을 받아 둔 코어. mode를 바꾸면 다음에 켜는 서버부터 그렇게 동작한다."""

    def __init__(self, tmp_path, channel):  # noqa: F811
        self.data, self.record, self.mode = tmp_path / 'data', tmp_path / 'requests.jsonl', 'ready'
        self.media, self.detected = FakeMedia(), []
        self.assets = GemmaAssets(self.data, presets=tuple(preset(channel, id=item.id) for item in GEMMA_PRESETS),
                                  runtimes=tuple(runtime(channel, version=name, backend=name)
                                                 for name in ('cuda', 'vulkan', 'cpu')))
        self.server = LlamaServer(start_seconds=CHILD_READY_TIMEOUT, gpu_settle_seconds=0.2, command=self.command)
        self.transcriber, self.cli = WaitingTranscriber(), Translator()
        self.core = AppCore(media=self.media, clock=lambda: datetime(2026, 12, 26, tzinfo=timezone.utc),
                            database=self.data / 'library.sqlite3', transcriber=self.transcriber, translator=self.cli,
                            ocr_engine=FakeOcr(('en',)), gemma_assets=self.assets, llama_server=self.server)
        self.core.gemma._detect = self.detect
        for name in 'ab':
            path = tmp_path / f'{name}.mkv'
            path.write_bytes(name.encode())
            self.core.add_file(path)
        self.video, self.other = (video.id for video in self.core.videos())
        self.gpu = 'cuda'

    def detect(self, choice, cancellation=None):
        self.detected.append(choice)
        return self.gpu

    def command(self, config, port):
        return [PYTHON, str(FAKE), str(port), self.mode, str(self.record)]

    def use(self, *, install=('model', 'cpu'), **changes):
        for name in install:
            self.assets.install_model(LIGHT) if name == 'model' else self.assets.install_runtime(name)
        self.core.gemma.save(**{**SETTINGS, **changes})
        self.core.set_translation_cli(GEMMA_PROVIDER)

    def speech(self, count, language='en'):
        self.transcriber.result = TranscriberResult(
            language, tuple(TranscriptSegment(i, i + 1, f'Line {i}') for i in range(count)), model='test')

    @property
    def requests(self):
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding='utf-8').splitlines()]


@pytest.fixture
def app(tmp_path, channel):  # noqa: F811
    setup = Setup(tmp_path, channel)
    yield setup
    setup.transcriber.release.set()
    setup.core.close()


def background(work):
    results = []
    thread = Thread(target=lambda: results.append(work()), daemon=True)
    thread.start()
    return thread, results


@pytest.mark.parametrize('language, kind', [('en', 'translation'), ('ko', 'refinement')])
def test_queue_completes_through_one_local_server_and_records_the_provider(app, language, kind):
    app.speech(5, language)
    app.use()
    lines = source(app.core, app.video, language).lines
    results = finish(app.core)
    assert [(entry.kind, entry.state, entry.completed_lines) for entry in results] == [
        (kind, 'queued', 2), (kind, 'queued', 4), (kind, 'completed', 5)]
    assert [line.text for line in app.core.translation(app.video).lines] == [f'Gemma {line.text}' for line in lines]
    assert app.core.translation_line_providers(app.video) == {line.id: GEMMA_PROVIDER for line in lines}
    assert [request['lines'] for request in app.requests] == [2, 2, 1]
    assert len({request['pid'] for request in app.requests}) == 1
    first = app.requests[0]
    assert (first['path'], first['authorization'], first['temperature']) == ('/v1/chat/completions', None, 0.3)
    assert app.cli.calls == []


def test_onscreen_translation_uses_the_local_server(app):
    app.use()
    lines = read_screen(app.core, app.media, app.video)
    results = finish(app.core)
    assert (results[-1].source, results[-1].state) == (ONSCREEN, 'completed')
    assert app.core.translation_line_providers(app.video, source=ONSCREEN) == {line.id: GEMMA_PROVIDER for line in lines}


@pytest.mark.parametrize('install, device, message', [
    ((), 'cpu', 'Gemma 로컬 모델이 준비되지 않았습니다'), (('cpu',), 'cpu', 'Gemma 로컬 모델이 준비되지 않았습니다'),
    (('model',), 'cpu', 'Gemma 로컬 실행 파일이 준비되지 않았습니다'),
    (('model', 'cpu'), 'vulkan', 'Gemma 로컬 실행 파일이 준비되지 않았습니다'),
    (('model',), 'auto', 'Gemma 로컬 실행 파일이 준비되지 않았습니다')])
def test_missing_files_fail_with_guidance(app, install, device, message):
    app.use(install=install, device=device)
    source(app.core, app.video)
    result = app.core.process_next_translation()
    assert result.state == 'failed' and message in result.error
    assert app.server.running is None and app.cli.calls == []


@pytest.mark.parametrize('gpu, installed, expected', [
    ('cuda', ('cuda', 'vulkan', 'cpu'), 'cuda'), ('vulkan', ('cuda', 'vulkan', 'cpu'), 'vulkan'),
    ('cpu', ('cuda', 'cpu'), 'cpu'), ('cuda', ('cpu',), 'cpu')])
def test_auto_device_uses_the_fastest_installed_runtime_and_detects_once(app, gpu, installed, expected):
    app.gpu = gpu
    app.use(install=('model', *installed), device='auto')
    source(app.core, app.video)
    assert finish(app.core)[-1].state == 'completed'
    assert app.server.running.backend == expected and app.detected == ['auto']


def test_transcription_takes_the_gpu_and_translation_resumes_after_it(app):
    app.mode = 'hang'
    app.use(install=('model', 'cuda'), device='cuda')
    source(app.core, app.video)
    translating, first = background(app.core.process_next_translation)
    eventually(lambda: app.requests)
    server = app.server._server
    app.mode = 'ready'
    app.transcriber.started.clear()
    app.transcriber.release.clear()
    app.core.request_subtitles(app.other, None)
    transcribing, _ = background(app.core.process_next_subtitle)
    assert app.transcriber.started.wait(CHILD_READY_TIMEOUT)
    # 받아쓰기가 GPU를 쓰기 시작한 때에는 서버가 이미 끝나 있다.
    assert server.process.poll() is not None and refuses_connections(server)
    translating.join(CHILD_READY_TIMEOUT)
    assert [entry.state for entry in first] == ['queued']  # 끊긴 묶음은 실패가 아니다.

    waiting, second = background(app.core.process_next_translation)
    waiting.join(0.5)
    assert second == [] and app.server.running is None
    app.transcriber.release.set()
    transcribing.join(CHILD_READY_TIMEOUT)
    waiting.join(CHILD_READY_TIMEOUT)
    assert second[0].completed_lines == 2
    assert finish(app.core)[-1].state == 'completed'
    assert app.core.translation(app.video) and app.core.translation(app.other)


def test_cpu_translation_and_transcription_run_together(app):
    app.use()
    source(app.core, app.video)
    app.core.process_next_translation()
    pid = app.requests[0]['pid']
    app.transcriber.started.clear()
    app.transcriber.release.clear()
    app.core.request_subtitles(app.other, None)
    transcribing, _ = background(app.core.process_next_subtitle)
    assert app.transcriber.started.wait(CHILD_READY_TIMEOUT)
    assert app.core.process_next_translation().completed_lines == 4
    assert {request['pid'] for request in app.requests} == {pid}
    app.transcriber.release.set()
    transcribing.join(CHILD_READY_TIMEOUT)


@pytest.mark.parametrize('end', ['stop_translation_processing', 'close'])
def test_ending_the_app_during_a_request_leaves_no_server(app, end):
    app.mode = 'hang'
    app.use()
    source(app.core, app.video)
    translating, results = background(app.core.process_next_translation)
    eventually(lambda: app.requests)
    server = app.server._server
    getattr(app.core, end)()
    assert server.process.poll() is not None and refuses_connections(server)
    translating.join(CHILD_READY_TIMEOUT)
    assert not translating.is_alive() and app.server.running is None
    if end == 'stop_translation_processing':
        assert app.core.process_next_translation() is None and app.server.running is None


def test_changed_model_settings_restart_an_interrupted_batch(app):
    app.mode = 'hang'
    app.use()
    app.assets.install_model(BALANCED)
    source(app.core, app.video)
    translating, results = background(app.core.process_next_translation)
    eventually(lambda: app.requests)
    app.mode = 'ready'
    app.core.gemma.save(**{**SETTINGS, 'model': BALANCED})
    translating.join(CHILD_READY_TIMEOUT)
    assert [entry.state for entry in results] == ['queued']
    assert finish(app.core)[-1].state == 'completed'
    assert app.requests[-1]['model'] == BALANCED


def test_changing_only_the_batch_or_temperature_keeps_the_server(app):
    app.use()
    source(app.core, app.video)
    app.core.process_next_translation()
    app.core.gemma.save(**{**SETTINGS, 'batch_size': 1, 'temperature': 1})
    result = app.core.process_next_translation()
    assert (result.state, result.completed_lines) == ('queued', 3)
    assert [(request['lines'], request['temperature']) for request in app.requests] == [(2, 0.3), (1, 1)]
    assert len({request['pid'] for request in app.requests}) == 1


def test_context_overflow_shrinks_the_batch(app):
    app.mode = 'small-context'
    app.speech(24)
    app.use(batch_size=24)
    source(app.core, app.video)
    result = app.core.process_next_translation()
    assert (result.state, result.completed_lines) == ('queued', 10)
    assert app.requests[-1]['lines'] == 10


def test_crashed_server_fails_with_its_last_output(app):
    app.mode = 'die'
    app.use()
    source(app.core, app.video)
    result = app.core.process_next_translation()
    assert result.state == 'failed' and 'Gemma 로컬 번역 서버' in result.error
    assert 'device lost' in result.error_detail
    app.mode = 'ready'
    app.core.request_translation(app.video)
    assert finish(app.core)[-1].state == 'completed'


def test_server_that_cannot_load_the_model_fails_with_guidance(app):
    app.mode = 'crash'
    app.use()
    source(app.core, app.video)
    result = app.core.process_next_translation()
    assert result.state == 'failed' and 'failed to load model' in result.error_detail


def test_removing_the_running_model_stops_the_server_first(app):
    app.use()
    source(app.core, app.video)
    app.core.process_next_translation()
    server = app.server._server
    app.core.gemma.remove_model(LIGHT)
    assert server.process.poll() is not None and app.assets.model(LIGHT) is None
    assert app.core.process_next_translation().state == 'failed'


def test_removing_an_unused_model_keeps_the_server(app):
    app.use()
    app.assets.install_model(BALANCED)
    source(app.core, app.video)
    app.core.process_next_translation()
    app.core.gemma.remove_model(BALANCED)
    assert app.assets.model(BALANCED) is None
    app.core.process_next_translation()
    assert len({request['pid'] for request in app.requests}) == 1


def test_changes_made_while_detecting_the_device_are_not_missed(app):
    app.use(install=('model', 'cuda'), device='auto')
    app.assets.install_model(BALANCED)
    source(app.core, app.video)
    detect = app.core.gemma._detect

    def change_during_detection(*args, **kwargs):
        app.core.gemma.save(**{**SETTINGS, 'model': BALANCED, 'device': 'auto'})
        app.core.gemma.remove_model(LIGHT)
        return detect(*args, **kwargs)

    app.core.gemma._detect = change_during_detection
    assert app.core.process_next_translation().state == 'queued'
    assert finish(app.core)[-1].state == 'completed'
    assert {request['model'] for request in app.requests} == {BALANCED}


def test_slow_answer_fails_with_local_guidance(app, monkeypatch):
    monkeypatch.setattr('my_video_manager.gemma_translation.RESPONSE_SECONDS', 0.3)
    app.mode = 'hang'
    app.use()
    source(app.core, app.video)
    result = app.core.process_next_translation()
    assert result.state == 'failed' and 'Gemma 로컬 번역이 너무 오래' in result.error


def test_local_gguf_file_is_used_without_copying(app, tmp_path):
    path = tmp_path / '내 모델.gguf'
    path.write_bytes(b'GGUF local')
    app.use(install=('cpu',), model='file', path=str(path))
    assert app.core.gemma.snapshot()['path'] == str(path.resolve())
    source(app.core, app.video)
    assert finish(app.core)[-1].state == 'completed'
    assert app.requests[0]['model'] == '내 모델.gguf'
    assert not list(app.data.rglob('*.gguf'))
    path.unlink()
    app.core.request_translation(app.video)
    result = app.core.process_next_translation()
    assert result.state == 'failed' and '모델 파일이 없습니다' in result.error_detail


@pytest.mark.parametrize('changes', [
    dict(model='unknown'), dict(model=None), dict(model=[]), dict(model='file', path=''), dict(model='file', path='missing.gguf'),
    dict(device='metal'), dict(context_size=5000), dict(context_size='8192'),
    *(dict(batch_size=value) for value in (0, 81, 2.5, '24', None, True)),
    *(dict(temperature=value) for value in (-0.1, 2.1, float('nan'), '1', None, True))])
def test_invalid_settings_are_rejected_and_keep_the_saved_ones(app, changes):
    app.use()
    before = app.core.gemma.snapshot()
    with pytest.raises(ValueError):
        app.core.gemma.save(**{**SETTINGS, **changes})
    assert app.core.gemma.snapshot() == before


def test_settings_survive_reopening_and_broken_values_fall_back_to_defaults(app):
    defaults = app.core.gemma.snapshot()
    assert (defaults['batch_size'], defaults['device']) == (24, 'auto')
    app.use(device='vulkan', context_size=16384)
    again = AppCore(media=app.media, clock=datetime.now, database=app.core.database, gemma_assets=app.assets)
    saved = again.gemma.snapshot()
    assert (saved['device'], saved['context_size'], saved['batch_size']) == ('vulkan', 16384, 2)
    assert [item['installed'] for item in saved['presets']] == [True, False, False]
    assert {item['backend']: item['installed'] for item in saved['runtimes']} == dict(cuda=False, vulkan=False, cpu=True)
    again.settings.set('translation.gemma', {'model': LIGHT, 'surprise': 1})
    assert {**again.gemma.snapshot(), 'presets': [], 'runtimes': []} == {**defaults, 'presets': [], 'runtimes': []}
    again.close()


def test_other_providers_never_start_a_local_server(app):
    app.use()
    app.core.set_translation_cli(CLI_PROVIDERS[0])
    source(app.core, app.video)
    assert finish(app.core)[-1].state == 'completed'
    assert app.requests == [] and app.cli.calls


def test_saving_does_not_wait_for_the_old_server_to_exit(app, monkeypatch):
    stopping, exited = Event(), Event()
    monkeypatch.setattr(app.core.gemma._server, 'stop', lambda: (stopping.set(), exited.wait(CHILD_READY_TIMEOUT)))
    try:
        app.core.gemma.save(**{**SETTINGS, 'context_size': 4096})
        assert stopping.wait(CHILD_READY_TIMEOUT) and not exited.is_set()
    finally:
        exited.set()

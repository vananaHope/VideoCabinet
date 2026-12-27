"""Gemma 로컬 런타임·모델의 내려받기·검증·취소·삭제와 로컬 GGUF 확인. 로컬 HTTP 서버만 쓴다."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import shutil
import sys
from threading import Event, Thread
import zipfile

import pytest

from my_video_manager import cuda_runtime
from my_video_manager.cuda_runtime import PreparationCancellation, SubtitlePreparation
from my_video_manager.gemma_assets import GemmaAssetError, GemmaAssets, check_gguf
from my_video_manager.llama_server import BACKENDS
from my_video_manager.runtime_assets import (GEMMA_PRESETS, LLAMA_RUNTIMES, DownloadAsset, GemmaPreset,
                                             LlamaRuntime)
from wait_helpers import CHILD_READY_TIMEOUT

MODEL = b'GGUF' + b'weights' * 400000


def archive(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as target:
        for name, content in files.items():
            target.writestr(name, content)
    return output.getvalue()


class Channel:
    """받을 파일을 주소와 함께 만들어 주는 로컬 서버."""

    def __init__(self, port):
        self.port, self.bodies, self.requests = port, {}, []

    def asset(self, name, body, **changes):
        self.bodies['/' + name] = body
        return DownloadAsset(**{'name': name, 'url': f'http://127.0.0.1:{self.port}/{name}',
                                'sha256': hashlib.sha256(body).hexdigest(), 'size': len(body), **changes})


@pytest.fixture
def channel():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state.requests.append(self.path)
            body = state.bodies[self.path]
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    state = Channel(server.server_port)
    Thread(target=server.serve_forever, daemon=True).start()
    yield state
    server.shutdown()
    server.server_close()


def preset(channel, body=MODEL, *, revision='r1', id='light', **changes):
    return GemmaPreset(id, '경량', channel.asset(f'{id}-{revision}.gguf', body, **changes), revision, 6, 8)


def runtime(channel, *, version='1', backend='cuda'):
    server = archive({'llama-server.exe': b'server' + version.encode(), 'ggml.dll': b'ggml', 'LICENSE': b'MIT',
                      'llama-bench.exe': b'not used'})
    return LlamaRuntime(backend, (channel.asset(f'llama-{version}.zip', server),
                                  channel.asset(f'cudart-{version}.zip', archive({'cublas64_12.dll': b'cuda' * 1000}))))


def test_catalog_pins_every_official_file():
    assert [item.backend for item in LLAMA_RUNTIMES] == list(BACKENDS)
    assert [item.id for item in GEMMA_PRESETS] == ['light', 'balanced', 'quality']
    assert [item.model.size for item in GEMMA_PRESETS] == sorted(item.model.size for item in GEMMA_PRESETS)
    assets = [asset for item in LLAMA_RUNTIMES for asset in item.assets] + [item.model for item in GEMMA_PRESETS]
    assert len({asset.sha256 for asset in assets}) == len(assets)
    for asset in assets:
        assert re.fullmatch('[0-9a-f]{64}', asset.sha256) and asset.url.endswith('/' + asset.name)
        assert asset.size > 20_000_000
    for item in LLAMA_RUNTIMES:
        assert all(re.match(r'https://github\.com/ggml-org/llama\.cpp/releases/download/b\d+/', asset.url)
                   for asset in item.assets)
    for item in GEMMA_PRESETS:
        # 브랜치 이름이면 파일이 바뀌어 받기가 실패한다.
        assert re.fullmatch('[0-9a-f]{40}', item.revision) and f'/resolve/{item.revision}/' in item.model.url
        assert item.model.size < min(item.vram_gb, item.ram_gb) * 1_000_000_000


def files(directory):
    return sorted(path.relative_to(directory).as_posix() for path in directory.rglob('*')
                  if path.is_file() and path.suffix != '.lock')


def test_model_download_verifies_publishes_reports_and_is_reused(tmp_path, channel):
    item = preset(channel)
    assets = GemmaAssets(tmp_path, presets=(item,))
    assert assets.model('light') is None
    reports = []
    path = assets.install_model('light', progress=reports.append)
    assert path == tmp_path.resolve() / 'models/gemma/light-r1/light-r1.gguf' and path.read_bytes() == MODEL
    assert files(tmp_path) == ['models/gemma/light-r1/light-r1.gguf', 'models/gemma/light-r1/ready.json']
    assert [report.phase for report in reports if report.completed == 0] == ['download', 'verify']
    received = [report.overall_completed for report in reports]
    assert received == sorted(received) and received[0] == 0 and received[-1] == len(MODEL)
    assert {report.overall_total for report in reports} == {len(MODEL)}
    again = GemmaAssets(tmp_path, presets=(item,))
    assert again.model('light') == path and again.install_model('light') == path
    assert len(channel.requests) == 1


def test_runtime_is_built_from_all_archives_without_unused_programs(tmp_path, channel):
    item = runtime(channel)
    assets = GemmaAssets(tmp_path, runtimes=(item,))
    assert assets.runtime('cuda') is None
    reports = []
    executable = assets.install_runtime('cuda', progress=reports.append)
    folder = tmp_path.resolve() / 'runtime/llama' / f'cuda-{item.assets[0].sha256}'
    assert executable == folder / 'llama-server.exe' and assets.runtime('cuda') == executable
    assert files(folder) == ['LICENSE', 'cublas64_12.dll', 'ggml.dll', 'llama-server.exe', 'ready.json']
    assert (folder / 'cublas64_12.dll').read_bytes() == b'cuda' * 1000
    assert reports[-1].overall_completed == reports[-1].overall_total == sum(asset.size for asset in item.assets)
    assert (reports[-1].file_index, reports[-1].file_count) == (2, 2)


def test_hash_mismatch_leaves_nothing_behind(tmp_path, channel):
    assets = GemmaAssets(tmp_path, presets=(preset(channel, sha256='0' * 64),))
    with pytest.raises(GemmaAssetError) as raised:
        assets.install_model('light')
    assert raised.value.kind == 'hash_mismatch'
    assert files(tmp_path) == [] and assets.model('light') is None


@pytest.mark.parametrize('phase', ['download', 'verify'])
@pytest.mark.parametrize('kind', ['cancelled', 'interrupted'])
def test_cancel_removes_partial_and_the_next_try_succeeds(tmp_path, channel, phase, kind):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),))
    cancellation = PreparationCancellation()

    def cancel(report):
        if report.phase == phase and report.completed:
            cancellation.set() if kind == 'cancelled' else cancellation.interrupt()

    with pytest.raises(GemmaAssetError) as raised:
        assets.install_model('light', cancellation=cancellation, progress=cancel)
    assert raised.value.kind == kind
    assert files(tmp_path) == [] and assets.model('light') is None
    assert assets.install_model('light').read_bytes() == MODEL


def test_disk_space_is_checked_before_downloading(tmp_path, channel, monkeypatch):
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(cuda_runtime.shutil, 'disk_usage', lambda path: usage._replace(free=len(MODEL) - 1))
    assets = GemmaAssets(tmp_path, presets=(preset(channel),))
    with pytest.raises(GemmaAssetError) as raised:
        assets.install_model('light')
    assert raised.value.kind == 'disk_full'
    assert channel.requests == [] and files(tmp_path) == []


def test_new_revision_replaces_the_old_one_only_after_it_is_ready(tmp_path, channel):
    old, other = preset(channel, revision='a' * 40), preset(channel, b'GGUFother', id='quality')
    GemmaAssets(tmp_path, presets=(old, other)).install_model('light')
    GemmaAssets(tmp_path, presets=(old, other)).install_model('quality')
    root = tmp_path / 'models/gemma'
    broken = GemmaAssets(tmp_path, presets=(preset(channel, b'GGUFnew', revision='r2', sha256='0' * 64), other))
    with pytest.raises(GemmaAssetError):
        broken.install_model('light')
    assert (root / f'light-{old.revision}' / old.model.name).is_file()
    current = GemmaAssets(tmp_path, presets=(preset(channel, b'GGUFnew', revision='r2'), other))
    assert current.model('light') is None  # 고정값이 바뀌면 다시 받아야 한다.
    assert current.install_model('light').read_bytes() == b'GGUFnew'
    assert sorted(path.name for path in root.iterdir() if path.is_dir()) == ['light-r2', 'quality-r1']


def test_remove_deletes_every_revision_of_that_item_only(tmp_path, channel):
    light, quality, server = preset(channel), preset(channel, b'GGUFother', id='quality'), runtime(channel)
    assets = GemmaAssets(tmp_path, presets=(light, quality), runtimes=(server,))
    assets.install_model('light')
    kept = assets.install_model('quality')
    assets.install_runtime('cuda')
    leftover = tmp_path / 'models/gemma' / ('light-' + '0' * 40 + '.partial')
    leftover.mkdir()
    (leftover / 'light.gguf.part').write_bytes(b'x')
    assets.remove_model('light')
    assets.remove_model('light')  # 없어도 된다.
    assert assets.model('light') is None and assets.model('quality') == kept
    assert not leftover.exists() and assets.runtime('cuda')
    assets.remove_runtime('cuda')
    assert assets.runtime('cuda') is None and files(tmp_path / 'runtime') == []


def test_install_and_remove_keep_unmanaged_folders_with_similar_names(tmp_path, channel):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),), runtimes=(runtime(channel),))
    keep = [tmp_path / 'models/gemma/light-personal/mine.gguf',
            tmp_path / 'runtime/llama/cuda-test.partial/notes.txt']
    for path in keep:
        path.parent.mkdir(parents=True)
        path.write_bytes(b'personal')
    assets.install_model('light')
    assets.install_runtime('cuda')
    assets.remove_model('light')
    assets.remove_runtime('cuda')
    assert all(path.read_bytes() == b'personal' for path in keep)


def test_remove_does_not_delete_ready_file_through_directory_link(tmp_path, channel):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),))
    original = tmp_path / 'elsewhere'
    original.mkdir()
    marker = original / 'ready.json'
    marker.write_text('keep')
    link = tmp_path / 'models/gemma/light-r1'
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(original, target_is_directory=True)
    except OSError:
        pytest.skip('디렉터리 심볼릭 링크 권한 필요')
    assets.remove_model('light')
    assert marker.read_text() == 'keep'


@pytest.mark.parametrize('parent', ['models', 'models/gemma'])
@pytest.mark.parametrize('action', ['install_model', 'remove_model'])
def test_asset_changes_do_not_delete_external_data_through_parent_links(tmp_path, channel, parent, action):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),))
    outside = tmp_path / 'external'
    outside.mkdir()
    link = tmp_path / parent
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('디렉터리 심볼릭 링크 권한 필요')
    current = tmp_path / 'models/gemma/light-r1'
    current.mkdir(parents=True)
    personal = current / 'mine.gguf'
    personal.write_bytes(b'keep')
    with pytest.raises(GemmaAssetError) as raised:
        getattr(assets, action)('light')
    assert raised.value.kind == 'storage'
    assert personal.read_bytes() == b'keep'
    assert not (current.parent / '.light.lock').exists()


def test_another_model_can_be_removed_during_a_download(tmp_path, channel):
    assets = GemmaAssets(tmp_path, presets=(preset(channel), preset(channel, b'GGUFother', id='quality')))
    assets.install_model('quality')
    removed = []

    def remove_quality(report):
        if report.phase == 'download' and not removed:
            worker = Thread(target=lambda: (assets.remove_model('quality'), removed.append(True)), daemon=True)
            worker.start()
            worker.join(CHILD_READY_TIMEOUT)
            assert removed

    assert assets.install_model('light', progress=remove_quality).is_file()
    assert assets.model('quality') is None


@pytest.mark.parametrize('kind', ['model', 'runtime'])
def test_remove_retries_when_the_ready_marker_is_briefly_in_use(tmp_path, channel, monkeypatch, kind):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),), runtimes=(runtime(channel),))
    if kind == 'model':
        marker = assets.install_model('light').with_name('ready.json')
    else:
        marker = assets.install_runtime('cuda').with_name('ready.json')
    unlink = Path.unlink
    calls = []

    def busy_once(path, *args, **kwargs):
        if path == marker:
            calls.append(path)
            if len(calls) == 1:
                error = PermissionError('파일 사용 중')
                error.winerror = 32
                raise error
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', busy_once)
    if kind == 'model':
        assets.remove_model('light')
    else:
        assets.remove_runtime('cuda')
    assert len(calls) == 2 and not marker.parent.exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows는 열린 파일을 지우지 못한다')
def test_remove_recovers_when_windows_ready_marker_reader_closes(tmp_path, channel, monkeypatch):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),))
    marker = assets.install_model('light').with_name('ready.json')
    unlink = Path.unlink
    blocked = []

    def remove_then_release(path, *args, **kwargs):
        try:
            return unlink(path, *args, **kwargs)
        except PermissionError as error:
            assert path == marker
            blocked.append(error.winerror)
            reader.close()
            raise

    with marker.open('rb') as reader:
        monkeypatch.setattr(Path, 'unlink', remove_then_release)
        assets.remove_model('light')
    assert len(blocked) == 1 and not marker.parent.exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows는 열린 파일을 지우지 못한다')
def test_remove_of_a_file_in_use_fails_and_is_no_longer_ready(tmp_path, channel):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),))
    with assets.install_model('light').open('rb'):
        with pytest.raises(GemmaAssetError) as raised:
            assets.remove_model('light')
    assert raised.value.kind == 'storage' and assets.model('light') is None
    assets.remove_model('light')
    assert files(tmp_path) == []


def test_damaged_model_is_not_ready(tmp_path, channel):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),))
    path = assets.install_model('light')
    path.write_bytes(MODEL[:-1])
    assert assets.model('light') is None
    assert assets.install_model('light').read_bytes() == MODEL


@pytest.mark.parametrize('damage', ['list', 'missing_model', 'truncated'])
def test_invalid_ready_files_are_not_reused_and_can_be_repaired(tmp_path, channel, damage):
    assets = GemmaAssets(tmp_path, presets=(preset(channel),))
    path = assets.install_model('light')
    marker = path.with_name('ready.json')
    state = json.loads(marker.read_text(encoding='utf-8'))
    if damage == 'list':
        state['files'] = [path.name]
    elif damage == 'missing_model':
        path.rename(path.with_name('other.gguf'))
        state['files'] = {'other.gguf': len(MODEL)}
    else:
        path.write_bytes(b'GGUF')
        state['files'][path.name] = 4
    marker.write_text(json.dumps(state), encoding='utf-8')
    assert assets.model('light') is None
    assert assets.install_model('light').read_bytes() == MODEL
    assert assets.model('light') == path


def test_archive_without_the_server_is_rejected(tmp_path, channel):
    previous = GemmaAssets(tmp_path, runtimes=(runtime(channel, backend='cpu'),))
    installed = previous.install_runtime('cpu')
    before = files(tmp_path)
    item = LlamaRuntime('cpu', (channel.asset('x.zip', archive({'ggml.dll': b'only a library'})),))
    with pytest.raises(GemmaAssetError) as raised:
        GemmaAssets(tmp_path, runtimes=(item,)).install_runtime('cpu')
    assert raised.value.kind == 'invalid_archive'
    assert files(tmp_path) == before
    assert previous.runtime('cpu') == installed


def test_local_gguf_is_used_in_place(tmp_path):
    path = tmp_path / '내 모델.GGUF'
    path.write_bytes(MODEL)
    assert check_gguf(path) == path.resolve()


@pytest.mark.parametrize('name, content, kind', [
    ('missing.gguf', None, 'gguf_missing'), ('fake.gguf', b'PK\x03\x04', 'gguf_invalid'),
    ('empty.gguf', b'', 'gguf_invalid'), ('model.bin', MODEL, 'gguf_invalid')],
    ids=['missing', 'not_gguf', 'empty', 'extension'])  # 내용이 이름이 되면 Windows 환경 변수 길이를 넘어 작업자가 멈춘다.
def test_unusable_local_gguf_is_refused(tmp_path, name, content, kind):
    if content is not None:
        (tmp_path / name).write_bytes(content)
    with pytest.raises(GemmaAssetError) as raised:
        check_gguf(tmp_path / name)
    assert raised.value.kind == kind


def test_folder_is_not_a_model(tmp_path):
    with pytest.raises(GemmaAssetError) as raised:
        check_gguf(tmp_path)
    assert raised.value.kind == 'gguf_missing'


def test_downloading_a_model_does_not_look_like_interrupted_subtitle_preparation(tmp_path):
    (tmp_path / 'models/gemma/light-r1.partial').mkdir(parents=True)
    assert SubtitlePreparation(tmp_path).status()['kind'] == 'idle'

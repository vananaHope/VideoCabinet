"""설치 입력의 출처 검증·실패 복구와 배포 필수 자산 계약."""
from wait_helpers import CHILD_READY_TIMEOUT

import ast
import hashlib
import importlib
import io
import json
import os
import re
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.fixture
def packaging(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    return importlib.import_module('bundle_ffmpeg'), importlib.import_module('check_bundle')


def test_app_qt_imports_are_required_and_survive_bundle_pruning(packaging):
    root = Path(__file__).resolve().parents[1]
    modules = set()
    for path in [root / 'installer/entry.py', *(root / 'src/my_video_manager').rglob('*.py')]:
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names = ([f'PySide6.{alias.name}' for alias in node.names]
                         if node.module == 'PySide6' else [node.module])
            else:
                continue
            modules.update(name.split('.')[1] for name in names if name.startswith('PySide6.'))

    spec = ast.parse((root / 'installer/my-video-manager.spec').read_bytes())
    analysis, = [node for node in ast.walk(spec) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == 'Analysis']
    excludes, = [ast.literal_eval(kw.value) for kw in analysis.keywords if kw.arg == 'excludes']
    stripped, = [ast.literal_eval(node.value) for node in spec.body if isinstance(node, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == 'unused_qt' for t in node.targets)]
    assert 'QtSvg' in modules
    assert not set(excludes) & {'PySide6', *(f'PySide6.{name}' for name in modules)}
    required = {f'{name}.pyd' for name in modules} | {f'Qt6{name[2:]}.dll' for name in modules}
    checker = packaging[1]
    assert {f'PySide6/{name}' for name in required} <= set(checker.QT_BINARIES)
    binaries = {Path(path).name for path in checker.QT_BINARIES}
    assert not binaries.intersection(stripped)
    assert not any(name.lower().startswith(checker.UNUSED_QT_PREFIXES) for name in binaries)


@pytest.fixture
def ffmpeg(packaging, monkeypatch):
    module, _ = packaging
    monkeypatch.setattr(module, 'SHA256', hashlib.sha256(b'archive').hexdigest())
    monkeypatch.setattr(module.urllib.request, 'urlopen', lambda *a, **k: io.BytesIO(b'archive'))

    def extract(command, **kwargs):
        stage = Path(next(arg[2:] for arg in command if arg.startswith('-o')))
        for name in (*module.EXECUTABLES, *module.DOCUMENTS):
            (stage / name).write_bytes(name.encode())

    monkeypatch.setattr(module.subprocess, 'run', extract)
    return module


def test_ffmpeg_cache_is_verified_on_each_build_and_never_uses_path(ffmpeg, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ffmpeg.urllib.request, 'urlopen', lambda *a, **k: calls.append(a) or io.BytesIO(b'archive'))
    cache = tmp_path / 'cache'
    destination = tmp_path / 'assets/ffmpeg'
    for _ in range(2):
        ffmpeg.prepare(destination, cache, '7z')
    assert len(calls) == 1
    assert {p.name for p in destination.iterdir()} == {'ffmpeg.exe', 'ffprobe.exe', 'source.json', 'LICENSE.txt', 'README.txt'}
    manifest = json.loads((destination / 'source.json').read_text())
    assert manifest['url'] == ffmpeg.URL
    assert manifest['files']['ffmpeg.exe'] == hashlib.sha256(b'ffmpeg.exe').hexdigest()
    (cache / ffmpeg.NAME).write_bytes(b'corrupt')
    (cache / (ffmpeg.NAME + '.part')).write_bytes(b'abandoned')
    ffmpeg.prepare(destination, cache, '7z')
    assert len(calls) == 2
    assert not list(cache.glob('*.part'))


@pytest.mark.parametrize('failure', ['hash', 'network', 'timeout', 'cancel', 'extract', 'missing', 'missing-license'])
def test_ffmpeg_failure_preserves_previous_input_and_cleans_partial(ffmpeg, tmp_path, monkeypatch, failure):
    destination, cache = tmp_path / 'assets/ffmpeg', tmp_path / 'cache'
    ffmpeg.prepare(destination, cache, '7z')
    before = {p.name: p.read_bytes() for p in destination.iterdir()}
    (cache / ffmpeg.NAME).unlink()

    def download(*args, **kwargs):
        if failure in ('network', 'timeout', 'cancel'):
            raise {'network': OSError, 'timeout': TimeoutError, 'cancel': KeyboardInterrupt}[failure]()
        return io.BytesIO(b'wrong' if failure == 'hash' else b'archive')

    def extract(*args, **kwargs):
        if failure == 'extract':
            raise subprocess.CalledProcessError(2, '7z')
        if failure == 'missing-license':
            stage = Path(next(arg[2:] for arg in args[0] if arg.startswith('-o')))
            for name in ffmpeg.EXECUTABLES:
                (stage / name).write_bytes(b'executable')

    monkeypatch.setattr(ffmpeg.urllib.request, 'urlopen', download)
    if failure in ('extract', 'missing', 'missing-license'):
        monkeypatch.setattr(ffmpeg.subprocess, 'run', extract)
    with pytest.raises((OSError, RuntimeError, KeyboardInterrupt, subprocess.CalledProcessError)):
        ffmpeg.prepare(destination, cache, '7z')
    assert {p.name: p.read_bytes() for p in destination.iterdir()} == before
    assert not list(cache.glob('*.part'))
    assert list(destination.parent.iterdir()) == [destination]


def test_parallel_builds_share_one_ffmpeg_download(tmp_path):
    scripts = Path(__file__).resolve().parents[1] / 'scripts'
    code = '''
import hashlib, io, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import bundle_ffmpeg as bundle
bundle.SHA256=hashlib.sha256(b'archive').hexdigest()
cache=Path(sys.argv[2])
def download(*args, **kwargs):
    with (cache/'downloads').open('ab') as output: output.write(b'x')
    time.sleep(.3)
    return io.BytesIO(b'archive')
def extract(command, **kwargs):
    stage=Path(next(a[2:] for a in command if a.startswith('-o')))
    for name in (*bundle.EXECUTABLES, *bundle.DOCUMENTS): (stage/name).write_bytes(b'executable')
bundle.urllib.request.urlopen=download
bundle.subprocess.run=extract
bundle.prepare(Path(sys.argv[3]), cache, '7z')
'''
    cache = tmp_path / 'cache'
    processes = [subprocess.Popen([sys.executable, '-c', code, str(scripts), str(cache), str(tmp_path / str(i))],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(2)]
    try:
        for process in processes:
            out, err = process.communicate(timeout=CHILD_READY_TIMEOUT)
            assert process.returncode == 0, (out, err)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=CHILD_READY_TIMEOUT)
    assert (cache / 'downloads').read_bytes() == b'x'
    for i in range(2):
        assert (tmp_path / str(i) / 'ffprobe.exe').read_bytes() == b'executable'


@pytest.fixture
def bundle(packaging, tmp_path, monkeypatch):
    ffmpeg, checker = packaging
    files = [
        'my-video-manager.exe', 'my_video_manager/web/index.html', 'my_video_manager/web_tokens.json',
        'my_video_manager/app.ico', 'my_video_manager/tray.ico', 'my_video_manager/build-version.txt', 'mpv/libmpv-2.dll',
        'onnxruntime/capi/onnxruntime.dll',
        'PySide6/QtWebEngineProcess.exe', 'PySide6/plugins/platforms/qwindows.dll', 'PySide6/opengl32sw.dll',
        *checker.QT_BINARIES,
        *('PySide6/resources/' + name for name in ['icudtl.dat', 'qtwebengine_resources.pak',
          'qtwebengine_resources_100p.pak', 'qtwebengine_resources_200p.pak', 'v8_context_snapshot.bin']),
        'PySide6/translations/qtwebengine_locales/ko.pak', 'PySide6/translations/qtwebengine_locales/en-US.pak',
        'ffmpeg/ffmpeg.exe', 'ffmpeg/ffprobe.exe', 'ffmpeg/LICENSE.txt', 'ffmpeg/README.txt',
        'THIRD-PARTY-NOTICES.txt', 'licenses/LGPL-3.0.txt', *checker.REQUIRED_LICENSES,
        *(pattern.replace('*', 'AbCd1234') for pattern in checker.BUNDLED_FONTS), *checker.QT_FONTS,
    ]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'asset')
    (tmp_path / checker.APP_ICON).write_bytes(checker.SOURCE_APP_ICON.read_bytes())
    (tmp_path / checker.TRAY_ICON).write_bytes(checker.SOURCE_TRAY_ICON.read_bytes())
    for kind, name, file in [('python', 'onnxruntime-directml', 'onnxruntime-directml/onnxruntime/LICENSE'),
                             ('web', 'react', 'node_modules/react/LICENSE')]:
        (tmp_path / 'licenses' / kind / 'manifest.json').write_text(json.dumps([
            {'name': name, 'files': [{'path': file, 'sha256': hashlib.sha256(b'asset').hexdigest()}]}
        ]))
    (tmp_path / 'ffmpeg/source.json').write_text(json.dumps({
        'version': ffmpeg.VERSION, 'url': ffmpeg.URL, 'sha256': ffmpeg.SHA256,
        'files': {name: ffmpeg.digest(tmp_path / 'ffmpeg' / name) for name in ffmpeg.EXECUTABLES}}))

    def run(args, **kwargs):
        if Path(args[0]).name == 'my-video-manager.exe':
            assert args[1:] == ['--check-bundle-imports']
            assert kwargs['timeout'] > 0
            return subprocess.CompletedProcess(args, 0, 'bundle-imports-ok\n', '')
        return subprocess.CompletedProcess(args, 0,
            f'{Path(args[0]).stem} version {ffmpeg.VERSION}-essentials_build-www.gyan.dev Copyright\n', '')

    monkeypatch.setattr(checker.subprocess, 'run', run)
    monkeypatch.setattr(checker, 'pyav_versions', lambda directory: ((62, 28, 101), '8.1.1'))
    (tmp_path / 'THIRD-PARTY-NOTICES.txt').write_text('PyAV 17.1.0 bundled FFmpeg 8.1.1')
    return checker, tmp_path


def test_bundle_logs_pinned_ffmpeg_version(bundle, capsys):
    checker, directory = bundle
    checker.check_bundle(directory)
    assert 'ffmpeg version 9.1-essentials_build' in capsys.readouterr().out


@pytest.mark.parametrize('code, output', [(1, 'bundle-imports-ok'), (0, '')])
def test_bundle_requires_successful_frozen_imports(bundle, monkeypatch, code, output):
    checker, directory = bundle
    run = checker.subprocess.run

    def broken_app(args, **kwargs):
        if Path(args[0]) == directory / 'my-video-manager.exe':
            return subprocess.CompletedProcess(args, code, output, 'ModuleNotFoundError')
        return run(args, **kwargs)

    monkeypatch.setattr(checker.subprocess, 'run', broken_app)
    with pytest.raises(RuntimeError, match='ModuleNotFoundError'):
        checker.check_bundle(directory)


def test_playback_and_tray_icons_work_without_qtsvg_binding():
    code = """
import sys
sys.modules['PySide6.QtSvg'] = None
from PySide6.QtWidgets import QApplication
from my_video_manager import playback_icons, ui
app = QApplication([])
for icon in (playback_icons.icon('play'), playback_icons.menu_icon('power')):
    image = icon.pixmap(playback_icons.icon_size()).toImage()
    assert not image.isNull()
    assert any(image.pixelColor(x, y).alpha() for x in range(image.width()) for y in range(image.height()))
"""
    subprocess.run([sys.executable, '-c', code], check=True, timeout=CHILD_READY_TIMEOUT)


@pytest.mark.parametrize('name', ['THIRD-PARTY-NOTICES.txt', 'ffmpeg/LICENSE.txt',
    'PySide6/QtSvg.pyd', 'PySide6/Qt6Svg.dll', 'PySide6/plugins/imageformats/qsvg.dll',
    'PySide6/plugins/iconengines/qsvgicon.dll', 'PySide6/QtWebEngineWidgets.pyd',
    'ffmpeg/README.txt', 'licenses/LGPL-3.0.txt',
    'licenses/GPL-3.0.txt', 'licenses/python/ctranslate2/LICENSE',
    'licenses/python/faster-whisper/metadata/LICENSE', 'licenses/python/tokenizers/LICENSE',
    'licenses/python/av/metadata/licenses/LICENSE.txt', 'licenses/python/onnxruntime-directml/onnxruntime/LICENSE',
    'licenses/web/THIRD-PARTY-WEB.txt', 'licenses/web/node_modules/react/LICENSE', 'PySide6/QtWebEngineProcess.exe', 'PySide6/resources/v8_context_snapshot.bin',
    'my_video_manager/web/assets/Pretendard-Medium.subset-AbCd1234.woff2', 'my_video_manager/web/assets/Pretendard-SemiBold-AbCd1234.woff2',
    'licenses/web/node_modules/pretendard/dist/LICENSE.txt',
    'my_video_manager/web/qt-fonts/Pretendard-Regular.ttf', 'my_video_manager/web/qt-fonts/Pretendard-SemiBold.ttf',
    'PySide6/translations/qtwebengine_locales/ko.pak', 'PySide6/translations/qtwebengine_locales/en-US.pak',
    'my_video_manager/app.ico', 'my_video_manager/tray.ico'])
def test_bundle_missing_required_runtime_fails(bundle, name):
    checker, directory = bundle
    (directory / name).unlink()
    with pytest.raises(RuntimeError, match='missing='):
        checker.check_bundle(directory)


@pytest.mark.parametrize('name', ['PySide6/qml/QtQuick/qmldir', 'PySide6/resources/v8_context_snapshot.debug.bin',
    'PySide6/resources/qtwebengine_resources.debug.pak', 'PySide6/translations/qtwebengine_locales/fr.pak',
    'cublas64_12.dll', *('PySide6/' + name + '.dll' for name in (
        'Qt6Quick3DUtils', 'Qt63DCore', 'Qt6Charts', 'Qt6Graphs', 'Qt6Multimedia',
        'Qt6VirtualKeyboard', 'Qt6Pdf', 'Qt6Location'))])
def test_bundle_rejects_excluded_assets(bundle, name):
    checker, directory = bundle
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    with pytest.raises(RuntimeError, match='설치판 자산 검사 실패'):
        checker.check_bundle(directory)


@pytest.mark.parametrize('relative', [
    'DirectML.dll',
    'directml.dll',
    'onnxruntime/capi/DirectML.dll',
    'onnxruntime/capi/directml.dll',
    'nested/DIRECTML.DLL',
])
def test_bundle_rejects_bundled_directml_dll(bundle, relative):
    checker, directory = bundle
    target = directory / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b'dll')
    with pytest.raises(RuntimeError) as exc_info:
        checker.check_bundle(directory)
    message = str(exc_info.value)
    assert 'ADR-0011' in message
    assert relative in message


@pytest.mark.parametrize('relative', [
    'licenses/DirectML-LICENSE.txt',
    'licenses/DirectML-ThirdPartyNotices.txt',
    'directml-license.txt',
    'sub/DirectML-ThirdPartyNotices.txt',
])
def test_bundle_rejects_legacy_directml_license_files(bundle, relative):
    checker, directory = bundle
    target = directory / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b'notice')
    with pytest.raises(RuntimeError) as exc_info:
        checker.check_bundle(directory)
    message = str(exc_info.value)
    assert 'ADR-0011' in message
    assert relative in message


def test_spec_filters_exclude_directml_dll_from_binaries_and_datas(packaging):
    from types import SimpleNamespace

    root = Path(__file__).resolve().parents[1]
    bundle_directml = importlib.import_module('bundle_directml')
    bundle_cuda = importlib.import_module('bundle_cuda')
    spec_tree = ast.parse((root / 'installer/my-video-manager.spec').read_bytes())

    binaries_assign, = [
        node for node in spec_tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                and t.value.id == 'a' and t.attr == 'binaries' for t in node.targets)
    ]
    sample_entries = [
        ('DirectML.dll', 'src', 'BINARY'),
        ('directml.dll', 'src', 'BINARY'),
        ('onnxruntime/capi/DirectML.dll', 'src', 'BINARY'),
        ('nested/DIRECTML.DLL', 'src', 'BINARY'),
        ('onnxruntime/capi/onnxruntime.dll', 'src', 'BINARY'),
        ('onnxruntime/capi/onnxruntime_providers_shared.dll', 'src', 'BINARY'),
    ]
    bin_ns = {
        'a': SimpleNamespace(binaries=sample_entries),
        'Path': Path,
        'EXCLUDED_CUDA_DLL_PREFIXES': bundle_cuda.EXCLUDED_CUDA_DLL_PREFIXES,
        'EXCLUDED_DIRECTML_DLL': bundle_directml.EXCLUDED_DIRECTML_DLL,
        'unused_qt': set(),
        'path_openssl': set(),
    }
    kept_binaries = eval(compile(ast.Expression(binaries_assign.value), '<spec>', 'eval'), bin_ns)
    assert [entry[0] for entry in kept_binaries] == [
        'onnxruntime/capi/onnxruntime.dll',
        'onnxruntime/capi/onnxruntime_providers_shared.dll',
    ]

    keep_data_def, = [
        node for node in spec_tree.body
        if isinstance(node, ast.FunctionDef) and node.name == 'keep_data'
    ]
    datas_assign, = [
        node for node in spec_tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                and t.value.id == 'a' and t.attr == 'datas' for t in node.targets)
    ]
    sample_datas = [(dest, src, 'DATA') for dest, src, _ in sample_entries]
    data_ns = {
        'a': SimpleNamespace(datas=sample_datas),
        'Path': Path,
        'EXCLUDED_DIRECTML_DLL': bundle_directml.EXCLUDED_DIRECTML_DLL,
    }
    exec(compile(ast.Module(body=[keep_data_def], type_ignores=[]), '<spec>', 'exec'), data_ns)
    kept_datas = eval(compile(ast.Expression(datas_assign.value), '<spec>', 'eval'), data_ns)
    assert [entry[0] for entry in kept_datas] == [
        'onnxruntime/capi/onnxruntime.dll',
        'onnxruntime/capi/onnxruntime_providers_shared.dll',
    ]


def test_installer_licenses_has_no_legacy_directml_notices():
    licenses_dir = Path(__file__).resolve().parents[1] / 'installer' / 'licenses'
    existing = {path.name.lower() for path in licenses_dir.iterdir() if path.is_file()}
    assert 'directml-license.txt' not in existing
    assert 'directml-thirdpartynotices.txt' not in existing


@pytest.mark.parametrize('name', [
    'onnxruntime/capi/onnxruntime_providers_cuda.dll',
    'onnxruntime/capi/onnxruntime_providers_tensorrt.dll',
    'cublasLt64_12.dll',
    'cufftw64_11.dll',
    'cusolver64_11.dll',
    'cusolverMg64_11.dll',
    'nvJitLink_120_0.dll',
    'nvfatbin_120_0.dll',
    'nppig64_12.dll',
    'nppc64_12.dll',
    'npps64_12.dll',
    'nvjpeg64_12.dll',
    'cupti64_2024.3.2.dll',
    'nvinfer_10.dll',
    'nvonnxparser_10.dll',
])
def test_bundle_rejects_cuda_and_ort_gpu_dlls(bundle, name):
    checker, directory = bundle
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'dll')
    with pytest.raises(RuntimeError, match='CUDA='):
        checker.check_bundle(directory)


def test_bundle_allows_onnxruntime_providers_shared_dll(bundle):
    checker, directory = bundle
    shared = directory / 'onnxruntime/capi/onnxruntime_providers_shared.dll'
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_bytes(b'shared')
    checker.check_bundle(directory)


def test_spec_and_check_bundle_share_excluded_cuda_prefixes(packaging):
    root = Path(__file__).resolve().parents[1]
    bundle_cuda = importlib.import_module('bundle_cuda')
    checker = packaging[1]
    assert checker.EXCLUDED_CUDA_DLL_PREFIXES is bundle_cuda.EXCLUDED_CUDA_DLL_PREFIXES

    for relative in ('installer/my-video-manager.spec', 'scripts/check_bundle.py'):
        tree = ast.parse((root / relative).read_bytes())
        imported = [
            alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == 'bundle_cuda'
            for alias in node.names
        ]
        assert 'EXCLUDED_CUDA_DLL_PREFIXES' in imported, relative
        startswith_args = [
            node.args[0].id for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'startswith'
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Name)
        ]
        assert 'EXCLUDED_CUDA_DLL_PREFIXES' in startswith_args, relative

    assert not 'onnxruntime_providers_shared.dll'.startswith(bundle_cuda.EXCLUDED_CUDA_DLL_PREFIXES)


@pytest.mark.parametrize('names', [['onnxruntime'], ['onnxruntime', 'onnxruntime-directml'], []])
def test_bundle_accepts_only_the_directml_build_of_onnxruntime(bundle, names):
    checker, directory = bundle
    manifest = directory / 'licenses/python/manifest.json'
    files = json.loads(manifest.read_text())[0]['files']
    manifest.write_text(json.dumps([{'name': name, 'files': files} for name in ['numpy', *names]]))
    with pytest.raises(RuntimeError, match='onnxruntime-directml 하나가 아닙니다'):
        checker.check_bundle(directory)


@pytest.mark.parametrize('change', ['binary', 'source', 'version'])
def test_bundle_rejects_changed_ffmpeg(bundle, monkeypatch, change):
    checker, directory = bundle
    if change == 'binary':
        (directory / 'ffmpeg/ffmpeg.exe').write_bytes(b'different')
    elif change == 'source':
        path = directory / 'ffmpeg/source.json'
        data = json.loads(path.read_text())
        data['url'] = 'https://example.org/other.7z'
        path.write_text(json.dumps(data))
    else:
        monkeypatch.setattr(checker.subprocess, 'run', lambda args, **kw: subprocess.CompletedProcess(args, 0, 'ffmpeg version other', ''))
    with pytest.raises(RuntimeError, match='FFmpeg'):
        checker.check_bundle(directory)


def test_installer_child_keeps_both_json_pipes_in_utf8():
    entry = Path(__file__).resolve().parents[1] / 'installer/entry.py'
    code = '''
import json, runpy, sys, types
def main():
    print(json.dumps({'text': '한국어 자막'}, ensure_ascii=False))
    print(json.dumps({'detail': '준비 필요'}, ensure_ascii=False), file=sys.stderr)
    return 0
sys.modules['my_video_manager.__main__'] = types.SimpleNamespace(run=lambda: sys.exit(main()))
entry=sys.argv[1]
sys.argv=[entry, 'transcription']
runpy.run_path(entry, run_name='__main__')
'''
    result = subprocess.run([sys.executable, '-c', code, str(entry)], capture_output=True, timeout=CHILD_READY_TIMEOUT,
                            env={**os.environ, 'PYTHONIOENCODING': 'cp1252'})
    assert result.returncode == 0
    assert json.loads(result.stdout.decode('utf-8')) == {'text': '한국어 자막'}
    assert json.loads(result.stderr.decode('utf-8')) == {'detail': '준비 필요'}


def test_bundle_rejects_icon_other_than_built_artifact(bundle):
    # 옛 임시 아이콘이나 낡은 빌드 입력이 섞인 설치물은 Inno에 넘기기 전에 멈춘다.
    checker, directory = bundle
    (directory / checker.APP_ICON).write_bytes(b'old icon')
    with pytest.raises(RuntimeError, match='앱 아이콘'):
        checker.check_bundle(directory)


def test_bundle_rejects_tray_icon_other_than_built_artifact(bundle):
    # 앱 아이콘을 트레이 자리에 잘못 넣거나 낡은 트레이 이미지가 섞이면 Inno에 넘기기 전에 멈춘다.
    checker, directory = bundle
    (directory / checker.TRAY_ICON).write_bytes(checker.SOURCE_APP_ICON.read_bytes())
    with pytest.raises(RuntimeError, match='트레이 아이콘'):
        checker.check_bundle(directory)


def test_installed_package_data_and_bundle_spec_carry_tray_icon():
    # 개발 설치(pip)와 PyInstaller 설치물 모두 트레이가 실행 중 읽는 tray.ico를 싣는다.
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / 'pyproject.toml').read_text(encoding='utf-8')
    package_data = pyproject.split('[tool.setuptools.package-data]', 1)[1].split('\n[', 1)[0]
    assert '"tray.ico"' in package_data
    spec = (root / 'installer/my-video-manager.spec').read_text(encoding='utf-8')
    assert "'tray.ico'" in next(line for line in spec.splitlines() if line.startswith('datas = collect_data_files('))


def test_executable_installer_and_uninstall_entry_use_built_icon():
    # 실행 파일 리소스·설치 프로그램·설치된 앱 목록이 모두 설치물의 다중 크기 ICO를 쓴다. 식별자는 그대로다.
    root = Path(__file__).resolve().parents[1]
    spec = (root / 'installer/my-video-manager.spec').read_text(encoding='utf-8')
    assert "app_icon = root / 'src' / 'my_video_manager' / 'app.ico'" in spec
    assert "'app.ico'])" in spec and 'icon=str(app_icon)' in spec and "stage / 'app.ico'" not in spec
    setup = dict(line.split('=', 1) for line in (root / 'installer/my-video-manager.iss').read_text(encoding='utf-8-sig').splitlines()
                 if '=' in line and not line.startswith((';', '#', 'Name:', 'Source:')))
    assert setup['SetupIconFile'] == r'{#AppDirectory}\my_video_manager\app.ico'
    assert setup['UninstallDisplayIcon'] == r'{app}\my_video_manager\app.ico'
    assert setup['AppId'] == '{{C50CA559-BED4-4FA2-AD83-C399DAEF2FBD}'
    assert setup['DefaultDirName'] == r'{localappdata}\Programs\MyVideoManager'


def _installer_metadata(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    return importlib.import_module('installer_metadata')


def _setup_source():
    # 옛 이름 '상영실' 바로 가기 경로가 있어 UTF-8(BOM)으로 저장한다. BOM이 없으면 Inno Setup이 한글 경로를 잘못 읽을 수 있다.
    raw = (Path(__file__).resolve().parents[1] / 'installer/my-video-manager.iss').read_bytes()
    assert raw.startswith(b'\xef\xbb\xbf')
    return raw.decode('utf-8-sig')


def test_installer_names_setup_and_shortcuts_from_display_name(monkeypatch, tmp_path):
    """설치 프로그램·바로 가기·설치된 앱 목록 이름이 표시 이름 원본에서 오고 옛 두 이름의 바로 가기를 지운다(#306·#343)."""
    from my_video_manager.app_version import DISPLAY_NAME
    module = _installer_metadata(monkeypatch)
    source = _setup_source()
    lines = [line.strip() for line in source.splitlines()]
    assert '#ifndef DisplayNameInclude' in lines
    assert '#error DisplayNameInclude is required. Run scripts/build.ps1.' in lines
    assert '#include DisplayNameInclude' in lines
    assert '#error AppDisplayName is required in DisplayNameInclude. Run scripts/build.ps1.' in lines
    assert 'AppName={#AppDisplayName}' in lines
    assert 'DefaultGroupName={#AppDisplayName}' in lines
    assert 'UninstallDisplayName={#AppDisplayName}' in lines
    icons = [line for line in lines if line.startswith('Name: "{#Shortcut')]
    assert sum(line.startswith('Name: "{#ShortcutPrograms}\\{#AppDisplayName}"') for line in icons) == 1
    assert sum(line.startswith('Name: "{#ShortcutDesktop}\\{#AppDisplayName}"') for line in icons) == 2
    assert all('Filename: "{app}\\my-video-manager.exe"' in line for line in icons)
    # 바로 가기 아이콘은 설치 폴더의 ICO를 가리켜 패치로 아이콘만 바뀌어도 따라간다.
    assert all('IconFilename: "{app}\\my_video_manager\\app.ico"' in line for line in icons)
    assert [line for line in lines if line.startswith('Type: files')] == [
        'Type: files; Name: "{#ShortcutPrograms}\\My Video Manager.lnk"',
        'Type: files; Name: "{#ShortcutDesktop}\\My Video Manager.lnk"',
        'Type: files; Name: "{#ShortcutPrograms}\\상영실.lnk"',
        'Type: files; Name: "{#ShortcutDesktop}\\상영실.lnk"']
    # 바탕 화면 바로 가기는 작업 선택과 별도로, 설치 전에 있었는지로도 다시 만든다.
    assert 'function HadDesktopShortcut: Boolean;' in lines
    assert 'Check: HadDesktopShortcut' in source
    assert "FileExists(ExpandConstant('{#ShortcutDesktop}\\My Video Manager.lnk'))" in source
    assert "FileExists(ExpandConstant('{#ShortcutDesktop}\\상영실.lnk'))" in source
    assert "FileExists(ExpandConstant('{#ShortcutDesktop}\\{#AppDisplayName}.lnk'))" in source
    # 격리 설치 테스트는 임시 폴더를 쓰고 제품 빌드는 사용자 시작 메뉴·바탕 화면을 쓴다.
    assert '#define ShortcutPrograms ShortcutRoot + "\\Programs"' in lines
    assert '#define ShortcutDesktop ShortcutRoot + "\\Desktop"' in lines
    assert '#define ShortcutPrograms "{userprograms}"' in lines
    assert '#define ShortcutDesktop "{userdesktop}"' in lines
    include = module.write_display_name_include(tmp_path / 'display-name.iss')
    raw = include.read_bytes()
    assert raw.startswith(b'\xef\xbb\xbf')
    assert f'#define AppDisplayName "{DISPLAY_NAME}"' in raw.decode('utf-8-sig')


def test_executable_version_info_uses_display_name_and_app_version(monkeypatch, tmp_path):
    """실행 파일 버전 정보(제품 이름·파일 설명)가 표시 이름이고 버전은 앱 버전이다(#306)."""
    from my_video_manager.app_version import DISPLAY_NAME
    module = _installer_metadata(monkeypatch)
    text = module.write_version_info(tmp_path / 'version-info.txt', '1.2.3').read_text(encoding='utf-8')
    assert f"StringStruct('FileDescription', {DISPLAY_NAME!r})" in text
    assert f"StringStruct('ProductName', {DISPLAY_NAME!r})" in text
    assert "StringStruct('FileVersion', '1.2.3')" in text
    assert "StringStruct('ProductVersion', '1.2.3')" in text
    assert "StringStruct('OriginalFilename', 'my-video-manager.exe')" in text
    assert 'filevers=(1, 2, 3, 0)' in text and 'prodvers=(1, 2, 3, 0)' in text
    specs = (Path(__file__).resolve().parents[1] / 'installer/my-video-manager.spec').read_text(encoding='utf-8')
    assert "version_info = stage / 'version-info.txt'" in specs
    assert 'version=str(version_info)' in specs
    prepare = (Path(__file__).resolve().parents[1] / 'scripts/prepare_bundle.py').read_text(encoding='utf-8')
    assert "write_version_info(target / 'version-info.txt', args.version)" in prepare


def test_product_identifiers_stay_fixed_after_rename():
    """이름을 바꿔도 실행 파일·데이터 폴더·단일 실행 키·출력 파일 이름은 그대로다.

    AppId와 설치 폴더는 위의 test_executable_installer_and_uninstall_entry_use_built_icon이 이미 고정한다.
    """
    from my_video_manager import app_version, core, single_instance
    root = Path(__file__).resolve().parents[1]
    specs = (root / 'installer/my-video-manager.spec').read_text(encoding='utf-8')
    iss = _setup_source()
    assert app_version.RELEASE_REPOSITORY == 'vananaHope/VideoCabinet'
    assert core.default_data_directory() == Path.home() / '.my-video-manager'
    assert single_instance.instance_name(core.default_data_directory()).startswith('my-video-manager-')
    assert specs.count("name='my-video-manager'") == 2
    assert "name='my-video-manager'," in specs and "name='my-video-manager')" in specs
    assert 'my-video-manager.exe' in iss
    assert 'OutputBaseFilename=VideoCabinet-Setup-{#AppVersion}' in iss
    assert 'OutputBaseFilename=VideoCabinet-Patch-{#AppVersion}' in iss


def test_bundle_rejects_size_regression(bundle, monkeypatch):
    checker, directory = bundle
    size = sum(p.stat().st_size for p in directory.rglob('*') if p.is_file())
    monkeypatch.setattr(checker, 'MAX_BUNDLE_BYTES', size)
    checker.check_bundle(directory)
    (directory / 'unexpected.dat').write_bytes(b'x')
    with pytest.raises(RuntimeError, match='크기 상한 초과'):
        checker.check_bundle(directory)


def test_windowed_entry_supports_print_without_standard_streams():
    entry = Path(__file__).resolve().parents[1] / 'installer/entry.py'
    code = """
import runpy, sys, types
def main():
    assert sys.stdout is not None and sys.stderr is not None
    print('windowed output', flush=True)
    print('windowed error', file=sys.stderr, flush=True)
    return 0
sys.modules['my_video_manager.__main__'] = types.SimpleNamespace(run=lambda: sys.exit(main()))
entry = sys.argv[1]
sys.argv = [entry]
sys.stdout = sys.stderr = None
runpy.run_path(entry, run_name='__main__')
"""
    result = subprocess.run([sys.executable, '-c', code, str(entry)], capture_output=True, timeout=CHILD_READY_TIMEOUT)
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == b''


def assert_hidden_console(source, label):
    tree = ast.parse(source)
    modules = {'subprocess': 'subprocess', 'os': 'os', 'asyncio': 'asyncio'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ('subprocess', 'os', 'asyncio'):
                    modules[alias.asname or alias.name] = alias.name
        if isinstance(node, ast.ImportFrom):
            assert node.module != 'subprocess', (label, node.lineno, 'Use qualified subprocess calls')
            assert not (node.module == 'os' and any((a.name in ('system', 'popen', '*') or a.name.startswith(('spawn', 'exec'))) for a in node.names)), (label, node.lineno)
            assert not (node.module == 'asyncio' and any(a.name.startswith('create_subprocess_') or a.name == '*'
                        for a in node.names)), (label, node.lineno)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in ('subprocess_exec', 'subprocess_shell'), (label, node.lineno)
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)):
            continue
        module, method = modules.get(node.func.value.id), node.func.attr
        assert not (module == 'os' and (method in ('system', 'popen') or method.startswith(('spawn', 'exec')))), (label, node.lineno, 'os.system')
        assert not (module == 'asyncio' and method.startswith('create_subprocess_')), (label, node.lineno)
        if module != 'subprocess' or method not in (
                'Popen', 'run', 'call', 'check_call', 'check_output', 'getoutput', 'getstatusoutput'):
            continue
        calls.append((label, node.lineno))
        # Shell convenience functions cannot accept creationflags at all.
        assert method not in ('getoutput', 'getstatusoutput'), (label, node.lineno, method)
        flags = next((k.value for k in node.keywords if k.arg == 'creationflags'), None)
        assert flags is not None, (label, node.lineno, 'creationflags missing')
        expressions = [flags]
        if isinstance(flags, ast.Name):
            scope = parents[node]
            while not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
                scope = parents[scope]
            expressions += [n.value for n in ast.walk(scope) if isinstance(n, ast.Assign)
                            and n.lineno < node.lineno and any(isinstance(t, ast.Name)
                            and t.id == flags.id for t in n.targets)]
        assert any(isinstance(n, ast.Attribute) and n.attr == 'CREATE_NO_WINDOW'
                   and isinstance(n.value, ast.Name) and modules.get(n.value.id) == 'subprocess'
                   for expr in expressions for n in ast.walk(expr)), (label, node.lineno)
    return calls


def test_source_subprocess_calls_hide_windows_console():
    root = Path(__file__).resolve().parents[1] / 'src'
    calls = []
    for path in root.rglob('*.py'):
        calls.extend(assert_hidden_console(path.read_text(encoding='utf-8-sig'), path))
    assert calls, 'No subprocess calls were inspected'


@pytest.mark.parametrize('source', [
    *(f"import subprocess\nsubprocess.{method}(['tool'])" for method in
      ('Popen', 'run', 'call', 'check_call', 'check_output', 'getoutput', 'getstatusoutput')),
    "from subprocess import Popen\nPopen(['tool'])",
    "from subprocess import run as launch\nlaunch(['tool'])",
    "import subprocess as sp\nsp.check_output(['tool'])",
    *(f"import os\nos.{method}('tool')" for method in ('popen', 'spawnl', 'spawnve', 'execl', 'execve')),
    "from os import popen as launch\nlaunch('tool')",
    "import asyncio\nasyncio.get_event_loop().subprocess_exec('tool')",
    "loop.subprocess_shell('tool')",
    "import os\nos.system('tool')",
    "import os as system\nsystem.system('tool')",
    "from os import system as launch\nlaunch('tool')",
    "import asyncio\nasyncio.create_subprocess_exec('tool')",
    "import asyncio as aio\naio.create_subprocess_shell('tool')",
    "from asyncio import create_subprocess_exec as launch\nlaunch('tool')",
    "import subprocess\nflags = 0\nsubprocess.run(['tool'], creationflags=flags)",
])
def test_console_guard_rejects_unsafe_forms(source):
    with pytest.raises(AssertionError):
        assert_hidden_console(source, 'injected.py')


@pytest.mark.parametrize('method', ['Popen', 'run', 'call', 'check_call', 'check_output'])
def test_console_guard_accepts_hidden_calls_and_module_aliases(method):
    assert assert_hidden_console(
        f"import subprocess as sp\nflags = sp.CREATE_NO_WINDOW if True else 0\n"
        f"sp.{method}(['tool'], creationflags=flags)", 'valid.py')


@pytest.fixture
def licenses(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    return importlib.import_module('bundle_licenses')


def assert_no_build_machine_paths(directory):
    for path in directory.rglob('*'):
        if not path.is_file():
            continue
        content = path.read_text(encoding='utf-8')
        assert not re.search(r'(?<![A-Za-z0-9])[A-Za-z]:[\\/]|/(?:home|Users)/|~[\\/]', content), path
        assert str(Path.home()) not in content, path
        assert Path.home().as_posix() not in content, path


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Python 설치 구조(LICENSE.txt)')
def test_python_licenses_follow_analysis_files_not_installed_requirements(licenses, tmp_path, monkeypatch):
    from importlib.metadata import PathDistribution

    site = tmp_path / 'site-packages'
    site.mkdir()
    distributions = []
    for name in ('pure', 'native', 'data', 'unused', 'nvidia-cublas-cu12', 'pytest', 'no-text'):
        info = site / f'{name}-1.0.dist-info'
        info.mkdir()
        (info / 'METADATA').write_text(
            f'Metadata-Version: 2.4\nName: {name}\nVersion: 1.0\n'
            'License-Expression: MIT\nProject-URL: Source, https://example.org/source\n')
        paths = [f'{name}/module.py', f'{name}/native.pyd', f'{name}/data.bin']
        if name != 'no-text':
            paths += [f'{info.name}/licenses/LICENSE', f'{info.name}/licenses/NOTICE',
                      f'{name}/vendor/COPYING']
        for relative in paths:
            path = site / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'original copyright\r\npermission\r\n')
        (info / 'RECORD').write_text(''.join(f'{path},,\n' for path in paths))
        distributions.append(PathDistribution(info))
    monkeypatch.setattr(licenses.metadata, 'distributions', lambda: distributions)
    entries = [(name, str(site / name / file), kind) for name, file, kind in [
        ('pure', 'module.py', 'PYMODULE'), ('native', 'native.pyd', 'EXTENSION'),
        ('data', 'data.bin', 'DATA'), ('no-text', 'module.py', 'PYMODULE')]]
    target = tmp_path / 'licenses'
    with pytest.raises(RuntimeError, match='Missing license originals'):
        licenses.python_licenses(entries, target)
    monkeypatch.setattr(licenses, 'PYTHON_METADATA_ONLY', {('no-text', '1.0')})
    packages = licenses.python_licenses(entries, target)
    assert {p['name'] for p in packages} == {'pure', 'native', 'data', 'no-text', 'python'}
    assert sum(len(p['files']) for p in packages) == 10
    assert (target / 'pure/metadata/licenses/LICENSE').read_bytes() == b'original copyright\r\npermission\r\n'
    notice = (target / 'no-text/NOTICE.txt').read_text()
    assert 'MIT' in notice and 'https://example.org/source' in notice and 'no LICENSE' in notice
    assert next(p for p in packages if p['name'] == 'no-text')['metadata_only']
    assert_no_build_machine_paths(target)
    runtime = next(p for p in packages if p['name'] == 'python')
    assert runtime['files'][0]['source'] == 'sys.base_prefix/LICENSE.txt'
    # Rebuilds remove stale notices for packages no longer included by Analysis.
    licenses.python_licenses(entries[:1], target)
    assert not (target / 'native').exists()


@pytest.fixture
def npm_tree(tmp_path):
    frontend = tmp_path / 'frontend'
    frontend.mkdir()
    packages = {'': {'dependencies': {'direct': '1.0'}}}
    for name, flags in [('direct', {}), ('transitive', {}), ('shared', {}),
                        ('direct/node_modules/nested', {}), ('dev-only', {'dev': True}),
                        ('optional-dev', {'devOptional': True})]:
        location = 'node_modules/' + name
        packages[location] = {'version': '1.0', 'license': 'MIT', **flags}
        directory = frontend / location
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'package.json').write_text(json.dumps({'name': name, 'version': '1.0', 'license': 'MIT'}))
        (directory / 'LICENSE').write_bytes(b'Copyright original\r\nMIT terms\r\n')
    (frontend / 'package-lock.json').write_text(json.dumps({'lockfileVersion': 3, 'packages': packages}))
    return frontend


def test_web_licenses_include_production_transitives_and_nested_packages(licenses, npm_tree, tmp_path):
    target = tmp_path / 'licenses'
    packages = licenses.web_licenses(npm_tree, target)
    assert {p['name'] for p in packages} == {'direct', 'transitive', 'shared', 'direct/node_modules/nested', 'optional-dev'}
    assert sum(len(p['files']) for p in packages) == 5
    assert (target / 'node_modules/direct/LICENSE').read_bytes() == b'Copyright original\r\nMIT terms\r\n'
    assert not (target / 'node_modules/dev-only').exists()
    assert_no_build_machine_paths(target)


@pytest.mark.parametrize('failure', ['license', 'empty', 'package', 'version'])
def test_web_licenses_fail_on_incomplete_or_stale_install(licenses, npm_tree, tmp_path, failure):
    package = npm_tree / 'node_modules/direct'
    if failure == 'license':
        (package / 'LICENSE').unlink()
    elif failure == 'empty':
        (package / 'LICENSE').write_bytes(b'')
    elif failure == 'package':
        (package / 'package.json').unlink()
    else:
        (package / 'package.json').write_text(json.dumps({'name': 'direct', 'version': '2.0'}))
    with pytest.raises((RuntimeError, FileNotFoundError)):
        licenses.web_licenses(npm_tree, tmp_path / 'licenses')


@pytest.mark.parametrize('change', ['missing', 'modified', 'escape', 'empty'])
def test_bundle_validates_all_manifest_license_files(bundle, change):
    checker, directory = bundle
    path = directory / 'licenses/web/node_modules/react/LICENSE'
    manifest = directory / 'licenses/web/manifest.json'
    if change == 'missing':
        # Use a non-representative file to exercise manifest validation.
        data = json.loads(manifest.read_text())
        data[0]['files'][0]['path'] = 'other/LICENSE'
        manifest.write_text(json.dumps(data))
    elif change == 'modified':
        path.write_bytes(b'changed')
    elif change == 'escape':
        data = json.loads(manifest.read_text())
        data[0]['files'][0]['path'] = '../../../ffmpeg/LICENSE.txt'
        manifest.write_text(json.dumps(data))
    else:
        manifest.write_text('[]')
    with pytest.raises(RuntimeError, match='[Ll]icense'):
        checker.check_bundle(directory)


@pytest.mark.parametrize('change', ['codec', 'ffmpeg', 'notice'])
def test_pyav_notice_matches_actual_dll_versions(bundle, monkeypatch, change):
    checker, directory = bundle
    if change == 'notice':
        (directory / 'THIRD-PARTY-NOTICES.txt').write_text('FFmpeg 8.0')
    else:
        monkeypatch.setattr(checker, 'pyav_versions', lambda directory:
                            ((62, 0, 0), '8.1.1') if change == 'codec' else ((62, 28, 101), '8.2'))
    with pytest.raises(RuntimeError, match='PyAV FFmpeg'):
        checker.check_bundle(directory)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Python 설치 구조(LICENSE.txt)')
@pytest.mark.parametrize('name,version', [
    ('ctranslate2', '4.8.3'), ('tokenizers', '0.23.3'),
    ('winrt-runtime', '3.2.1'), ('winrt-windows-media-ocr', '3.2.1'),
    ('winrt-windows-graphics-imaging', '3.2.1'), ('winrt-windows-storage-streams', '3.2.1'),
    ('winrt-windows-globalization', '3.2.1'), ('winrt-windows-foundation', '3.2.1'),
    ('winrt-windows-foundation-collections', '3.2.1'),
])
@pytest.mark.parametrize('change', ['valid', 'hash', 'version'])
def test_python_supplement_is_exact_and_verified(licenses, tmp_path, monkeypatch, name, version, change):
    from importlib.metadata import PathDistribution
    info = tmp_path / f'{name}.dist-info'
    info.mkdir()
    (info / 'METADATA').write_text(f'Name: {name}\nVersion: {version if change != "version" else "99.0"}\n')
    module = tmp_path / 'module.py'
    module.touch()
    (info / 'RECORD').write_text('module.py,,\n')
    monkeypatch.setattr(licenses.metadata, 'distributions', lambda: [PathDistribution(info)])
    if change == 'hash':
        source = tmp_path / f'{name}-{version}/LICENSE'
        source.parent.mkdir()
        source.write_text('changed')
        monkeypatch.setattr(licenses, 'LICENSE_SOURCES', tmp_path)
    if change != 'valid':
        with pytest.raises(RuntimeError, match='supplemental|Missing license originals'):
            licenses.python_licenses([('module', str(module), 'PYMODULE')], tmp_path / 'out')
    else:
        packages = licenses.python_licenses([('module', str(module), 'PYMODULE')], tmp_path / 'out')
        assert packages[0]['files'][0]['sha256'] == licenses.PYTHON_SUPPLEMENTS[name, version]['sha256']
        assert (tmp_path / 'out/python/LICENSE.txt').read_bytes() == Path(sys.base_prefix, 'LICENSE.txt').read_bytes()


def test_web_embedded_build_tools_are_collected(licenses, npm_tree, tmp_path, monkeypatch):
    monkeypatch.setattr(licenses, 'WEB_BUNDLED_BUILD_TOOLS', {'node_modules/dev-only'})
    packages = licenses.web_licenses(npm_tree, tmp_path / 'out')
    assert 'dev-only' in {p['name'] for p in packages}


def test_shipped_notices_have_no_build_machine_paths():
    root = Path(__file__).resolve().parents[1] / 'installer'
    assert_no_build_machine_paths(root / 'licenses')
    content = (root / 'THIRD-PARTY-NOTICES.txt').read_text(encoding='utf-8')
    assert not re.search(r'(?<![A-Za-z0-9])[A-Za-z]:[\\/]|/(?:home|Users)/|~[\\/]', content)
    assert str(Path.home()) not in content
    assert Path.home().as_posix() not in content


@pytest.mark.frontend_tools
def test_web_licenses_carry_bundled_font_ofl_text(packaging, licenses, tmp_path):
    """실제 웹 프로덕션 의존성에서 번들 글꼴의 라이선스 원문(SIL OFL 1.1)을 모아 설치물 필수 경로에 둔다."""
    frontend = Path(__file__).resolve().parents[1] / 'frontend'
    packages = licenses.web_licenses(frontend, tmp_path / 'web')
    font = next(p for p in packages if p['name'] == 'pretendard')
    path = tmp_path / 'web' / font['files'][0]['path']
    assert 'licenses/' + path.relative_to(tmp_path).as_posix() in packaging[1].REQUIRED_LICENSES
    assert 'SIL Open Font License, Version 1.1' in path.read_text(encoding='utf-8')
    assert 'pretendard 1.3.9' in (tmp_path / 'web/THIRD-PARTY-WEB.txt').read_text(encoding='utf-8')


def test_installer_requires_the_qt_font_files_the_app_registers(packaging):
    """웹 빌드가 토큰의 굵기마다 둔 정적 TrueType이 설치물 필수 파일이고, 앱이 등록하는 파일과 같다(Qt는 woff2를 읽지 못한다)."""
    from my_video_manager import theme
    web = Path(theme.__file__).with_name('web')
    assert theme.QT_FONT_DIRECTORY == web / 'qt-fonts'
    assert packaging[1].QT_FONTS == tuple(f'my_video_manager/web/qt-fonts/{name}' for name in theme.QT_FONT_FILES)
    assert all((theme.QT_FONT_DIRECTORY / name).stat().st_size for name in theme.QT_FONT_FILES)


def test_third_party_notices_match_pinned_ffmpeg_and_libmpv(packaging):
    bundle_ffmpeg = packaging[0]
    install_libmpv = importlib.import_module('install_libmpv')
    root = Path(__file__).resolve().parents[1]
    notices = (root / 'installer/THIRD-PARTY-NOTICES.txt').read_text(encoding='utf-8')

    assert f'FFmpeg {bundle_ffmpeg.VERSION} essentials (Gyan):' in notices
    assert f'Source: https://ffmpeg.org/releases/ffmpeg-{bundle_ffmpeg.VERSION}.tar.xz' in notices
    assert f'Build distribution: https://github.com/GyanD/codexffmpeg/releases/tag/{bundle_ffmpeg.VERSION}' in notices

    match = re.fullmatch(r'mpv-dev-x86_64-(\d{8})-git-([0-9a-f]+)\.7z', install_libmpv.NAME)
    assert match is not None
    tag, commit = match.groups()
    stem = install_libmpv.NAME.removesuffix('.7z')

    assert f'libmpv: shinchiro {stem}.' in notices
    assert f'Source: https://github.com/mpv-player/mpv/tree/{commit}' in notices
    assert f'Licensing: https://github.com/mpv-player/mpv/blob/{commit}/Copyright' in notices
    assert f'Binary distribution: https://github.com/shinchiro/mpv-winbuild-cmake/releases/tag/{tag}' in notices

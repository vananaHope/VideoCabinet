"""Inno에 넘기기 전 필수 자산과 CUDA 제외를 확인한다."""
import argparse
import ctypes
import os
import json
from pathlib import Path
import subprocess

from bundle_cuda import EXCLUDED_CUDA_DLL_PREFIXES
from bundle_licenses import PYTHON_METADATA_ONLY
from bundle_ffmpeg import EXECUTABLES, SHA256, URL, VERSION, digest
from bundle_qt import QT_BINARIES
from my_video_manager.web_tokens import web_tokens


# DirectML 런타임으로 바꾸며 922.8 MB가 953.5 MB로 늘어, 전과 비슷한 여유(약 27 MB)를 두고 올렸다(ADR-0011).
MAX_BUNDLE_BYTES = 980_000_000  # MB (decimal), not MiB
# 창·실행 파일·설치 프로그램·설치된 앱 목록이 쓰는 다중 크기 ICO. 저장소의 커밋 산출물과 같아야 한다(scripts/app_icon.py).
APP_ICON = 'my_video_manager/app.ico'
SOURCE_APP_ICON = Path(__file__).resolve().parents[1] / 'src' / APP_ICON
# 알림 영역(트레이) 아이콘. 같은 스크립트의 커밋 산출물과 같아야 한다. 빠지면 숨긴 창을 다시 열 곳이 안 보인다.
TRAY_ICON = 'my_video_manager/tray.ico'
SOURCE_TRAY_ICON = SOURCE_APP_ICON.with_name('tray.ico')
SOURCE_LICENSES_DIR = Path(__file__).resolve().parents[1] / 'installer' / 'licenses'
# DirectML 1.15.4 원문 정본 SHA-256 (출처: installer/license-sources/README.md).
DIRECTML_LICENSES = {
    'licenses/DirectML-LICENSE.txt': 'a05138e3a085ff60a44881eedfa58dccb03ecc1d7b1f6ae888418e8c2fec4b8d',
    'licenses/DirectML-ThirdPartyNotices.txt': '2c95795c13ff48a58b6ed916f37901c23d964b5d9d601af422f17ad2172e7950',
}
UNUSED_QT_PREFIXES = ("qt6quick3d", "qt63d", "qt6charts", "qt6graphs",
                      "qt6multimedia", "qt6virtualkeyboard", "qt6pdf", "qt6location")
REQUIRED_LICENSES = (
    'licenses/GPL-3.0.txt', 'licenses/GPL-2.0.txt', 'licenses/python/python/LICENSE.txt',
    'licenses/shadcn-ui-MIT.txt', 'licenses/python/manifest.json',
    'licenses/python/ctranslate2/LICENSE',
    'licenses/python/faster-whisper/metadata/LICENSE',
    'licenses/python/tokenizers/LICENSE',
    'licenses/python/av/metadata/licenses/LICENSE.txt',
    'licenses/python/onnxruntime-directml/onnxruntime/LICENSE',
    'licenses/python/onnxruntime-directml/onnxruntime/ThirdPartyNotices.txt',
    'licenses/DirectML-LICENSE.txt', 'licenses/DirectML-ThirdPartyNotices.txt',
    'licenses/web/THIRD-PARTY-WEB.txt', 'licenses/web/manifest.json',
    'licenses/web/node_modules/react/LICENSE',
    'licenses/web/node_modules/react-dom/LICENSE',
    'licenses/web/node_modules/pretendard/dist/LICENSE.txt',
)
# 웹 셸의 번들 글꼴: 토큰의 굵기마다 첫 렌더용 부분 집합과 그 밖의 글자용 전체 파일. Vite가 이름 뒤에 내용 해시를 붙인다.
BUNDLED_FONT_FAMILY = web_tokens()['typography']['font-sans'].split(',')[0].strip().strip('"')
BUNDLED_FONTS = tuple(f'my_video_manager/web/assets/{BUNDLED_FONT_FAMILY}-{stem}{kind}-*.woff2'
                      for stem in web_tokens()['bundled-font']['weights'].values() for kind in ('.subset', ''))
# 재생 화면·트레이 메뉴·공용 경고용 같은 글꼴의 정적 TrueType. Qt는 woff2를 읽지 못한다. 이름에 해시가 없다(theme.QT_FONT_FILES).
QT_FONTS = tuple(f'my_video_manager/web/qt-fonts/{BUNDLED_FONT_FAMILY}-{stem}.ttf'
                 for stem in web_tokens()['bundled-font']['weights'].values())


def check_licenses(directory):
    for kind in ('python', 'web'):
        base = directory / 'licenses' / kind
        packages = json.loads((base / 'manifest.json').read_text(encoding='utf-8'))
        if not packages:
            raise RuntimeError(f'Empty {kind} license manifest')
        for package in packages:
            files = package['files']
            if not files and not (kind == 'python' and package.get('metadata_only')
                                  and (package['name'], package.get('version')) in PYTHON_METADATA_ONLY
                                  and package.get('license') and package.get('urls')):
                raise RuntimeError(f'Missing license originals: {package["name"]}')
            for record in files:
                path = (base / record['path']).resolve()
                if not path.is_relative_to(base.resolve()) or not path.is_file() or digest(path) != record['sha256']:
                    raise RuntimeError(f'License file missing or changed: {record["path"]}')
    for relative, expected_sha256 in DIRECTML_LICENSES.items():
        source = SOURCE_LICENSES_DIR / Path(relative).name
        if not source.is_file() or digest(source) != expected_sha256:
            raise RuntimeError(f'DirectML 라이선스 정본 해시 불일치: {source.name}')
        bundled = directory / relative
        if not bundled.is_file() or digest(bundled) != expected_sha256:
            raise RuntimeError(f'DirectML 라이선스 파일 누락 또는 변조: {relative}')


def check_onnxruntime(directory):
    """ONNX Runtime은 DirectML 빌드 하나만 들어 있어야 한다(ADR-0011). CPU 빌드와 같은 폴더를 써서 섞이면 어느 쪽 DLL인지 알 수 없다."""
    packages = json.loads((directory / 'licenses/python/manifest.json').read_text(encoding='utf-8'))
    names = sorted(package['name'] for package in packages if package['name'].startswith('onnxruntime'))
    if names != ['onnxruntime-directml']:
        raise RuntimeError(f'ONNX Runtime 배포판이 onnxruntime-directml 하나가 아닙니다: {names}. '
                           'scripts/setup.ps1로 Python 환경을 다시 준비하세요.')


def pyav_versions(directory):
    libraries = directory / 'av.libs'
    codecs = list(libraries.glob('avcodec-*.dll'))
    utils = list(libraries.glob('avutil-*.dll'))
    if len(codecs) != 1 or len(utils) != 1:
        raise RuntimeError('PyAV FFmpeg DLL set missing or ambiguous')
    with os.add_dll_directory(str(libraries.resolve())):
        codec = ctypes.CDLL(str(codecs[0].resolve()))
        codec.avcodec_version.restype = ctypes.c_uint
        version = codec.avcodec_version()
        util = ctypes.CDLL(str(utils[0].resolve()))
        util.av_version_info.restype = ctypes.c_char_p
        return ((version >> 16, (version >> 8) & 255, version & 255),
                util.av_version_info().decode('ascii'))


def check_pyav(directory):
    version, ffmpeg = pyav_versions(directory)
    notices = (directory / 'THIRD-PARTY-NOTICES.txt').read_text(encoding='utf-8')
    if version != (62, 28, 101) or ffmpeg != '8.1.1' or (
            'PyAV 17.1.0 bundled FFmpeg 8.1.1' not in notices):
        raise RuntimeError(f'PyAV FFmpeg notice/version mismatch: {version}, {ffmpeg}')


def check_bundle(directory: Path):
    required = (
        'my-video-manager.exe', 'my_video_manager/web/index.html',
        'my_video_manager/web_tokens.json', APP_ICON, TRAY_ICON,
        'my_video_manager/build-version.txt', 'ffmpeg/ffmpeg.exe', 'ffmpeg/ffprobe.exe',
        'mpv/libmpv-2.dll', 'onnxruntime/capi/onnxruntime.dll', 'onnxruntime/capi/DirectML.dll',
        'PySide6/QtWebEngineProcess.exe',
        'PySide6/resources/icudtl.dat', 'PySide6/resources/qtwebengine_resources.pak',
        'PySide6/resources/qtwebengine_resources_100p.pak',
        'PySide6/resources/qtwebengine_resources_200p.pak',
        'PySide6/resources/v8_context_snapshot.bin',
        'PySide6/translations/qtwebengine_locales/ko.pak',
        'PySide6/translations/qtwebengine_locales/en-US.pak',
        'PySide6/plugins/platforms/qwindows.dll', 'PySide6/opengl32sw.dll',
        'ffmpeg/source.json', 'ffmpeg/LICENSE.txt', 'ffmpeg/README.txt',
        'THIRD-PARTY-NOTICES.txt', 'licenses/LGPL-3.0.txt',
    ) + REQUIRED_LICENSES + QT_FONTS + QT_BINARIES
    missing = [name for name in required if not (directory / name).is_file()
               or not (directory / name).stat().st_size]
    missing += [pattern for pattern in BUNDLED_FONTS
                if not any(path.stat().st_size for path in directory.glob(pattern))]
    cuda = [str(path.relative_to(directory)) for path in directory.rglob('*.dll')
            if path.name.lower().startswith(EXCLUDED_CUDA_DLL_PREFIXES)]
    unnecessary = [str(path.relative_to(directory)) for path in (directory / 'PySide6').rglob('*')
                   if path.is_file() and (path.name.lower().startswith(UNUSED_QT_PREFIXES) or '.debug.' in path.name.lower() or 'qml' in path.parts
                   or (path.parent.name == 'qtwebengine_locales' and path.name not in ('ko.pak', 'en-US.pak')))]
    if missing or cuda or unnecessary:
        raise RuntimeError(f'설치판 자산 검사 실패: missing={missing}, CUDA={cuda}, unnecessary={unnecessary}')
    if digest(directory / APP_ICON) != digest(SOURCE_APP_ICON):
        raise RuntimeError(f'설치판 앱 아이콘이 {SOURCE_APP_ICON.relative_to(SOURCE_APP_ICON.parents[2])}와 다릅니다')
    if digest(directory / TRAY_ICON) != digest(SOURCE_TRAY_ICON):
        raise RuntimeError(f'설치판 트레이 아이콘이 {SOURCE_TRAY_ICON.relative_to(SOURCE_TRAY_ICON.parents[2])}와 다릅니다')
    check_licenses(directory)
    check_onnxruntime(directory)
    check_pyav(directory)
    total_bytes = sum(path.stat().st_size for path in directory.rglob('*') if path.is_file())
    if total_bytes > MAX_BUNDLE_BYTES:
        raise RuntimeError(f'설치판 크기 상한 초과: {total_bytes} > {MAX_BUNDLE_BYTES} bytes')
    print(f'설치판 합계: {total_bytes} bytes (상한 {MAX_BUNDLE_BYTES})')
    manifest = json.loads((directory / 'ffmpeg/source.json').read_text(encoding='utf-8'))
    if (manifest.get('version'), manifest.get('url'), manifest.get('sha256')) != (VERSION, URL, SHA256):
        raise RuntimeError('FFmpeg 고정 출처·버전·SHA-256이 일치하지 않습니다.')
    for name in EXECUTABLES:
        executable = directory / 'ffmpeg' / name
        if manifest.get('files', {}).get(name) != digest(executable):
            raise RuntimeError(f'FFmpeg 실행 파일 SHA-256 불일치: {name}')
        result = subprocess.run([str(executable.resolve()), '-version'], capture_output=True,
                                text=True, encoding='utf-8', errors='replace', check=True, timeout=30)
        first_line = result.stdout.splitlines()[0] if result.stdout else ''
        if not first_line.startswith(f'{executable.stem} version {VERSION}-essentials_build-www.gyan.dev'):
            raise RuntimeError(f'FFmpeg 버전 불일치: {first_line}')
        print(first_line)
    result = subprocess.run([str((directory / 'my-video-manager.exe').resolve()), '--check-bundle-imports'],
                            cwd=directory, capture_output=True, text=True, errors='replace', timeout=60)
    if result.returncode or result.stdout.strip() != 'bundle-imports-ok':
        raise RuntimeError(f'설치판 import 검사 실패 ({result.returncode}): {result.stderr}')
    print('설치판 QtSvg·playback_icons·ui import, ONNX Runtime DirectML 빌드·Silero VAD, 필수 자산·ko/en-US 로캘·FFmpeg 해시 확인, CUDA DLL·QML·debug 리소스 없음')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    check_bundle(parser.parse_args().directory)

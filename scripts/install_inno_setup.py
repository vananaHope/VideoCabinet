"""고정 버전 Inno Setup 6.5.4를 공식 GitHub 릴리스에서 SHA-256 검증 후 무인 설치한다."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request

from install_libmpv import cache_lock

VERSION = '6.5.4'
NAME = f'innosetup-{VERSION}.exe'
URL = f'https://github.com/jrsoftware/issrc/releases/download/is-6_5_4/{NAME}'
SHA256 = 'fa73bf47a4da250d185d07561c2bfda387e5e20db77e4570004cf6a133cc10b1'
STAMP_FILENAME = 'mvm-inno-version.txt'


def default_install_dir() -> Path:
    local = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local'))
    return local / 'Programs/Inno Setup 6'


def cache_directory() -> Path:
    local = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local'))
    return local / 'my-video-manager/cache/inno-setup'


def expected_stamp() -> str:
    return f'{VERSION}:{SHA256}\n'


def verified(path: Path) -> bool:
    if not path.is_file():
        return False
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest() == SHA256


def is_installed(install_dir: Path) -> bool:
    compiler = install_dir / 'ISCC.exe'
    stamp = install_dir / STAMP_FILENAME
    if not compiler.is_file() or not stamp.is_file():
        return False
    try:
        return stamp.read_text(encoding='utf-8') == expected_stamp()
    except OSError:
        return False


def install(install_dir: Path, cache: Path, *, urlopen=None, run=None) -> Path:
    install_dir = install_dir.resolve()
    compiler = install_dir / 'ISCC.exe'
    if is_installed(install_dir):
        print(f'Verified cached Inno Setup {VERSION}: {compiler}', file=sys.stderr, flush=True)
        return compiler

    fetch = urllib.request.urlopen if urlopen is None else urlopen
    execute = subprocess.run if run is None else run
    cache.mkdir(parents=True, exist_ok=True)
    with cache_lock(cache, name=NAME):
        archive = cache / NAME
        partial = cache / f'{NAME}.part'
        partial.unlink(missing_ok=True)
        if not verified(archive):
            archive.unlink(missing_ok=True)
            print(f'Downloading {URL}', file=sys.stderr, flush=True)
            try:
                with fetch(URL, timeout=120) as response, partial.open('wb') as output:
                    shutil.copyfileobj(response, output)
                if not verified(partial):
                    raise RuntimeError('Inno Setup 다운로드 SHA-256 불일치. 설치를 중단합니다.')
                os.replace(partial, archive)
            finally:
                partial.unlink(missing_ok=True)
        else:
            print(f'Verified cached installer: {archive}', file=sys.stderr, flush=True)

        install_dir.mkdir(parents=True, exist_ok=True)
        execute(
            [str(archive), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
             '/CURRENTUSER', f'/DIR={install_dir}'],
            check=True, timeout=300,
        )
        if not compiler.is_file():
            raise RuntimeError(f'Inno Setup 설치 후 ISCC.exe를 찾을 수 없습니다: {compiler}')
        (install_dir / STAMP_FILENAME).write_text(expected_stamp(), encoding='utf-8')
    return compiler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install-dir', type=Path, default=default_install_dir())
    parser.add_argument('--cache-dir', type=Path, default=cache_directory())
    args = parser.parse_args(argv)
    compiler = install(args.install_dir, args.cache_dir)
    print(json.dumps({
        'version': VERSION,
        'compiler': str(compiler),
        'directory': str(compiler.parent),
    }, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

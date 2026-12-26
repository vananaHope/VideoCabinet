"""구독 CLI 3종의 공식 배포 채널 읽기. 원격 형식은 이 파일에서만 안다."""

from dataclasses import dataclass
import json
import re
from typing import Callable, Literal, Protocol

from .subscription_cli import version_key
from .update_http import UpdateCheckError, UrllibUpdateHttp

CODEX_LATEST_URL = 'https://api.github.com/repos/openai/codex/releases/latest'
CODEX_ASSET = 'codex-x86_64-pc-windows-msvc.exe'
CLAUDE_RELEASES_URL = 'https://downloads.claude.ai/claude-code-releases'
CLAUDE_PLATFORM = 'win32-x64'
# antigravity.google/api/releases.json은 실제 배포보다 늦어 자동 갱신기가 읽는 매니페스트를 쓴다.
ANTIGRAVITY_MANIFEST_URL = ('https://antigravity-cli-auto-updater-974169037036.us-central1.run.app'
                            '/manifests/windows_amd64.json')
ANTIGRAVITY_DOWNLOAD_PREFIX = 'https://storage.googleapis.com/antigravity-public/'
METADATA_LIMIT = 4 * 1024 * 1024
EXECUTABLE_LIMIT = 2 * 1024 * 1024 * 1024


class CliReleaseHttp(UrllibUpdateHttp):
    """앱 업데이트와 같은 HTTPS 규칙에 공식 CLI 채널의 호스트만 더한다."""

    HOSTS = UrllibUpdateHttp.HOSTS | frozenset({
        'downloads.claude.ai',
        'antigravity-cli-auto-updater-974169037036.us-central1.run.app',
        'storage.googleapis.com',
    })


class ReleaseHttp(Protocol):
    def get(self, url: str, *, max_bytes: int, cancellation=None) -> bytes: ...
    def download(self, url: str, *, size: int, write, cancellation=None) -> None: ...
    def content_length(self, url: str, *, max_bytes: int, cancellation=None) -> int: ...


@dataclass(frozen=True)
class CliRelease:
    version: str
    url: str
    size: int
    algorithm: Literal['sha256', 'sha512']
    digest: str  # 소문자 hex


def latest_release(cli: str, http: ReleaseHttp, cancellation=None) -> CliRelease:
    """공식 채널의 최신 Windows x64 실행 파일. 형식이 어긋나면 UpdateCheckError('invalid_release')."""
    try:
        return _READERS[cli](http, cancellation)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise UpdateCheckError('invalid_release') from None


def _version(value) -> str:
    version_key(value)
    return value


def _hex(value, length: int) -> str:
    if not isinstance(value, str) or not re.fullmatch(rf'[0-9a-fA-F]{{{length}}}', value):
        raise ValueError('digest')
    return value.lower()


def _size(value) -> int:
    if type(value) is not int or not 0 < value <= EXECUTABLE_LIMIT:
        raise ValueError('size')
    return value


def _https(value, prefix: str) -> str:
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError('url')
    return value


def _codex(http: ReleaseHttp, cancellation) -> CliRelease:
    release = json.loads(http.get(CODEX_LATEST_URL, max_bytes=METADATA_LIMIT, cancellation=cancellation))
    if release.get('draft', False) is not False or release.get('prerelease', False) is not False:
        raise ValueError('prerelease')
    tag = release['tag_name']
    if not isinstance(tag, str) or not tag.startswith('rust-v'):
        raise ValueError('tag')
    assets = [asset for asset in release['assets'] if asset['name'] == CODEX_ASSET]
    if len(assets) != 1:
        raise ValueError('asset')
    asset = assets[0]
    digest = asset['digest']
    if not isinstance(digest, str) or not digest.startswith('sha256:'):
        raise ValueError('digest')
    return CliRelease(_version(tag.removeprefix('rust-v')),
                      _https(asset['browser_download_url'], 'https://github.com/openai/codex/releases/download/'),
                      _size(asset['size']), 'sha256', _hex(digest.removeprefix('sha256:'), 64))


def _claude(http: ReleaseHttp, cancellation) -> CliRelease:
    version = _version(http.get(f'{CLAUDE_RELEASES_URL}/latest', max_bytes=64,
                                cancellation=cancellation).decode('ascii').strip())
    manifest = json.loads(http.get(f'{CLAUDE_RELEASES_URL}/{version}/manifest.json',
                                   max_bytes=METADATA_LIMIT, cancellation=cancellation))
    if 'version' in manifest and manifest['version'] != version:
        raise ValueError('manifest version')
    platform = manifest['platforms'][CLAUDE_PLATFORM]
    return CliRelease(version, f'{CLAUDE_RELEASES_URL}/{version}/{CLAUDE_PLATFORM}/claude.exe',
                      _size(platform['size']), 'sha256', _hex(platform['checksum'], 64))


def _antigravity(http: ReleaseHttp, cancellation) -> CliRelease:
    manifest = json.loads(http.get(ANTIGRAVITY_MANIFEST_URL, max_bytes=64 * 1024, cancellation=cancellation))
    url = _https(manifest['url'], ANTIGRAVITY_DOWNLOAD_PREFIX)
    version, digest = _version(manifest['version']), _hex(manifest['sha512'], 128)
    # 이 채널은 크기를 공개하지 않아 HEAD의 Content-Length를 쓴다.
    size = http.content_length(url, max_bytes=EXECUTABLE_LIMIT, cancellation=cancellation)
    return CliRelease(version, url, _size(size), 'sha512', digest)


_READERS: dict[str, Callable[[ReleaseHttp, object], CliRelease]] = {
    'codex': _codex,
    'claude': _claude,
    'antigravity': _antigravity,
}

"""공식 CLI 채널의 형식을 흉내 내는 가짜 HTTP. 네트워크를 쓰지 않는다."""
import hashlib
import json

from my_video_manager.cli_releases import (
    ANTIGRAVITY_MANIFEST_URL, CLAUDE_RELEASES_URL, CODEX_ASSET, CODEX_LATEST_URL,
)
from my_video_manager.update_http import UpdateCheckError


class FakeChannel:
    """get/download/content_length만 가진 객체. publish로 CLI별 최신 릴리스를 바꾼다."""

    def __init__(self, chunk=4):
        self.files, self.documents = {}, {}
        self.downloads = []
        self.failures = {}  # url → 그 주소에서 낼 예외
        self.chunk = chunk
        self.after_chunk = None  # 첫 조각을 쓴 뒤 부를 함수 (취소 재현)

    def publish(self, cli, version, payload, *, digest=None):
        sha256, sha512 = hashlib.sha256(payload).hexdigest(), hashlib.sha512(payload).hexdigest()
        if cli == 'codex':
            url = f'https://github.com/openai/codex/releases/download/rust-v{version}/{CODEX_ASSET}'
            self.documents[CODEX_LATEST_URL] = json.dumps({'tag_name': f'rust-v{version}', 'assets': [
                {'name': 'codex-aarch64-apple-darwin.tar.gz', 'browser_download_url': url + '.tgz',
                 'size': 1, 'digest': 'sha256:' + '0' * 64},
                {'name': CODEX_ASSET, 'browser_download_url': url, 'size': len(payload),
                 'digest': 'sha256:' + (digest or sha256)}]}).encode()
        elif cli == 'claude':
            url = f'{CLAUDE_RELEASES_URL}/{version}/win32-x64/claude.exe'
            self.documents[f'{CLAUDE_RELEASES_URL}/latest'] = f'{version}\n'.encode()
            self.documents[f'{CLAUDE_RELEASES_URL}/{version}/manifest.json'] = json.dumps({
                'version': version, 'platforms': {
                    'darwin-arm64': {'checksum': '0' * 64, 'size': 1},
                    'win32-x64': {'checksum': digest or sha256, 'size': len(payload)}}}).encode()
        else:
            url = f'https://storage.googleapis.com/antigravity-public/cli/{version}/agy.exe'
            self.documents[ANTIGRAVITY_MANIFEST_URL] = json.dumps({
                'version': version, 'url': url, 'sha512': digest or sha512}).encode()
        self.files[url] = payload
        return url

    def _fail(self, url):
        if url in self.failures:
            raise self.failures[url]

    def get(self, url, *, max_bytes, cancellation=None):
        self._fail(url)
        if url not in self.documents:
            raise UpdateCheckError('http_404')
        return self.documents[url]

    def content_length(self, url, *, max_bytes, cancellation=None):
        self._fail(url)
        return len(self.files[url])

    def download(self, url, *, size, write, cancellation=None):
        self.downloads.append(url)
        self._fail(url)
        payload = self.files[url]
        for start in range(0, len(payload), self.chunk):
            if cancellation is not None and cancellation.is_set():
                raise UpdateCheckError('cancelled')
            try:
                write(payload[start:start + self.chunk])
            except OSError:
                raise UpdateCheckError('storage') from None  # 실제 전송과 같은 변환
            if start == 0 and self.after_chunk:
                self.after_chunk()
        if len(payload) != size:
            raise UpdateCheckError('invalid_response')


class OfflineChannel:
    """어떤 요청도 하면 안 되는 자리에 둔다."""

    def get(self, *args, **kwargs):
        raise AssertionError('network used')

    download = content_length = get

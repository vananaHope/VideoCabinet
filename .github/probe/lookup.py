"""임시(#558): 공식 배포 파일의 이름·크기·SHA-256만 읽는다. 파일 본문은 내려받지 않는다. 병합 전에 지운다."""
import io
import json
import time
import urllib.request
import zipfile


def open_url(url, headers=None):
    for attempt in range(4):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'lookup', **(headers or {})}),
                                          timeout=60)
        except Exception as error:
            print('RETRY', url[:90], repr(error))
            time.sleep(5 * (attempt + 1))
    raise SystemExit(1)


def get(url):
    with open_url(url) as response:
        return json.load(response)


class Remote(io.RawIOBase):
    """ZIP 목록이 있는 끝부분만 Range로 읽는다."""

    def __init__(self, url, size):
        self.url, self.size, self.at = url, size, 0

    def seekable(self):
        return True

    def readable(self):
        return True

    def tell(self):
        return self.at

    def seek(self, offset, whence=0):
        self.at = offset + (0, self.at, self.size)[whence]
        return self.at

    def read(self, count=-1):
        end = self.size if count < 0 else min(self.size, self.at + count)
        if end <= self.at:
            return b''
        with open_url(self.url, {'Range': f'bytes={self.at}-{end - 1}'}) as response:
            assert response.status == 206
            data = response.read()
        self.at = end
        return data


releases = get('https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=8')
for release in releases:
    print('REL', release['tag_name'], release['published_at'], 'pre', release['prerelease'], len(release['assets']))
for release in releases[:2]:
    for asset in release['assets']:
        if 'win' in asset['name'] and 'arm64' not in asset['name']:
            print('ASSET', asset['name'], asset['size'], asset.get('digest'), asset['browser_download_url'])
for asset in releases[0]['assets']:
    if 'win' in asset['name'] and 'x64' in asset['name'] and any(k in asset['name'] for k in ('cuda', 'vulkan', 'cpu')):
        with zipfile.ZipFile(Remote(asset['browser_download_url'], asset['size'])) as archive:
            names = [(item.filename, item.file_size) for item in archive.infolist()]
        print('ZIP', asset['name'], sum(size for _, size in names))
        print('   ', [name for name, _ in names if name.lower().endswith(('.dll', '.txt')) or 'server' in name or 'LICENSE' in name])
for repo in ('google/gemma-4-E4B-it-qat-q4_0-gguf', 'google/gemma-4-12B-it-qat-q4_0-gguf',
             'google/gemma-4-26B-A4B-it-qat-q4_0-gguf'):
    info = get(f'https://huggingface.co/api/models/{repo}')
    print('REPO', repo, info['sha'], 'gated', info.get('gated'), [t for t in info.get('tags', []) if 'license' in t])
    for item in get(f'https://huggingface.co/api/models/{repo}/tree/{info["sha"]}?recursive=1'):
        print('  FILE', item['path'], item.get('size'), (item.get('lfs') or {}).get('oid'))

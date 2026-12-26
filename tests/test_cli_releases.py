"""공식 CLI 채널 형식 읽기와 HTTPS 전송 규칙. 네트워크를 쓰지 않는다."""
import json
from io import BytesIO
from urllib import error, response

import pytest

from cli_channel_fakes import FakeChannel
from my_video_manager.cli_releases import (
    ANTIGRAVITY_MANIFEST_URL, CLAUDE_RELEASES_URL, CODEX_LATEST_URL, CliReleaseHttp,
    latest_release,
)
from my_video_manager.update_http import UpdateCheckError, UrllibUpdateHttp


@pytest.mark.parametrize('cli, algorithm, length', [
    ('codex', 'sha256', 64), ('claude', 'sha256', 64), ('antigravity', 'sha512', 128)])
def test_each_channel_reads_the_windows_executable(cli, algorithm, length):
    channel = FakeChannel()
    url = channel.publish(cli, '1.6.4', b'executable bytes')
    release = latest_release(cli, channel)
    assert (release.version, release.url, release.size, release.algorithm) == ('1.6.4', url, 16, algorithm)
    assert len(release.digest) == length


def _change(channel, url, edit):
    document = json.loads(channel.documents[url])
    edit(document)
    channel.documents[url] = json.dumps(document).encode()


CODEX_CHANGES = [
    lambda d: d.update(tag_name='v0.180.0'),
    lambda d: d.update(prerelease=True),
    lambda d: d['assets'].pop(),
    lambda d: d['assets'][1].update(digest='sha1:' + '0' * 40),
    lambda d: d['assets'][1].update(size=0),
    lambda d: d['assets'][1].update(browser_download_url='https://example.com/codex.exe'),
    lambda d: d.update(assets=None),
]


@pytest.mark.parametrize('edit', CODEX_CHANGES)
def test_codex_format_change_is_invalid_release(edit):
    channel = FakeChannel()
    channel.publish('codex', '0.180.0', b'x')
    _change(channel, CODEX_LATEST_URL, edit)
    with pytest.raises(UpdateCheckError) as raised:
        latest_release('codex', channel)
    assert raised.value.kind == 'invalid_release'


@pytest.mark.parametrize('latest, edit', [
    (b'<html>', None),
    (b'2.1.358\n', lambda d: d['platforms'].pop('win32-x64')),
    (b'2.1.358\n', lambda d: d['platforms']['win32-x64'].update(checksum='zz')),
    (b'2.1.358\n', lambda d: d.update(version='2.1.357')),
])
def test_claude_format_change_is_invalid_release(latest, edit):
    channel = FakeChannel()
    channel.publish('claude', '2.1.358', b'x')
    channel.documents[f'{CLAUDE_RELEASES_URL}/latest'] = latest
    if edit:
        _change(channel, f'{CLAUDE_RELEASES_URL}/2.1.358/manifest.json', edit)
    with pytest.raises(UpdateCheckError) as raised:
        latest_release('claude', channel)
    assert raised.value.kind == 'invalid_release'


@pytest.mark.parametrize('edit', [
    lambda d: d.update(url='https://storage.googleapis.com/other-bucket/agy.exe'),
    lambda d: d.update(url='http://storage.googleapis.com/antigravity-public/agy.exe'),
    lambda d: d.update(sha512='0' * 64),
    lambda d: d.update(version='1.6'),
])
def test_antigravity_format_change_is_invalid_release(edit):
    channel = FakeChannel()
    channel.publish('antigravity', '1.6.4', b'x')
    _change(channel, ANTIGRAVITY_MANIFEST_URL, edit)
    with pytest.raises(UpdateCheckError) as raised:
        latest_release('antigravity', channel)
    assert raised.value.kind == 'invalid_release'


def test_transport_failures_keep_their_kind():
    channel = FakeChannel()
    channel.publish('codex', '0.180.0', b'x')
    channel.failures[CODEX_LATEST_URL] = UpdateCheckError('network')
    with pytest.raises(UpdateCheckError) as raised:
        latest_release('codex', channel)
    assert raised.value.kind == 'network'


class FakeOpener:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.calls = []

    def open(self, req, *, timeout):
        self.calls.append(req)
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        return step


def reply(data=b'', headers=None):
    result = response.addinfourl(BytesIO(data), headers or {}, 'https://example.invalid', 200)
    result.msg = 'ok'
    return result


@pytest.mark.parametrize('url', [
    f'{CLAUDE_RELEASES_URL}/latest', ANTIGRAVITY_MANIFEST_URL,
    'https://storage.googleapis.com/antigravity-public/cli/agy.exe'])
def test_cli_http_allows_official_channels_only_for_cli(url):
    assert CliReleaseHttp(opener=FakeOpener(reply(b'1'))).get(url, max_bytes=10) == b'1'
    with pytest.raises(UpdateCheckError) as raised:
        UrllibUpdateHttp(opener=FakeOpener(reply(b'1'))).get(url, max_bytes=10)
    assert raised.value.kind == 'unsafe_redirect'  # 앱 업데이트 호스트는 그대로다.


def test_cli_http_still_refuses_other_hosts_and_plain_http():
    for url in ('https://example.com/agy.exe', 'http://downloads.claude.ai/x'):
        with pytest.raises(UpdateCheckError) as raised:
            CliReleaseHttp(opener=FakeOpener(reply())).get(url, max_bytes=10)
        assert raised.value.kind == 'unsafe_redirect'


def test_content_length_sends_head_and_follows_redirect_policy():
    url = 'https://storage.googleapis.com/antigravity-public/cli/agy.exe'
    moved = error.HTTPError(url, 302, 'moved', {'Location': url + '?v=2'}, BytesIO())
    body = reply(b'', {'Content-Length': '1234'})
    opener = FakeOpener(moved, body)
    assert CliReleaseHttp(opener=opener).content_length(url, max_bytes=10_000) == 1234
    assert [req.get_method() for req in opener.calls] == ['HEAD', 'HEAD']
    assert opener.calls[1].full_url == url + '?v=2'


@pytest.mark.parametrize('headers, kind', [({}, 'invalid_response'),
                                           ({'Content-Length': '99999'}, 'response_too_large')])
def test_content_length_requires_a_bounded_length(headers, kind):
    url = 'https://storage.googleapis.com/antigravity-public/cli/agy.exe'
    with pytest.raises(UpdateCheckError) as raised:
        CliReleaseHttp(opener=FakeOpener(reply(b'', headers))).content_length(url, max_bytes=100)
    assert raised.value.kind == kind


def test_content_length_refuses_a_redirect_off_the_allowed_hosts():
    url = 'https://storage.googleapis.com/antigravity-public/cli/agy.exe'
    moved = error.HTTPError(url, 302, 'moved', {'Location': 'https://example.com/agy.exe'}, BytesIO())
    with pytest.raises(UpdateCheckError) as raised:
        CliReleaseHttp(opener=FakeOpener(moved)).content_length(url, max_bytes=100)
    assert raised.value.kind == 'unsafe_redirect'


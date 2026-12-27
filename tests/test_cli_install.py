"""앱 관리형 CLI 설치·업데이트·되돌리기·제거. 가짜 채널만 쓰고 결과는 폴더와 공개 API로 본다."""
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
from threading import Event, Thread
import time

import pytest

from cli_channel_fakes import FakeChannel, OfflineChannel
from my_video_manager import cli_install
from my_video_manager.cli_install import CliInstallError, ManagedClis
from my_video_manager.file_lock import exclusive_file_lock
from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS
from my_video_manager.update_http import UpdateCheckError

CLIS = tuple(SUBSCRIPTION_CLIS)


def folder(version, payload):
    return f'{version}-{hashlib.sha256(payload).hexdigest()[:12]}'


def pointer(tmp_path, cli):
    return json.loads((tmp_path / 'runtime/cli' / cli / 'active.json').read_text(encoding='utf-8'))


def entries(tmp_path, cli):
    return sorted(path.name for path in (tmp_path / 'runtime/cli' / cli).iterdir()
                  if path.name not in ('active.json', '.install.lock'))


@pytest.mark.parametrize('cli', CLIS)
def test_install_verifies_publishes_and_records(cli, tmp_path):
    channel = FakeChannel()
    payload = b'managed executable ' + cli.encode()
    channel.publish(cli, '1.0.0', payload)
    reports = []
    installed = ManagedClis(tmp_path, http=channel).install(cli, progress=lambda done, total: reports.append((done, total)))
    name = folder('1.0.0', payload)
    assert installed.version == '1.0.0' and installed.directory.name == name
    assert pointer(tmp_path, cli) == {'active': name, 'previous': None}
    assert entries(tmp_path, cli) == [name]  # .partial이 남지 않는다.
    executable = ManagedClis(tmp_path, http=OfflineChannel()).executable(cli)
    assert executable.name == SUBSCRIPTION_CLIS[cli].executable + '.exe'
    assert executable.read_bytes() == payload
    ready = json.loads((executable.parent / 'ready.json').read_text(encoding='utf-8'))
    assert ready['sha256'] == hashlib.sha256(payload).hexdigest() and ready['size'] == len(payload)
    assert reports[0] == (0, len(payload)) and reports[-1] == (len(payload), len(payload))


@pytest.mark.parametrize('cli', CLIS)
def test_hash_mismatch_is_rejected_and_active_kept(cli, tmp_path):
    channel = FakeChannel()
    channel.publish(cli, '1.0.0', b'good')
    managed = ManagedClis(tmp_path, http=channel)
    managed.install(cli)
    before = pointer(tmp_path, cli)
    wrong = 'f' * (128 if cli == 'antigravity' else 64)
    channel.publish(cli, '2.0.0', b'tampered', digest=wrong)
    with pytest.raises(CliInstallError) as raised:
        managed.install(cli)
    assert raised.value.kind == 'hash_mismatch'
    assert pointer(tmp_path, cli) == before
    assert entries(tmp_path, cli) == [folder('1.0.0', b'good')]
    assert managed.executable(cli).read_bytes() == b'good'


def test_first_install_hash_mismatch_leaves_nothing_usable(tmp_path):
    channel = FakeChannel()
    channel.publish('codex', '1.0.0', b'tampered', digest='0' * 64)
    managed = ManagedClis(tmp_path, http=channel)
    with pytest.raises(CliInstallError):
        managed.install('codex')
    assert managed.executable('codex') is None
    assert entries(tmp_path, 'codex') == []


def test_cancel_during_download_removes_partial_and_keeps_active(tmp_path):
    channel = FakeChannel()
    channel.publish('claude', '1.0.0', b'first version')
    managed = ManagedClis(tmp_path, http=channel)
    managed.install('claude')
    channel.publish('claude', '2.0.0', b'second version is longer')
    cancellation = Event()
    channel.after_chunk = cancellation.set
    with pytest.raises(CliInstallError) as raised:
        managed.install('claude', cancellation=cancellation)
    assert raised.value.kind == 'cancelled'
    assert entries(tmp_path, 'claude') == [folder('1.0.0', b'first version')]
    assert pointer(tmp_path, 'claude') == {'active': folder('1.0.0', b'first version'), 'previous': None}


@pytest.mark.parametrize('record', ['ready.json', 'active.json'])
def test_unreadable_cli_record_never_reports_a_working_install(tmp_path, deeply_nested_json, record):
    channel = FakeChannel()
    channel.publish('codex', '1.0.0', b'payload')
    managed = ManagedClis(tmp_path, http=channel)
    version = managed.install('codex')
    directory = version.directory if record == 'ready.json' else version.directory.parent
    (directory / record).write_text(deeply_nested_json)
    assert managed.executable('codex') is None
    assert version.executable.read_bytes() == b'payload'


def test_cancel_after_publishing_the_folder_completes_the_install(tmp_path, monkeypatch):
    channel = FakeChannel()
    channel.publish('claude', '1.0.0', b'first version')
    cancellation = Event()
    replace = Path.replace

    def replace_then_cancel(source, target):
        result = replace(source, target)
        cancellation.set()
        return result

    monkeypatch.setattr(Path, 'replace', replace_then_cancel)
    installed = ManagedClis(tmp_path, http=channel).install('claude', cancellation=cancellation)
    assert installed.version == '1.0.0'
    assert ManagedClis(tmp_path, http=channel).executable('claude') == installed.executable


def test_cancel_while_waiting_for_another_install(tmp_path):
    channel = FakeChannel()
    channel.publish('codex', '1.0.0', b'x')
    lock = tmp_path / 'runtime/cli/codex/.install.lock'
    cancellation = Event()
    with exclusive_file_lock(lock, Event(), lambda: None):
        Thread(target=lambda: (time.sleep(0.3), cancellation.set()), daemon=True).start()
        with pytest.raises(CliInstallError) as raised:
            ManagedClis(tmp_path, http=channel).install('codex', cancellation=cancellation)
    assert raised.value.kind == 'cancelled' and channel.downloads == []


@pytest.mark.parametrize('cli', CLIS)
def test_update_keeps_one_previous_rolls_back_and_cleans_older(cli, tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    for version in ('1.0.0', '2.0.0', '3.0.0'):
        channel.publish(cli, version, version.encode() * 3)
        managed.install(cli)
    v2, v3 = folder('2.0.0', b'2.0.0' * 3), folder('3.0.0', b'3.0.0' * 3)
    assert pointer(tmp_path, cli) == {'active': v3, 'previous': v2}
    assert entries(tmp_path, cli) == [v2, v3]  # 1.0.0은 정리된다.
    offline = ManagedClis(tmp_path, http=OfflineChannel())
    assert offline.rollback(cli).version == '2.0.0'
    assert offline.executable(cli).read_bytes() == b'2.0.0' * 3
    assert offline.installed(cli).previous.version == '3.0.0'
    assert offline.rollback(cli).version == '3.0.0'  # 다시 누르면 새 버전으로 돌아간다.
    assert entries(tmp_path, cli) == [v2, v3]


def test_rollback_without_previous(tmp_path):
    managed = ManagedClis(tmp_path, http=OfflineChannel())
    with pytest.raises(CliInstallError) as raised:
        managed.rollback('codex')
    assert raised.value.kind == 'no_previous'
    channel = FakeChannel()
    channel.publish('codex', '1.0.0', b'x')
    ManagedClis(tmp_path, http=channel).install('codex')
    with pytest.raises(CliInstallError) as raised:
        managed.rollback('codex')
    assert raised.value.kind == 'no_previous'


def test_rollback_refuses_a_previous_that_is_no_longer_ready(tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    for version in ('1.0.0', '2.0.0'):
        channel.publish('codex', version, version.encode())
        managed.install('codex')
    (tmp_path / 'runtime/cli/codex' / folder('1.0.0', b'1.0.0') / 'codex.exe').write_bytes(b'truncated!')
    with pytest.raises(CliInstallError) as raised:
        managed.rollback('codex')
    assert raised.value.kind == 'no_previous'
    assert managed.installed('codex').active.version == '2.0.0'


def test_reinstalling_the_same_release_downloads_nothing_and_keeps_previous(tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    for version in ('1.0.0', '2.0.0'):
        channel.publish('antigravity', version, version.encode())
        managed.install('antigravity')
    before = pointer(tmp_path, 'antigravity')
    channel.downloads.clear()
    assert managed.install('antigravity').version == '2.0.0'
    assert channel.downloads == []
    assert pointer(tmp_path, 'antigravity') == before


def test_installing_the_previous_release_again_swaps_without_download(tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    for version in ('1.0.0', '2.0.0'):
        channel.publish('codex', version, version.encode())
        managed.install('codex')
    channel.publish('codex', '1.0.0', b'1.0.0')  # 채널이 이전 버전으로 되돌아갔다.
    channel.downloads.clear()
    managed.install('codex')
    assert channel.downloads == []
    assert pointer(tmp_path, 'codex') == {'active': folder('1.0.0', b'1.0.0'), 'previous': folder('2.0.0', b'2.0.0')}


@pytest.mark.parametrize('failure, kind', [
    (UpdateCheckError('http_503'), 'channel_unavailable'),
    (UpdateCheckError('invalid_release'), 'channel_unavailable'),
    (UpdateCheckError('unsafe_redirect'), 'channel_unavailable'),
    (UpdateCheckError('network'), 'network'),
    (UpdateCheckError('timeout'), 'network'),
])
@pytest.mark.parametrize('cli', CLIS)
def test_channel_failure_points_to_the_official_guide(cli, failure, kind, tmp_path):
    channel = FakeChannel()
    channel.publish(cli, '1.0.0', b'x')
    for url in (*channel.documents, *channel.files):
        channel.failures[url] = failure
    with pytest.raises(CliInstallError) as raised:
        ManagedClis(tmp_path, http=channel).install(cli)
    assert raised.value.kind == kind
    assert raised.value.guide_url == SUBSCRIPTION_CLIS[cli].install_guide
    assert SUBSCRIPTION_CLIS[cli].install_guide in str(raised.value)
    assert 'http_503' not in str(raised.value)


def test_download_failure_removes_partial(tmp_path):
    channel = FakeChannel()
    url = channel.publish('codex', '1.0.0', b'payload')
    channel.failures[url] = UpdateCheckError('http_500')
    with pytest.raises(CliInstallError) as raised:
        ManagedClis(tmp_path, http=channel).install('codex')
    assert raised.value.kind == 'channel_unavailable'
    assert entries(tmp_path, 'codex') == []


def test_not_enough_space_downloads_nothing(tmp_path, monkeypatch):
    channel = FakeChannel()
    channel.publish('codex', '1.0.0', b'payload')
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: shutil._ntuple_diskusage(10, 10, 3))
    with pytest.raises(CliInstallError) as raised:
        ManagedClis(tmp_path, http=channel).install('codex')
    assert raised.value.kind == 'disk_full' and channel.downloads == []


def test_disk_full_while_writing_is_reported_as_disk_full(tmp_path, monkeypatch):
    channel = FakeChannel()
    channel.publish('codex', '1.0.0', b'payload')
    real_open = Path.open

    class FullFile:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def write(self, chunk):
            raise OSError(errno.ENOSPC, 'No space left on device')

    def open_(self, mode='r', *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        return FullFile(handle) if self.name == 'codex.exe' and 'w' in mode else handle

    monkeypatch.setattr(Path, 'open', open_)
    with pytest.raises(CliInstallError) as raised:
        ManagedClis(tmp_path, http=channel).install('codex')
    assert raised.value.kind == 'disk_full'
    assert entries(tmp_path, 'codex') == []


@pytest.mark.parametrize('leftover', ['partial', 'unready', 'temporary', 'broken_pointer'])
def test_install_recovers_from_an_interrupted_run(leftover, tmp_path):
    root = tmp_path / 'runtime/cli/codex'
    root.mkdir(parents=True)
    if leftover == 'partial':
        (root / '9.9.9.partial').mkdir()
        (root / '9.9.9.partial/codex.exe').write_bytes(b'half')
    elif leftover == 'unready':
        (root / folder('1.0.0', b'payload')).mkdir()
        (root / folder('1.0.0', b'payload') / 'codex.exe').write_bytes(b'pay')
    elif leftover == 'temporary':
        (root / 'active.json.abc.tmp').write_text('{"active"', encoding='utf-8')
    else:
        (root / 'active.json').write_text('{"active": ', encoding='utf-8')
    managed = ManagedClis(tmp_path, http=FakeChannel())
    assert managed.executable('codex') is None
    managed._http.publish('codex', '1.0.0', b'payload')
    managed.install('codex')
    assert entries(tmp_path, 'codex') == [folder('1.0.0', b'payload')]
    assert managed.executable('codex').read_bytes() == b'payload'


@pytest.mark.parametrize('name', ['../../o-aaaaaaaaaaaa', '/etc', '1.0.0-../../x', 3, None])
def test_pointer_cannot_escape_the_cli_folder(name, tmp_path):
    # 기록과 이름이 서로 맞는 폴더를 밖에 두어, 폴더 이름 검사만이 막게 한다.
    outside = tmp_path / 'runtime/o-aaaaaaaaaaaa'
    outside.mkdir(parents=True)
    (outside / 'codex.exe').write_bytes(b'x')
    (outside / 'ready.json').write_text(json.dumps({'version': '../../o', 'sha256': 'a' * 64,
                                                    'executable': 'codex.exe', 'size': 1}), encoding='utf-8')
    root = tmp_path / 'runtime/cli/codex'
    root.mkdir(parents=True)
    (root / 'active.json').write_text(json.dumps({'active': name, 'previous': name}), encoding='utf-8')
    managed = ManagedClis(tmp_path, http=OfflineChannel())
    assert managed.executable('codex') is None
    assert managed.installed('codex') == cli_install.ManagedCli(None, None)


def test_cleanup_failure_does_not_fail_the_install(tmp_path, monkeypatch):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    for version in ('1.0.0', '2.0.0'):
        channel.publish('codex', version, version.encode())
        managed.install('codex')
    old = folder('1.0.0', b'1.0.0')
    rmtree = shutil.rmtree

    def refuse_old(path, *args, **kwargs):
        if os.path.basename(path) == old:
            raise PermissionError('in use')
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, 'rmtree', refuse_old)
    channel.publish('codex', '3.0.0', b'3.0.0')
    assert managed.install('codex').version == '3.0.0'
    assert pointer(tmp_path, 'codex')['previous'] == folder('2.0.0', b'2.0.0')
    assert old in entries(tmp_path, 'codex')
    monkeypatch.setattr(shutil, 'rmtree', rmtree)
    channel.publish('codex', '4.0.0', b'4.0.0')
    managed.install('codex')
    assert entries(tmp_path, 'codex') == [folder('3.0.0', b'3.0.0'), folder('4.0.0', b'4.0.0')]


def test_pointer_write_failure_keeps_the_old_record(tmp_path, monkeypatch):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    channel.publish('codex', '1.0.0', b'1.0.0')
    managed.install('codex')
    before = pointer(tmp_path, 'codex')
    replace = os.replace

    def refuse_pointer(source, target, *args, **kwargs):
        if os.path.basename(target) == 'active.json':
            raise PermissionError('locked')
        return replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, 'replace', refuse_pointer)
    channel.publish('codex', '2.0.0', b'2.0.0')
    with pytest.raises(CliInstallError) as raised:
        managed.install('codex')
    assert raised.value.kind == 'storage'
    assert pointer(tmp_path, 'codex') == before
    assert not any(name.endswith('.tmp') for name in entries(tmp_path, 'codex'))
    monkeypatch.setattr(os, 'replace', replace)
    channel.downloads.clear()
    assert managed.install('codex').version == '2.0.0'
    assert channel.downloads == []  # 이미 준비된 폴더를 다시 쓴다.


class Gate:
    """replacing 자리에 두고 언제 지나갔는지와 그때의 기록을 남긴다."""

    def __init__(self, tmp_path, cli):
        self.active = tmp_path / 'runtime/cli' / cli / 'active.json'
        self.seen = []

    @contextmanager
    def __call__(self):
        before = self.active.read_text(encoding='utf-8')
        yield
        self.seen.append((before, self.active.read_text(encoding='utf-8') if self.active.exists() else None))


def test_only_replacing_a_copy_in_use_passes_the_gate(tmp_path):
    channel = FakeChannel()
    managed, gate = ManagedClis(tmp_path, http=channel), Gate(tmp_path, 'codex')
    channel.publish('codex', '1.0.0', b'one')
    managed.install('codex', replacing=gate)
    managed.install('codex', replacing=gate)  # 같은 릴리스라 바꿀 것이 없다.
    assert gate.seen == []
    channel.publish('codex', '2.0.0', b'two')
    managed.install('codex', replacing=gate)
    managed.rollback('codex', replacing=gate)
    managed.remove('codex', replacing=gate)
    names = [tuple(text and json.loads(text)['active'] for text in pair) for pair in gate.seen]
    one, two = folder('1.0.0', b'one'), folder('2.0.0', b'two')
    assert names == [(one, two), (two, one), (one, None)]


def test_cancelled_replacement_keeps_active_and_reuses_the_download(tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    channel.publish('codex', '1.0.0', b'one')
    managed.install('codex')
    channel.publish('codex', '2.0.0', b'two')

    @contextmanager
    def cancelled():
        raise CliInstallError('cancelled', '')
        yield

    with pytest.raises(CliInstallError):
        managed.install('codex', replacing=cancelled)
    assert managed.installed('codex').active.version == '1.0.0'
    downloads = len(channel.downloads)
    assert managed.install('codex').version == '2.0.0'
    assert len(channel.downloads) == downloads


@pytest.mark.parametrize('cli', CLIS)
def test_remove_deletes_every_version_and_can_repeat(cli, tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    for version in ('1.0.0', '2.0.0'):
        channel.publish(cli, version, version.encode())
        managed.install(cli)
    managed.remove(cli)
    assert entries(tmp_path, cli) == [] and managed.executable(cli) is None
    managed.remove(cli, replacing=lambda: pytest.fail('지울 사본이 없는데 기다렸다'))
    assert managed.install(cli).version == '2.0.0'
    assert managed.installed(cli).previous is None


@pytest.mark.parametrize('parent', ['runtime', 'runtime/cli', 'runtime/cli/codex'])
@pytest.mark.parametrize('action', ['install', 'remove', 'rollback'])
def test_managed_cli_leaves_linked_storage_alone(tmp_path, make_directory_link, parent, action):
    channel = FakeChannel()
    channel.publish('codex', '3.0.0', b'new')
    managed = ManagedClis(tmp_path, http=channel)
    link, outside = tmp_path / parent, tmp_path / 'separate'
    link.parent.mkdir(parents=True, exist_ok=True)
    outside.mkdir()
    make_directory_link(link, outside)
    root = outside / (tmp_path / 'runtime/cli/codex').relative_to(link)
    for name in ('2.0.0-aaaaaaaaaaaa', '1.0.0.partial'):
        (root / name).mkdir(parents=True)
        (root / name / 'note.txt').write_bytes(b'keep')
    (root / 'active.json').write_bytes(b'other')
    with pytest.raises(CliInstallError) as error:
        getattr(managed, action)('codex')
    assert error.value.kind == 'storage'
    assert sorted(p.name for p in root.iterdir()) == ['1.0.0.partial', '2.0.0-aaaaaaaaaaaa', 'active.json']
    assert (root / 'active.json').read_bytes() == b'other'
    for name in ('2.0.0-aaaaaaaaaaaa', '1.0.0.partial'):
        assert (root / name / 'note.txt').read_bytes() == b'keep'


@pytest.mark.parametrize('cli', CLIS)
def test_reinstall_repairs_same_size_damage_after_waiting_for_idle(cli, tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    channel.publish(cli, '1.0.0', b'old')
    old = managed.install(cli)
    channel.publish(cli, '2.0.0', b'good')
    active = managed.install(cli)
    active.executable.write_bytes(b'bad!')
    before = pointer(tmp_path, cli)

    @contextmanager
    def wait_for_idle():
        assert active.executable.read_bytes() == b'bad!'
        yield
        assert active.executable.read_bytes() == b'good'

    repaired = managed.install(cli, replacing=wait_for_idle)
    assert repaired.executable.read_bytes() == b'good'
    assert len(channel.downloads) == 3
    assert pointer(tmp_path, cli) == before
    assert managed.installed(cli).previous == old


@pytest.mark.parametrize('cli', CLIS)
def test_offline_rollback_rejects_same_size_damage_without_switching(cli, tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    channel.publish(cli, '1.0.0', b'good')
    previous = managed.install(cli)
    channel.publish(cli, '2.0.0', b'new')
    active = managed.install(cli)
    before = pointer(tmp_path, cli)
    previous.executable.write_bytes(b'bad!')
    with pytest.raises(CliInstallError) as failure:
        ManagedClis(tmp_path, http=OfflineChannel()).rollback(cli)
    assert failure.value.kind == 'hash_mismatch'
    assert pointer(tmp_path, cli) == before
    assert managed.executable(cli) == active.executable


def test_cancelled_repair_does_not_replace_or_remove_the_active_copy(tmp_path):
    channel = FakeChannel()
    managed = ManagedClis(tmp_path, http=channel)
    channel.publish('codex', '1.0.0', b'good')
    active = managed.install('codex')
    active.executable.write_bytes(b'bad!')
    cancellation = Event()

    @contextmanager
    def cancel_before_replacement():
        cancellation.set()
        yield

    with pytest.raises(CliInstallError) as failure:
        managed.install('codex', cancellation=cancellation, replacing=cancel_before_replacement)
    assert failure.value.kind == 'cancelled'
    assert managed.installed('codex').active == active
    assert active.executable.read_bytes() == b'bad!'
    assert entries(tmp_path, 'codex') == [active.directory.name]

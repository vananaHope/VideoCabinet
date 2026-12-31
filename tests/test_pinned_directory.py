"""PinnedDirectory의 핸들 고정, 상대 검증·삭제, 링크·교체 차단을 검증한다."""
import ctypes
import os
from pathlib import Path
import struct
import subprocess
import uuid

import pytest

from my_video_manager.pinned_directory import PinnedDirectory


def _make_junction(link: Path, target: Path) -> None:
    subprocess.run(
        ['cmd', '/d', '/c', 'mklink', '/J', str(link), str(target)],
        check=True,
        capture_output=True,
    )


def _set_inplace_junction(directory: Path, target: Path) -> None:
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    bad = wintypes.HANDLE(-1).value
    handle = k32.CreateFileW(str(directory), 0x40000000, 7, None, 3, 0x02000000 | 0x00200000, None)
    if handle == bad:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        sub = ('\\??\\' + str(target)).encode('utf-16-le')
        prt = str(target).encode('utf-16-le')
        body = struct.pack('<HHHH', 0, len(sub), len(sub) + 2, len(prt)) + sub + b'\0\0' + prt + b'\0\0'
        buf = struct.pack('<LHH', 0xA0000003, len(body), 0) + body
        returned = wintypes.DWORD()
        if not k32.DeviceIoControl(handle, 0x900A4, buf, len(buf), None, 0, ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(handle)


def _open_win_file(path: Path, share_mode: int) -> int:
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    handle = k32.CreateFileW(str(path), 0x80000000, share_mode, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _close_win_handle(handle: int) -> None:
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle(handle)


def _process_handle_count() -> int:
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessHandleCount.restype = wintypes.BOOL
    count = wintypes.DWORD()
    assert k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(count))
    return int(count.value)


def test_open_missing_file_and_link_directories(tmp_path):
    with pytest.raises(FileNotFoundError):
        PinnedDirectory(tmp_path / 'does-not-exist')

    regular_file = tmp_path / 'plain.txt'
    regular_file.write_bytes(b'hello')
    with pytest.raises(NotADirectoryError):
        PinnedDirectory(regular_file)

    target = tmp_path / 'real-dir'
    target.mkdir()
    link = tmp_path / 'linked-dir'
    if os.name == 'nt':
        _make_junction(link, target)
    else:
        os.symlink(target, link)
    try:
        with pytest.raises(NotADirectoryError):
            PinnedDirectory(link)
    finally:
        if os.name == 'nt':
            os.rmdir(link)
        else:
            link.unlink()


def test_invalid_file_names_are_rejected(tmp_path):
    directory = tmp_path / 'dir'
    directory.mkdir()
    with PinnedDirectory(directory) as pinned:
        for bad in ('', '.', '..', 'a/b', 'a\\b', 'a:ads', 'bad\x00name'):
            with pytest.raises(ValueError):
                pinned.open_file(bad)


def test_pinned_directory_allows_file_creation_and_replace_and_refuses_non_plain_targets(tmp_path):
    directory = tmp_path / 'dir'
    directory.mkdir()
    plain = directory / 'plain.jpg'
    plain.write_bytes(b'12345')

    hardlinked = directory / 'hardlinked.jpg'
    hardlinked.write_bytes(b'hl')
    os.link(hardlinked, tmp_path / 'other_link.jpg')

    subdir = directory / 'nested'
    subdir.mkdir()

    junction_target = tmp_path / 'jtarget'
    junction_target.mkdir()
    (junction_target / 'victim.txt').write_bytes(b'keep')
    inner_link = directory / 'inner_link'
    if os.name == 'nt':
        _make_junction(inner_link, junction_target)
    else:
        os.symlink(junction_target, inner_link)

    file_symlink = directory / 'file_sym.jpg'
    symlink_created = False
    try:
        os.symlink(plain, file_symlink)
        symlink_created = True
    except OSError:
        symlink_created = False

    try:
        with PinnedDirectory(directory) as pinned:
            tmp_new = directory / 'new.tmp'
            tmp_new.write_bytes(b'fresh')
            os.replace(tmp_new, directory / 'replaced.jpg')
            assert (directory / 'replaced.jpg').read_bytes() == b'fresh'

            if os.name == 'nt':
                with pytest.raises(OSError):
                    directory.rename(tmp_path / 'renamed-while-pinned')

            with pinned.open_file('hardlinked.jpg') as item:
                assert not item.is_plain_regular_file
                with pytest.raises(PermissionError):
                    item.delete()
            assert hardlinked.is_file()

            with pinned.open_file('nested') as item:
                assert not item.is_plain_regular_file
                with pytest.raises(PermissionError):
                    item.delete()
            assert subdir.is_dir()

            with pinned.open_file('inner_link') as item:
                assert not item.is_plain_regular_file
                with pytest.raises(PermissionError):
                    item.delete()
            assert inner_link.exists()
            assert (junction_target / 'victim.txt').is_file()

            if symlink_created:
                with pinned.open_file('file_sym.jpg') as item:
                    assert not item.is_plain_regular_file
                    with pytest.raises(PermissionError):
                        item.delete()
                assert file_symlink.is_symlink()

            with pinned.open_file('plain.jpg') as item:
                assert item.is_plain_regular_file
                assert item.size == 5
                item.delete()
            assert not plain.exists()

            with pytest.raises(FileNotFoundError):
                pinned.open_file('plain.jpg')
    finally:
        if symlink_created and file_symlink.is_symlink():
            file_symlink.unlink()
        if inner_link.exists() or inner_link.is_symlink():
            if os.name == 'nt':
                os.rmdir(inner_link)
            else:
                inner_link.unlink()


def test_parent_link_swap_after_pin_deletes_only_original_file(tmp_path):
    real_root = tmp_path / 'real'
    evil_root = tmp_path / 'evil'
    (real_root / 'sub').mkdir(parents=True)
    (evil_root / 'sub').mkdir(parents=True)
    real_file = real_root / 'sub' / 'target.jpg'
    evil_file = evil_root / 'sub' / 'target.jpg'
    real_file.write_bytes(b'real-data')
    evil_file.write_bytes(b'evil-victim')

    parent_link = tmp_path / 'data'
    if os.name == 'nt':
        _make_junction(parent_link, real_root)
    else:
        os.symlink(real_root, parent_link)
    try:
        with PinnedDirectory(parent_link / 'sub') as pinned:
            if os.name == 'nt':
                os.rmdir(parent_link)
                _make_junction(parent_link, evil_root)
            else:
                parent_link.unlink()
                os.symlink(evil_root, parent_link)
            assert (parent_link / 'sub' / 'target.jpg').read_bytes() == b'evil-victim'

            with pinned.open_file('target.jpg') as item:
                assert item.is_plain_regular_file
                item.delete()

        assert not real_file.exists()
        assert evil_file.read_bytes() == b'evil-victim'
    finally:
        if parent_link.exists() or parent_link.is_symlink():
            if os.name == 'nt':
                os.rmdir(parent_link)
            else:
                parent_link.unlink()


@pytest.mark.skipif(os.name != 'nt', reason='Windows 전용 파일 공유·제자리 junction 동작')
def test_windows_share_delete_semantics_inplace_junction_and_handle_leak(tmp_path):
    directory = tmp_path / 'dir'
    directory.mkdir()

    locked = directory / 'no_share_delete.jpg'
    locked.write_bytes(b'locked')
    shared = directory / 'with_share_delete.jpg'
    shared.write_bytes(b'shared')

    h_locked = _open_win_file(locked, share_mode=0x1 | 0x2)
    h_shared = _open_win_file(shared, share_mode=0x1 | 0x2 | 0x4)
    try:
        with PinnedDirectory(directory) as pinned:
            with pytest.raises(OSError):
                pinned.open_file('no_share_delete.jpg')
            assert locked.is_file()

            with pinned.open_file('with_share_delete.jpg') as item:
                assert item.is_plain_regular_file
                item.delete()
            assert not shared.exists()
    finally:
        _close_win_handle(h_locked)
        _close_win_handle(h_shared)

    victim = tmp_path / 'victim'
    victim.mkdir()
    victim_file = victim / 'important.txt'
    victim_file.write_bytes(b'do-not-delete')
    inplace_dir = tmp_path / 'inplace'
    inplace_dir.mkdir()
    (inplace_dir / 'important.txt').write_bytes(b'temp')
    try:
        with PinnedDirectory(inplace_dir) as pinned:
            (inplace_dir / 'important.txt').rename(tmp_path / 'moved-out.txt')
            _set_inplace_junction(inplace_dir, victim)
            assert (inplace_dir / 'important.txt').read_bytes() == b'do-not-delete'
            with pytest.raises(OSError):
                pinned.open_file('important.txt')
        assert victim_file.read_bytes() == b'do-not-delete'
    finally:
        if inplace_dir.exists():
            os.rmdir(inplace_dir)

    leak_dir = tmp_path / 'leak'
    leak_dir.mkdir()
    before_handles = _process_handle_count()
    for idx in range(30):
        f = leak_dir / f'f{idx}.jpg'
        f.write_bytes(b'x')
        with PinnedDirectory(leak_dir) as pinned:
            with pinned.open_file(f.name) as item:
                item.delete()
    after_handles = _process_handle_count()
    assert after_handles - before_handles < 10
    renamed = tmp_path / 'leak-renamed'
    leak_dir.rename(renamed)
    renamed.rmdir()


@pytest.mark.skipif(os.name != 'nt', reason='Windows 전용 파일 재파싱 지점 검증')
def test_windows_file_reparse_point_is_refused_and_preserved(tmp_path):
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    directory = tmp_path / 'dir'
    directory.mkdir()
    target = directory / 'reparse_file.jpg'
    target.write_bytes(b'payload')

    reparse_tag = 0x00000100
    reparse_guid = uuid.UUID('12345678-1234-5678-1234-567812345678').bytes_le
    reparse_data = b'custom-reparse'
    bad = wintypes.HANDLE(-1).value
    reparse_set = False

    handle = k32.CreateFileW(str(target), 0x40000000, 7, None, 3, 0x00200000, None)
    if handle == bad:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        buf = struct.pack('<LHH16s', reparse_tag, len(reparse_data), 0, reparse_guid) + reparse_data
        returned = wintypes.DWORD()
        if not k32.DeviceIoControl(handle, 0x000900A4, buf, len(buf), None, 0, ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
        reparse_set = True
    finally:
        k32.CloseHandle(handle)

    try:
        with PinnedDirectory(directory) as pinned:
            with pinned.open_file(target.name) as item:
                assert not item.is_plain_regular_file
                with pytest.raises(PermissionError):
                    item.delete()
        assert target.name in {entry.name for entry in directory.iterdir()}
    finally:
        if reparse_set:
            clear_handle = k32.CreateFileW(str(target), 0x40000000, 7, None, 3, 0x00200000, None)
            if clear_handle != bad:
                try:
                    del_buf = struct.pack('<LHH16s', reparse_tag, 0, 0, reparse_guid)
                    returned = wintypes.DWORD()
                    k32.DeviceIoControl(
                        clear_handle, 0x000900AC, del_buf, len(del_buf), None, 0, ctypes.byref(returned), None,
                    )
                finally:
                    k32.CloseHandle(clear_handle)


@pytest.mark.skipif(os.name != 'nt', reason='Windows 전용 FileDispositionInfo 대체 검증')
def test_windows_file_disposition_fallback_only_for_unsupported_errors(tmp_path, monkeypatch):
    from my_video_manager import pinned_directory as pinned_mod

    real_kernel32 = pinned_mod._kernel32
    directory = tmp_path / 'dir'
    directory.mkdir()

    def make_proxy(injected_error: int, calls: list[int]):
        class _Kernel32Proxy:
            def __getattr__(self, attr: str):
                return getattr(real_kernel32, attr)

            def SetFileInformationByHandle(self, handle, info_class, buf, size):
                calls.append(int(info_class))
                if int(info_class) == 21:
                    ctypes.set_last_error(injected_error)
                    return 0
                return real_kernel32.SetFileInformationByHandle(handle, info_class, buf, size)

        return _Kernel32Proxy()

    for err in (1, 50, 87):
        target = directory / f'fallback_{err}.jpg'
        target.write_bytes(b'delete-me')
        calls: list[int] = []
        monkeypatch.setattr(pinned_mod, '_kernel32', make_proxy(err, calls))
        with PinnedDirectory(directory) as pinned:
            with pinned.open_file(target.name) as item:
                item.delete()
        assert calls == [21, 4]
        assert not target.exists()

    for err in (5, 32):
        target = directory / f'no_fallback_{err}.jpg'
        target.write_bytes(b'keep-me')
        calls = []
        monkeypatch.setattr(pinned_mod, '_kernel32', make_proxy(err, calls))
        with PinnedDirectory(directory) as pinned:
            with pinned.open_file(target.name) as item:
                with pytest.raises(OSError) as exc_info:
                    item.delete()
        assert exc_info.value.winerror == err
        assert calls == [21]
        assert target.is_file() and target.read_bytes() == b'keep-me'

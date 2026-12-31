"""정리 대상 폴더를 핸들에 고정하고 그 핸들 기준 상대 이름으로만 일반 파일을 검증·삭제한다.

정리를 시작한 뒤의 폴더 교체(이름 변경 뒤 junction/symlink 생성, 제자리 재파싱 지점 설정,
상위 junction 바꿔치기)를 막는다. 시작할 때 이미 데이터 폴더의 상위 경로가 다른 곳을
가리키고 있었다면 사용자가 그 데이터 폴더를 고른 것으로 본다.
"""
import ctypes
import errno
import os
from pathlib import Path
import stat


def _validate_single_name(name: str) -> str:
    if (
        not name
        or name in ('.', '..')
        or '/' in name
        or '\\' in name
        or ':' in name
        or '\x00' in name
    ):
        raise ValueError(f'안전하지 않은 파일 이름입니다: {name!r}')
    return name


if os.name == 'nt':
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _ntdll = ctypes.WinDLL('ntdll', use_last_error=True)

    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _FILE_LIST_DIRECTORY = 0x00000001
    _FILE_TRAVERSE = 0x00000020
    _FILE_READ_ATTRIBUTES = 0x00000080
    _DELETE = 0x00010000
    _SYNCHRONIZE = 0x00100000
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _OPEN_EXISTING = 3
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_ATTRIBUTE_DIRECTORY = 0x00000010
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
    _OBJ_CASE_INSENSITIVE = 0x00000040
    _FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
    _FILE_OPEN_REPARSE_POINT = 0x00200000
    _FILE_DISPOSITION_INFO = 4
    _FILE_DISPOSITION_INFO_EX = 21
    _FILE_DISPOSITION_DELETE = 0x00000001
    _FILE_DISPOSITION_POSIX_SEMANTICS = 0x00000002
    _DISPOSITION_EX_FALLBACK_ERRORS = (1, 50, 87)

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ('dwFileAttributes', wintypes.DWORD),
            ('ftCreationTime', wintypes.FILETIME),
            ('ftLastAccessTime', wintypes.FILETIME),
            ('ftLastWriteTime', wintypes.FILETIME),
            ('dwVolumeSerialNumber', wintypes.DWORD),
            ('nFileSizeHigh', wintypes.DWORD),
            ('nFileSizeLow', wintypes.DWORD),
            ('nNumberOfLinks', wintypes.DWORD),
            ('nFileIndexHigh', wintypes.DWORD),
            ('nFileIndexLow', wintypes.DWORD),
        ]

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ('Length', wintypes.USHORT),
            ('MaximumLength', wintypes.USHORT),
            ('Buffer', wintypes.LPWSTR),
        ]

    class _OBJECT_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ('Length', wintypes.ULONG),
            ('RootDirectory', wintypes.HANDLE),
            ('ObjectName', ctypes.POINTER(_UNICODE_STRING)),
            ('Attributes', wintypes.ULONG),
            ('SecurityDescriptor', wintypes.LPVOID),
            ('SecurityQualityOfService', wintypes.LPVOID),
        ]

    class _IO_STATUS_BLOCK(ctypes.Structure):
        _fields_ = [
            ('Status', ctypes.c_void_p),
            ('Information', ctypes.c_void_p),
        ]

    class _FILE_DISPOSITION_INFO_STRUCT(ctypes.Structure):
        _fields_ = [('DeleteFile', wintypes.BOOLEAN)]

    class _FILE_DISPOSITION_INFO_EX_STRUCT(ctypes.Structure):
        _fields_ = [('Flags', wintypes.DWORD)]

    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    _kernel32.GetFileInformationByHandle.restype = wintypes.BOOL

    _kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetFileInformationByHandle.restype = wintypes.BOOL

    _ntdll.NtOpenFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        ctypes.POINTER(_OBJECT_ATTRIBUTES),
        ctypes.POINTER(_IO_STATUS_BLOCK),
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    _ntdll.NtOpenFile.restype = ctypes.c_ulong

    _ntdll.RtlNtStatusToDosError.argtypes = [ctypes.c_ulong]
    _ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG


class PinnedFile:
    def __init__(self, name: str, size: int, is_plain_regular_file: bool, *,
                 win_handle: int | None = None, posix_dir_fd: int | None = None):
        self.name = name
        self.size = size
        self.is_plain_regular_file = is_plain_regular_file
        self._win_handle = win_handle
        self._posix_dir_fd = posix_dir_fd
        self._closed = False

    def __enter__(self) -> 'PinnedFile':
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if os.name == 'nt' and self._win_handle is not None:
            handle, self._win_handle = self._win_handle, None
            _kernel32.CloseHandle(handle)
        self._posix_dir_fd = None

    def delete(self) -> None:
        if self._closed:
            raise ValueError('이미 닫힌 파일 핸들입니다.')
        if not self.is_plain_regular_file:
            raise PermissionError(f'지울 수 없는 파일입니다: {self.name}')
        if os.name == 'nt':
            info_ex = _FILE_DISPOSITION_INFO_EX_STRUCT(
                _FILE_DISPOSITION_DELETE | _FILE_DISPOSITION_POSIX_SEMANTICS
            )
            ok = _kernel32.SetFileInformationByHandle(
                self._win_handle,
                _FILE_DISPOSITION_INFO_EX,
                ctypes.byref(info_ex),
                ctypes.sizeof(info_ex),
            )
            if not ok:
                err = ctypes.get_last_error()
                if err in _DISPOSITION_EX_FALLBACK_ERRORS:
                    info = _FILE_DISPOSITION_INFO_STRUCT(1)
                    if not _kernel32.SetFileInformationByHandle(
                        self._win_handle,
                        _FILE_DISPOSITION_INFO,
                        ctypes.byref(info),
                        ctypes.sizeof(info),
                    ):
                        raise ctypes.WinError(ctypes.get_last_error())
                else:
                    raise ctypes.WinError(err)
        else:
            os.unlink(self.name, dir_fd=self._posix_dir_fd)


class PinnedDirectory:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._win_handle: int | None = None
        self._posix_fd: int | None = None
        self._closed = False
        if os.name == 'nt':
            handle = _kernel32.CreateFileW(
                str(self.path),
                _FILE_LIST_DIRECTORY | _FILE_TRAVERSE | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if handle == _INVALID_HANDLE_VALUE:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                info = _BY_HANDLE_FILE_INFORMATION()
                if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                    raise ctypes.WinError(ctypes.get_last_error())
                attrs = info.dwFileAttributes
                if (attrs & _FILE_ATTRIBUTE_REPARSE_POINT) or not (attrs & _FILE_ATTRIBUTE_DIRECTORY):
                    raise NotADirectoryError(f'링크이거나 일반 폴더가 아닙니다: {self.path}')
            except BaseException:
                _kernel32.CloseHandle(handle)
                raise
            self._win_handle = handle
        else:
            flags = (
                os.O_RDONLY
                | getattr(os, 'O_DIRECTORY', 0)
                | getattr(os, 'O_NOFOLLOW', 0)
                | getattr(os, 'O_CLOEXEC', 0)
            )
            try:
                fd = os.open(self.path, flags)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise NotADirectoryError(error.errno, error.strerror, str(self.path)) from error
                raise
            try:
                info = os.fstat(fd)
                if not stat.S_ISDIR(info.st_mode):
                    raise NotADirectoryError(f'일반 폴더가 아닙니다: {self.path}')
            except BaseException:
                os.close(fd)
                raise
            self._posix_fd = fd

    def __enter__(self) -> 'PinnedDirectory':
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if os.name == 'nt' and self._win_handle is not None:
            handle, self._win_handle = self._win_handle, None
            _kernel32.CloseHandle(handle)
        elif self._posix_fd is not None:
            fd, self._posix_fd = self._posix_fd, None
            os.close(fd)

    def open_file(self, name: str) -> PinnedFile:
        _validate_single_name(name)
        if self._closed:
            raise ValueError('이미 닫힌 폴더 핸들입니다.')
        if os.name == 'nt':
            encoded_len = len(name.encode('utf-16-le'))
            name_buf = ctypes.create_unicode_buffer(name)
            ustr = _UNICODE_STRING(
                encoded_len,
                encoded_len + 2,
                ctypes.cast(name_buf, wintypes.LPWSTR),
            )
            obj_attr = _OBJECT_ATTRIBUTES(
                ctypes.sizeof(_OBJECT_ATTRIBUTES),
                self._win_handle,
                ctypes.pointer(ustr),
                _OBJ_CASE_INSENSITIVE,
                None,
                None,
            )
            file_handle = wintypes.HANDLE()
            io_status = _IO_STATUS_BLOCK()
            status = _ntdll.NtOpenFile(
                ctypes.byref(file_handle),
                _DELETE | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE,
                ctypes.byref(obj_attr),
                ctypes.byref(io_status),
                _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
                _FILE_OPEN_REPARSE_POINT | _FILE_SYNCHRONOUS_IO_NONALERT,
            )
            if status != 0:
                dos_error = _ntdll.RtlNtStatusToDosError(status)
                raise ctypes.WinError(dos_error)
            handle = file_handle.value
            try:
                info = _BY_HANDLE_FILE_INFORMATION()
                if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                    raise ctypes.WinError(ctypes.get_last_error())
                attrs = info.dwFileAttributes
                is_plain = (
                    not (attrs & _FILE_ATTRIBUTE_REPARSE_POINT)
                    and not (attrs & _FILE_ATTRIBUTE_DIRECTORY)
                    and info.nNumberOfLinks == 1
                )
                size = ((info.nFileSizeHigh << 32) | info.nFileSizeLow) if is_plain else 0
            except BaseException:
                _kernel32.CloseHandle(handle)
                raise
            return PinnedFile(name, size, is_plain, win_handle=handle)

        info = os.stat(name, dir_fd=self._posix_fd, follow_symlinks=False)
        is_plain = (
            not stat.S_ISLNK(info.st_mode)
            and stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
        )
        size = info.st_size if is_plain else 0
        return PinnedFile(name, size, is_plain, posix_dir_fd=self._posix_fd)

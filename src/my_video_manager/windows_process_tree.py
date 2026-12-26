"""Windows 프로세스 트리에서 이름을 아는 것만 끝낸다. 자식으로 뜬 브라우저처럼 남겨야 하는 것이 있을 때 쓴다."""

from collections.abc import Collection
import ctypes
from ctypes import wintypes


class _ProcessEntry(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


def _kernel32():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, arguments, result in (
            ("CreateToolhelp32Snapshot", [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            ("Process32FirstW", [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)], wintypes.BOOL),
            ("Process32NextW", [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)], wintypes.BOOL),
            ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            ("GetProcessTimes", [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4, wintypes.BOOL),
            ("TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL)):
        function = getattr(api, name)
        function.argtypes, function.restype = arguments, result
    return api


def _children(api) -> dict[int, list[tuple[int, str]]]:
    snapshot = api.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    children = {}
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        available = api.Process32FirstW(snapshot, ctypes.byref(entry))
        while available:
            children.setdefault(entry.th32ParentProcessID, []).append((entry.th32ProcessID, entry.szExeFile.lower()))
            available = api.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        api.CloseHandle(snapshot)
    return children


def _started(api, process) -> int:
    created, *others = (wintypes.FILETIME() for _ in range(4))
    if not api.GetProcessTimes(process, ctypes.byref(created), *(ctypes.byref(item) for item in others)):
        raise ctypes.WinError(ctypes.get_last_error())
    return created.dwHighDateTime << 32 | created.dwLowDateTime


def terminate_named_tree(pid: int, names: Collection[str]) -> None:
    """pid와, 거기서 names에 든 프로세스만 거쳐 닿는 자손을 끝낸다. 다른 이름의 자손과 그 아래는 그대로 둔다.

    pid의 핸들은 호출자가 쥐고 있어야 한다. 그래야 번호가 다른 프로세스에 다시 쓰이지 않는다.
    """
    api = _kernel32()
    children = _children(api)
    opened = []
    try:
        def visit(target, earliest):
            process = api.OpenProcess(0x1001, False, target)  # QUERY_LIMITED_INFORMATION | TERMINATE
            if not process:
                return  # 이미 끝났다.
            opened.append(process)
            started = _started(api, process)
            if started < earliest:
                # 부모 번호는 부모가 끝나도 남는다. 부모보다 먼저 시작했다면 같은 번호를 쓰던 옛 프로세스의 자식이다.
                opened.pop()
                api.CloseHandle(process)
                return
            for child, name in children.get(target, ()):
                if name in names and child != target:
                    visit(child, started)

        visit(pid, 0)
        for process in opened:
            api.TerminateProcess(process, 1)
    finally:
        for process in opened:
            api.CloseHandle(process)

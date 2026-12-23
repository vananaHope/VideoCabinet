"""실제 창에서 설치 파일의 "이미 설치됨" 선택 화면과 제거 프로그램의 사용자 데이터 삭제를 확인한다.

시험 빌드(IsolatedTest + MaintenanceTestAppId + MaintenanceTestProfile)를 실행한다. 제거 키 이름, 기본 설치 폴더,
사용자 데이터 폴더의 부모가 모두 컴파일된 임시 폴더라서 제품의 제거 키, 실제 설치 폴더, 실제 데이터 폴더를 쓰지 않는다.
시나리오 3만 기본 IsolatedTest 빌드를 하나 더 띄운다. 이 빌드는 제품 AppId를 쓰지만 제거 프로그램과 설치 기록을 만들지도
읽지도 않으며, 임시 폴더를 /DIR=로 주고 마법사를 취소해 아무것도 설치하지 않는다.
시작과 끝에서 실제 데이터 폴더·설치 폴더·제품 제거 키의 상태를 읽기 전용으로 비교하고, 하나라도 다르면 실패한다.
창은 이 스크립트가 띄운 프로세스(Job) 것만 창 핸들로 조작하고 키 입력을 보내지 않는다. 한 번에 하나만 실행한다.

    .venv/Scripts/python.exe scripts/check_installer_maintenance.py --output <폴더>
"""
import _winapi
import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import winreg
import zlib

import installer_metadata
import patch_payload
from my_video_manager.app_version import DISPLAY_NAME
from my_video_manager.runtime_fingerprint import FILENAME, make_runtime_fingerprint

ROOT = Path(__file__).resolve().parents[1]
SETUP_SCRIPT = ROOT / 'installer/my-video-manager.iss'
DATA_FOLDER = '.my-video-manager'
UNINSTALL_KEYS = r'Software\Microsoft\Windows\CurrentVersion\Uninstall'
PRODUCT_KEY = UNINSTALL_KEYS + r'\{C50CA559-BED4-4FA2-AD83-C399DAEF2FBD}_is1'
TEST_APP_ID_PREFIX = 'VideoCabinet-MaintenanceTest-'
INSTALLED, OLDER, NEWER = '1.9.0', '1.8.0', '1.10.0'
OLDER_THAN_ANY_RELEASE = '0.0.1'
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

WM_COMMAND, WM_CLOSE, WM_GETTEXT, WM_GETTEXTLENGTH = 0x0111, 0x0010, 0x000D, 0x000E
BM_GETCHECK, DM_GETDEFID, DC_HASDEFID, TDM_CLICK_BUTTON = 0x00F0, 0x0400, 0x534B, 0x0400 + 102
LB_GETTEXT, LB_GETTEXTLEN, LB_GETCOUNT = 0x0189, 0x018A, 0x018B
IDOK, IDCANCEL, IDYES, IDNO = 1, 2, 6, 7
CREATE_SUSPENDED = 0x4
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_BASIC_PROCESS_ID_LIST, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 3, 9
SMTO_ABORTIFHUNG = 0x2
PW_RENDERFULLCONTENT = 0x2
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4

user32 = ctypes.WinDLL('user32', use_last_error=True)
kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
LRESULT = ctypes.c_ssize_t
for _function, _restype, _argtypes in (
        (kernel32.CreateJobObjectW, wintypes.HANDLE, (wintypes.LPVOID, wintypes.LPCWSTR)),
        (kernel32.SetInformationJobObject, wintypes.BOOL, (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)),
        (kernel32.QueryInformationJobObject, wintypes.BOOL,
         (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD)),
        (kernel32.AssignProcessToJobObject, wintypes.BOOL, (wintypes.HANDLE, wintypes.HANDLE)),
        (kernel32.TerminateJobObject, wintypes.BOOL, (wintypes.HANDLE, wintypes.UINT)),
        (kernel32.ResumeThread, wintypes.DWORD, (wintypes.HANDLE,)),
        (kernel32.CloseHandle, wintypes.BOOL, (wintypes.HANDLE,)),
        (user32.EnumWindows, wintypes.BOOL, (WNDENUMPROC, wintypes.LPARAM)),
        (user32.EnumChildWindows, wintypes.BOOL, (wintypes.HWND, WNDENUMPROC, wintypes.LPARAM)),
        (user32.GetWindowThreadProcessId, wintypes.DWORD, (wintypes.HWND, wintypes.LPDWORD)),
        (user32.IsWindow, wintypes.BOOL, (wintypes.HWND,)),
        (user32.IsWindowVisible, wintypes.BOOL, (wintypes.HWND,)),
        (user32.IsWindowEnabled, wintypes.BOOL, (wintypes.HWND,)),
        (user32.GetClassNameW, ctypes.c_int, (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)),
        (user32.GetWindowRect, wintypes.BOOL, (wintypes.HWND, ctypes.POINTER(wintypes.RECT))),
        (user32.GetParent, wintypes.HWND, (wintypes.HWND,)),
        (user32.GetDlgCtrlID, ctypes.c_int, (wintypes.HWND,)),
        (user32.SendMessageTimeoutW, LRESULT, (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                               wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t))),
        (user32.PostMessageW, wintypes.BOOL, (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)),
        (user32.PrintWindow, wintypes.BOOL, (wintypes.HWND, wintypes.HDC, wintypes.UINT)),
        (user32.GetDC, wintypes.HDC, (wintypes.HWND,)),
        (user32.ReleaseDC, ctypes.c_int, (wintypes.HWND, wintypes.HDC)),
        (gdi32.CreateCompatibleDC, wintypes.HDC, (wintypes.HDC,)),
        (gdi32.CreateCompatibleBitmap, wintypes.HBITMAP, (wintypes.HDC, ctypes.c_int, ctypes.c_int)),
        (gdi32.SelectObject, wintypes.HGDIOBJ, (wintypes.HDC, wintypes.HGDIOBJ)),
        (gdi32.GetDIBits, ctypes.c_int, (wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                                         wintypes.LPVOID, wintypes.LPVOID, wintypes.UINT)),
        (gdi32.DeleteObject, wintypes.BOOL, (wintypes.HGDIOBJ,)),
        (gdi32.DeleteDC, wintypes.BOOL, (wintypes.HDC,))):
    _function.restype, _function.argtypes = _restype, _argtypes


class CheckFailed(Exception):
    """시나리오가 기대와 어긋났다."""


def check(condition, message):
    if not condition:
        raise CheckFailed(message)


class JobBasicLimits(ctypes.Structure):
    _fields_ = [('PerProcessUserTimeLimit', wintypes.LARGE_INTEGER), ('PerJobUserTimeLimit', wintypes.LARGE_INTEGER),
                ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD), ('SchedulingClass', wintypes.DWORD)]


class JobExtendedLimits(ctypes.Structure):
    _fields_ = [('BasicLimitInformation', JobBasicLimits), ('IoInfo', ctypes.c_ulonglong * 6),
                ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]


class JobProcessIds(ctypes.Structure):
    _fields_ = [('NumberOfAssignedProcesses', wintypes.DWORD), ('NumberOfProcessIdsInList', wintypes.DWORD),
                ('ProcessIdList', ctypes.c_size_t * 256)]


class Job:
    def __init__(self):
        self.handle = kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = JobExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(self.handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

    def launch(self, arguments):
        """프로세스를 멈춘 채 만들고 Job에 넣은 뒤 시작해, 자식 프로세스가 Job 밖에서 생기지 않게 한다."""
        process, thread, _pid, _tid = _winapi.CreateProcess(
            None, subprocess.list2cmdline([str(argument) for argument in arguments]),
            None, None, False, CREATE_SUSPENDED, None, None, subprocess.STARTUPINFO())
        try:
            if not kernel32.AssignProcessToJobObject(self.handle, int(process)):
                error = ctypes.WinError(ctypes.get_last_error())
                _winapi.TerminateProcess(process, 1)
                raise error
            kernel32.ResumeThread(int(thread))
        finally:
            _winapi.CloseHandle(thread)
        return process

    def pids(self):
        processes = JobProcessIds()
        if not kernel32.QueryInformationJobObject(self.handle, JOB_OBJECT_BASIC_PROCESS_ID_LIST,
                                                  ctypes.byref(processes), ctypes.sizeof(processes), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return set(processes.ProcessIdList[:processes.NumberOfProcessIdsInList])

    def close(self):
        if self.handle:
            kernel32.TerminateJobObject(self.handle, 1)
            kernel32.CloseHandle(self.handle)
            self.handle = None


def send(hwnd, message, wparam=0, lparam=0):
    result = ctypes.c_size_t()
    user32.SendMessageTimeoutW(hwnd, message, wparam, lparam, SMTO_ABORTIFHUNG, 3000, ctypes.byref(result))
    return result.value


def window_text(hwnd):
    buffer = ctypes.create_unicode_buffer(send(hwnd, WM_GETTEXTLENGTH) + 1)
    send(hwnd, WM_GETTEXT, len(buffer), ctypes.addressof(buffer))
    return buffer.value.replace('\r\n', '\n')


def class_name(hwnd):
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, len(buffer))
    return buffer.value


@dataclass
class Control:
    hwnd: int
    kind: str
    text: str
    identifier: int
    visible: bool
    enabled: bool


@dataclass
class Window:
    hwnd: int
    kind: str
    title: str
    controls: list

    @property
    def buttons(self):
        return [control for control in self.controls if control.visible and control.kind in ('Button', 'TNewButton')]

    @property
    def labels(self):
        return [control.text.strip() for control in self.buttons]

    @property
    def text(self):
        return '\n'.join(control.text for control in self.controls
                         if control.visible and control.kind in ('Static', 'TNewStaticText') and control.text)

    @property
    def role(self):
        if self.kind == 'TWizardForm':
            return 'wizard'
        if self.kind == 'TUninstallProgressForm':
            return 'progress'
        if self.kind == 'TSetupForm':
            return 'data-form'
        if self.kind != '#32770':
            return 'other'
        if not any(control.kind == 'DirectUIHWND' for control in self.controls):
            return 'message'
        if '제거' in self.labels:
            return 'choice'
        return 'reinstall-or-cancel' if '재설치(복구)' in self.labels else 'task-dialog'

    def control(self, kind, text=None):
        found = [control for control in self.controls
                 if control.kind == kind and control.visible and (text is None or control.text == text)]
        check(len(found) == 1, f'{self.role} 창에서 {kind} {text!r} 컨트롤을 하나로 찾지 못했다: {self.describe()}')
        return found[0]

    def describe(self):
        return {'role': self.role, 'class': self.kind, 'title': self.title,
                'controls': [(control.kind, control.text) for control in self.controls if control.visible]}


def read_window(hwnd):
    controls = []

    @WNDENUMPROC
    def visit(child, _):
        controls.append(Control(child, class_name(child), window_text(child), user32.GetDlgCtrlID(child),
                                bool(user32.IsWindowVisible(child)), bool(user32.IsWindowEnabled(child))))
        return True

    user32.EnumChildWindows(hwnd, visit, 0)
    return Window(hwnd, class_name(hwnd), window_text(hwnd), controls)


def stays_unchanged(window, seconds):
    time.sleep(seconds)
    return read_window(window.hwnd).describe() == window.describe()


def write_png(path, width, height, bgra):
    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
    rows = b''.join(b'\x00' + rgb[row * width * 3:(row + 1) * width * 3] for row in range(height))

    def chunk(name, data):
        return struct.pack('>I', len(data)) + name + data + struct.pack('>I', zlib.crc32(name + data))

    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
                     + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


def bitmap_header(width, height):
    return struct.pack('<IiiHHIIiiII', 40, width, height, 1, 32, 0, 0, 0, 0, 0, 0)


def one_pixel_icon():
    pixel, mask = b'\xff\x80\x00\xff', b'\0' * 4
    image = bitmap_header(1, 2) + pixel + mask
    directory = struct.pack('<HHH', 0, 1, 1) + struct.pack('<BBBBHHII', 1, 1, 0, 0, 1, 32, len(image), 22)
    return directory + image


def print_window(hwnd):
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    screen = user32.GetDC(None)
    memory = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, width, height)
    previous = gdi32.SelectObject(memory, bitmap)
    try:
        user32.PrintWindow(hwnd, memory, PW_RENDERFULLCONTENT)
        pixels = (ctypes.c_ubyte * (width * height * 4))()
        gdi32.GetDIBits(memory, bitmap, 0, height, pixels, bitmap_header(width, -height), 0)
    finally:
        gdi32.SelectObject(memory, previous)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory)
        user32.ReleaseDC(None, screen)
    return width, height, bytes(pixels)


def print_window_until_two_in_a_row_match(hwnd):
    picture = print_window(hwnd)
    for _ in range(20):
        time.sleep(0.1)
        again = print_window(hwnd)
        if again == picture:
            break
        picture = again
    return picture


def capture(hwnd, path):
    write_png(path, *print_window_until_two_in_a_row_match(hwnd))


def inno_compiler():
    found = shutil.which('ISCC.exe') or str(Path(os.environ['LOCALAPPDATA']) / 'Programs/Inno Setup 6/ISCC.exe')
    if not Path(found).is_file():
        raise SystemExit('Inno Setup 6의 ISCC.exe가 필요합니다.')
    return found


def compile_setup_script(compiler, bundle, output, version, *defines, patch=False):
    output.mkdir(parents=True, exist_ok=True)
    display_name = installer_metadata.write_display_name_include(output / 'display-name.iss')
    arguments = [compiler, f'/DAppVersion={version}', f'/DAppDirectory={bundle}', f'/DInstallerOutput={output}',
                 f'/DDisplayNameInclude={display_name}', *defines]
    if patch:
        include = output / 'payload.iss'
        patch_payload.write_patch_include(bundle, include, version)
        arguments.append(f'/DPatchInclude={include}')
    return subprocess.run([*arguments, str(SETUP_SCRIPT)], capture_output=True, text=True, timeout=300)


def isolated_test_defines(output):
    return ['/DIsolatedTest', f'/DShortcutRoot={output / "shortcuts"}']


def installer_file(output, version, patch):
    return output / f'VideoCabinet-{"Patch" if patch else "Setup"}-{version}.exe'


def compile_recordless_product_app_id_installer(compiler, bundle, output, version, patch=False):
    result = compile_setup_script(compiler, bundle, output, version, *isolated_test_defines(output), patch=patch)
    return result, installer_file(output, version, patch)


def compile_test_app_id_installer(compiler, bundle, output, version, app_id, profile, patch=False):
    result = compile_setup_script(compiler, bundle, output, version, *isolated_test_defines(output),
                                  f'/DMaintenanceTestAppId={app_id}', f'/DMaintenanceTestProfile={profile}', patch=patch)
    return result, installer_file(output, version, patch)


def make_bundle(directory, version):
    files = {
        'my-video-manager.exe': b'installed exe',
        'my_video_manager/build-version.txt': version.encode(),
        'my_video_manager/web/index.html': b'html',
        f'my_video_manager-{version}.dist-info/METADATA': b'metadata',
        'licenses/license.txt': b'license',
        'THIRD-PARTY-NOTICES.txt': b'notices',
        'python310.dll': b'runtime',
        'my_video_manager/app.ico': one_pixel_icon(),
    }
    for name, content in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(content)
    document = make_runtime_fingerprint(
        dependencies={'example': '1'},
        python=dict(implementation='CPython', version='3.10.11', platform='win32', machine='AMD64'),
        tools={'pyinstaller': '6.16.0', 'pyinstaller-hooks-contrib': '2026.8'},
        native_files={name: 'a' * 64 for name in ('ffmpeg/ffmpeg.exe', 'ffmpeg/ffprobe.exe', 'mpv/libmpv-2.dll')},
        hooks={'hook.py': 'b' * 64}, bundle_files=list(files))
    (directory / FILENAME).write_text(json.dumps(document), encoding='utf-8')
    return directory


def tree(directory):
    found = {}
    if not os.path.lexists(directory):
        return None
    for entry in os.scandir(directory):
        status = entry.stat(follow_symlinks=False)
        if status.st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
            found[entry.name] = 'link'
        elif entry.is_dir(follow_symlinks=False):
            found.update({f'{entry.name}/{name}': value for name, value in tree(entry.path).items()})
            found.setdefault(entry.name + '/', 'folder')
        else:
            found[entry.name] = hashlib.sha256(Path(entry.path).read_bytes()).hexdigest()
    return found


def top_level(directory):
    if not directory.is_dir():
        return None
    entries = {}
    for entry in os.scandir(directory):
        status = entry.stat(follow_symlinks=False)
        entries[entry.name] = (status.st_size, status.st_mtime_ns)
    return entries


def registry_values(subkey):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            return {winreg.EnumValue(key, index)[0]: winreg.EnumValue(key, index)[1]
                    for index in range(winreg.QueryInfoKey(key)[1])}
    except FileNotFoundError:
        return None


def real_state():
    return {'데이터 폴더': top_level(Path(os.environ['USERPROFILE']) / DATA_FOLDER),
            '설치 폴더': top_level(Path(os.environ['LOCALAPPDATA']) / 'Programs/MyVideoManager'),
            '제품 제거 키': registry_values(PRODUCT_KEY)}


def real_app_running():
    listing = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq my-video-manager.exe', '/FO', 'CSV', '/NH'],
                             capture_output=True, text=True).stdout
    return 'my-video-manager.exe' in listing.lower()


def real_state_differences(before, after):
    differences = []
    for name in before:
        old, new = before[name], after[name]
        if old is None or new is None:
            if old != new:
                differences.append(f'{name}: {"없음" if old is None else "있음"} → {"없음" if new is None else "있음"}')
            continue
        differences += [f'{name}/{item}: {old.get(item, "없음")} → {new.get(item, "없음")}'
                        for item in sorted(set(old) | set(new))
                        if (item in old) != (item in new) or old.get(item) != new.get(item)]
    return differences


class Run:
    def __init__(self, output):
        self.output = output
        self.work = Path(tempfile.mkdtemp(prefix='vc-maintenance-check-'))
        self.app_id = TEST_APP_ID_PREFIX + uuid.uuid4().hex[:12]
        self.key = rf'{UNINSTALL_KEYS}\{self.app_id}_is1'
        self.profile = self.work / 'profile'
        self.data = self.profile / DATA_FOLDER
        self.installed = self.work / 'installed'
        self.outside = self.work / 'outside'
        self.bundle = make_bundle(self.work / 'bundle', INSTALLED)
        self.installers = {}
        self.job = None
        self.scenario = 0
        self.shots = 0
        self.messages = dict(line.split('=', 1) for line in (
            Path(inno_compiler()).parent / 'Languages/Korean.isl').read_text(encoding='utf-8-sig').splitlines()
            if '=' in line and not line.startswith(';'))

    def message(self, name, *values):
        text = self.messages[name].replace('%n', '\n')
        for index, value in enumerate(values, 1):
            text = text.replace(f'%{index}', value)
        return text

    def button(self, name):
        return self.message(name).removesuffix(' >')

    def build(self):
        compiler = inno_compiler()
        builds = {name: compile_test_app_id_installer(compiler, self.bundle, self.work / 'build' / name, version,
                                                      self.app_id, self.profile, patch=patch)
                  for name, version, patch in (('same', INSTALLED, False), ('older', OLDER, False),
                                               ('newer', NEWER, False), ('patch', INSTALLED, True))}
        builds['recordless-product-app-id'] = compile_recordless_product_app_id_installer(
            compiler, self.bundle, self.work / 'build/recordless-product-app-id', OLDER_THAN_ANY_RELEASE)
        for name, (result, installer) in builds.items():
            if result.returncode:
                raise SystemExit(result.stdout + result.stderr)
            self.installers[name] = installer

    def reset(self):
        self.stop()
        self.job = Job()
        for directory in (self.profile, self.installed, self.outside):
            remove_tree(directory)
        (self.data / 'thumbnails').mkdir(parents=True)
        (self.data / 'library.sqlite3').write_bytes(b'watch history')
        (self.data / 'thumbnails/1.jpg').write_bytes(b'thumbnail')
        (self.profile / 'Documents').mkdir()
        (self.profile / 'Documents/keep.txt').write_text('keep')
        (self.outside / 'data-dir').mkdir(parents=True)
        (self.outside / 'data-dir/library.sqlite3').write_bytes(b'external data-dir')
        (self.outside / 'videos').mkdir()
        (self.outside / 'videos/movie.mkv').write_bytes(b'original video')

    def stop(self):
        if self.job:
            self.job.close()
            self.job = None
        check(self.key.startswith(rf'{UNINSTALL_KEYS}\{TEST_APP_ID_PREFIX}'), '시험용이 아닌 제거 키는 지우지 않는다')
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, self.key)
        except FileNotFoundError:
            pass

    def close(self):
        self.stop()
        remove_tree(self.work)

    def launch(self, *arguments):
        return self.job.launch(arguments)

    def install(self):
        process = self.launch(self.installers['same'], '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
                              f'/DIR={self.installed}')
        check(_winapi.WaitForSingleObject(process, 60000) == 0, '무인 설치가 끝나지 않았다')
        check(_winapi.GetExitCodeProcess(process) == 0, '무인 설치가 실패했다')
        _winapi.CloseHandle(process)
        check(self.record() and self.record()['DisplayVersion'] == INSTALLED, '시험 설치 기록이 없다')

    def setup(self, name, *switches):
        return self.launch(self.installers[name], f'/DIR={self.installed}', *switches)

    def uninstaller(self, *switches):
        return self.launch(self.installed / 'unins000.exe', *switches)

    def record(self):
        return registry_values(self.key)

    def set_uninstall_string(self, value):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.key, 0, winreg.KEY_SET_VALUE) as key:
            if value is None:
                winreg.DeleteValue(key, 'UninstallString')
            else:
                winreg.SetValueEx(key, 'UninstallString', 0, winreg.REG_SZ, value)

    def windows(self):
        pids, found = self.job.pids(), []

        @WNDENUMPROC
        def visit(hwnd, _):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if (pid.value in pids and user32.IsWindowVisible(hwnd) and user32.IsWindowEnabled(hwnd)
                    and rect.right > rect.left and rect.bottom > rect.top):
                found.append(read_window(hwnd))
            return True

        user32.EnumWindows(visit, 0)
        return [window for window in found if window.role not in ('other', 'progress')]

    def still_shown_after_painting(self, window):
        time.sleep(0.3)
        return next((shown for shown in self.windows() if shown.hwnd == window.hwnd), None)

    def next_window(self, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            windows = self.windows()
            if windows:
                window = self.still_shown_after_painting(windows[0])
                if window:
                    return window
                continue
            if not self.job.pids():
                return None
            time.sleep(0.1)
        raise CheckFailed('창도 프로세스 종료도 나타나지 않았다')

    def expect(self, role, shot=None, timeout=20):
        deadline = time.monotonic() + timeout
        while True:
            windows = self.windows()
            found = [window for window in windows if window.role == role]
            if found:
                window = self.still_shown_after_painting(found[0])
                if window and window.role == role:
                    if shot:
                        self.shot(window, shot)
                    return window
                windows = self.windows()
            if time.monotonic() > deadline or not self.job.pids():
                for window in windows:
                    self.shot(window, f'instead-of-{role}')
                raise CheckFailed(f'{role} 창을 기대했는데 '
                                  + (str([window.describe() for window in windows]) if windows else '창이 없다'))
            time.sleep(0.1)

    def expect_exit(self, timeout=30):
        window = self.next_window(timeout)
        if window:
            self.shot(window, 'unexpected-window')
            raise CheckFailed(f'끝나야 하는데 창이 떴다: {window.describe()}')

    def exit_code(self, process, timeout=30):
        check(_winapi.WaitForSingleObject(process, timeout * 1000) == 0, '프로세스가 끝나지 않았다')
        code = _winapi.GetExitCodeProcess(process)
        _winapi.CloseHandle(process)
        return code

    def shot(self, window, name):
        self.shots += 1
        path = self.output / f'{self.scenario:02d}-{self.shots:02d}-{name}.png'
        capture(window.hwnd, path)
        with open(self.output / 'windows.jsonl', 'a', encoding='utf-8') as log:
            log.write(json.dumps({'file': path.name, **window.describe()}, ensure_ascii=False) + '\n')

    def click(self, window, control):
        user32.PostMessageW(user32.GetParent(control.hwnd), WM_COMMAND, control.identifier & 0xFFFF, control.hwnd)

    def answer(self, window, button):
        if window.role == 'message':
            # 확인 단추 하나뿐인 메시지 상자는 그 단추의 ID가 IDCANCEL이다.
            target = window.buttons if button == IDOK and len(window.buttons) == 1 else [
                control for control in window.buttons if control.identifier == button]
            check(len(target) == 1, f'단추 {button}이 없다: {window.describe()}')
            user32.PostMessageW(window.hwnd, WM_COMMAND, target[0].identifier, target[0].hwnd)
        else:
            user32.PostMessageW(window.hwnd, TDM_CLICK_BUTTON, button, 0)
        self.gone(window)

    def gone(self, window, timeout=15):
        deadline = time.monotonic() + timeout
        while user32.IsWindow(window.hwnd) and user32.IsWindowVisible(window.hwnd):
            check(time.monotonic() < deadline, f'창이 닫히지 않았다: {window.describe()}')
            time.sleep(0.05)


def remove_tree(directory, timeout=15):
    deadline = time.monotonic() + timeout
    while os.path.lexists(directory):
        try:
            if os.stat(directory, follow_symlinks=False).st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
                os.rmdir(directory)
            else:
                shutil.rmtree(directory)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)


def list_items(control):
    items = []
    for index in range(send(control.hwnd, LB_GETCOUNT)):
        buffer = ctypes.create_unicode_buffer(send(control.hwnd, LB_GETTEXTLEN, index) + 1)
        send(control.hwnd, LB_GETTEXT, index, ctypes.addressof(buffer))
        items.append(buffer.value)
    return items


def default_button(window):
    value = send(window.hwnd, DM_GETDEFID)
    return value & 0xFFFF if value >> 16 == DC_HASDEFID else None


def cancel_wizard(run, wizard):
    run.click(wizard, wizard.control('TNewButton', run.button('ButtonCancel')))
    confirm = run.expect('message')
    check(confirm.text == run.message('ExitSetupMessage'), f'설치 종료 확인이 아니다: {confirm.describe()}')
    run.answer(confirm, IDYES)
    run.expect_exit()


def expect_plain_wizard(run, process_arguments, shot):
    before = tree(run.installed)
    run.launch(*process_arguments)
    wizard = run.expect('wizard', shot)
    cancel_wizard(run, wizard)
    check(tree(run.installed) == before, '마법사를 취소했는데 설치 폴더가 바뀌었다')


def open_data_form(run, shot=None):
    form = run.expect('data-form', shot)
    box = form.control('TNewCheckBox')
    check(box.text == '사용자 데이터(시청 기록·하이라이트·태그·설정·캐시)도 함께 삭제', f'체크박스 문구: {box.text!r}')
    check(send(box.hwnd, BM_GETCHECK) == 0, '사용자 데이터 삭제 체크박스가 처음부터 켜져 있다')
    return form


def tick_and_continue(run, form):
    box = form.control('TNewCheckBox')
    run.click(form, box)
    deadline = time.monotonic() + 5
    while send(box.hwnd, BM_GETCHECK) != 1:
        check(time.monotonic() < deadline, '체크박스가 켜지지 않았다')
        time.sleep(0.05)
    press_next(run, form)


def press_next(run, form):
    run.click(form, form.control('TNewButton', '다음'))
    run.gone(form)


def confirm_removal(run, shot=None):
    confirm = run.expect('message', shot)
    check('영구 삭제되며 되돌릴 수 없습니다' in confirm.text and '원본 영상 파일은 유지됩니다' in confirm.text
          and str(run.data) in confirm.text, f'2차 확인 문구: {confirm.text!r}')
    check(default_button(confirm) == IDNO, '2차 확인의 기본 단추가 아니요가 아니다')
    return confirm


def confirm_uninstall(run, shot=None):
    confirm = run.expect('message', shot)
    check(confirm.text == run.message('ConfirmUninstall', DISPLAY_NAME), f'제거 확인이 아니다: {confirm.describe()}')
    return confirm


def finish_messages(run, shot):
    texts = []
    while True:
        window = run.next_window(60)
        if window is None:
            return texts
        check(window.role == 'message', f'메시지 상자가 아니다: {window.describe()}')
        texts.append(window.text)
        run.shot(window, f'{shot}-{len(texts)}')
        run.answer(window, IDOK)


def program_files(run):
    """설치 폴더의 파일. 설치할 때마다 이어 쓰는 제거 기록(unins000.dat)은 뺀다."""
    return {name: value for name, value in tree(run.installed).items() if name != 'unins000.dat'}


def check_untouched(run, installed, data):
    check(tree(run.installed) == installed, '설치 폴더가 바뀌었다')
    check(tree(run.data) == data, '사용자 데이터가 바뀌었다')
    check(run.record() is not None, '설치 기록이 없어졌다')


def check_removed(run):
    check(not run.installed.exists(), f'설치 폴더가 남았다: {tree(run.installed)}')
    check(run.record() is None, '설치 기록이 남았다')


def scenario_1(run):
    """같은 버전, 더 이전 버전 Setup → 선택 화면이 뜬다. 취소 → 설치 폴더와 데이터가 그대로다."""
    run.install()
    installed, data = tree(run.installed), tree(run.data)
    for name, version, close in (('same', INSTALLED, False), ('older', OLDER, True)):
        process = run.setup(name)
        choice = run.expect('choice', f'choice-{name}-version')
        check(choice.labels == ['재설치(복구)', '제거', run.button('ButtonCancel')], f'선택지: {choice.labels}')
        if close:
            user32.PostMessageW(choice.hwnd, WM_CLOSE, 0, 0)
            run.gone(choice)
        else:
            run.answer(choice, IDCANCEL)
        check(run.exit_code(process) != 0, '취소했는데 설치가 성공 코드로 끝났다')
        run.expect_exit()
        check_untouched(run, installed, data)


def scenario_2(run):
    """재설치(복구) → 일반 마법사로 이어진다."""
    run.install()
    data = tree(run.data)
    installed = program_files(run)
    (run.installed / 'my-video-manager.exe').write_bytes(b'damaged')
    process = run.setup('same')
    run.answer(run.expect('choice'), IDYES)
    pressed, tasks = None, []
    proceed = [run.button(name) for name in ('ButtonNext', 'ButtonInstall', 'ButtonFinish')]
    deadline = time.monotonic() + 120
    while True:
        window = run.next_window(60)
        if window is None:
            break
        check(time.monotonic() < deadline, f'마법사가 끝나지 않았다: {window.describe()}')
        if window.role == 'message':
            check(window.text == run.message('DirExists', str(run.installed)), f'뜻밖의 메시지: {window.describe()}')
            run.answer(window, IDYES)
            continue
        check(window.role == 'wizard', f'마법사가 아니다: {window.describe()}')
        page = window.describe()
        button = [control for control in window.buttons if control.text in proceed and control.enabled]
        if button and page != pressed:
            if not stays_unchanged(window, 0.7):
                continue
            run.shot(window, f'reinstall-wizard-page-{len(tasks) + 1}')
            tasks.append([list_items(control) for control in window.controls
                          if control.visible and control.kind == 'TNewCheckListBox'])
            run.click(window, button[0])
            pressed = page
        time.sleep(0.2)
    check(run.exit_code(process) == 0, '재설치가 성공 코드로 끝나지 않았다')
    check([['바탕 화면에 바로 가기 만들기']] in tasks, f'추가 작업 쪽의 작업 이름: {tasks}')
    check(program_files(run) == installed, '재설치 뒤 설치 폴더가 처음 설치와 다르다')
    check(tree(run.data) == data, '재설치가 사용자 데이터를 바꿨다')


def expect_plain_wizard_from_product_app_id_build_that_ignores_the_product_record(run):
    product = registry_values(PRODUCT_KEY)
    print('  기본 IsolatedTest: 이 PC의 제품 설치 기록 '
          + (f'{product.get("DisplayVersion")} 있음(읽으면 선택 화면이 뜰 조건)' if product else '없음(구별하지 못함)'))
    remove_tree(run.outside / 'recordless-install')
    run.launch(run.installers['recordless-product-app-id'], f'/DIR={run.outside / "recordless-install"}')
    cancel_wizard(run, run.expect('wizard', 'default-isolated-test-wizard'))
    check(not (run.outside / 'recordless-install').exists(), '기본 IsolatedTest 마법사를 취소했는데 설치됐다')


def scenario_3(run):
    """더 새 버전, 패치 → 선택 화면 없이 일반 마법사다. 메시지 상자만 끈 실행과 기본 IsolatedTest 빌드도 같다."""
    run.install()
    data = tree(run.data)
    expect_plain_wizard(run, (run.installers['newer'], f'/DIR={run.installed}'), 'newer-version-wizard')
    expect_plain_wizard(run, (run.installers['patch'], f'/DIR={run.installed}'), 'patch-wizard')
    expect_plain_wizard(run, (run.installers['same'], f'/DIR={run.installed}', '/SUPPRESSMSGBOXES'),
                        'suppressed-message-boxes-wizard')
    expect_plain_wizard_from_product_app_id_build_that_ignores_the_product_record(run)
    check(tree(run.data) == data, '사용자 데이터가 바뀌었다')


def scenario_4(run):
    """제거 → 제거 프로그램이 대화형으로 뜨고 Setup 프로세스는 끝난다. 체크박스는 해제돼 있다. 그대로 진행 → 앱은 제거되고 데이터는 남는다."""
    run.install()
    data = tree(run.data)
    process = run.setup('same')
    run.answer(run.expect('choice'), IDNO)
    check(run.exit_code(process) != 0, 'Setup이 설치를 이어 간 코드로 끝났다')
    form = open_data_form(run, 'uninstall-form-from-setup')
    check(form.title == f'{DISPLAY_NAME} 제거', f'폼 제목: {form.title!r}')
    press_next(run, form)
    run.answer(confirm_uninstall(run, 'inno-confirm-without-data-removal'), IDYES)
    check(finish_messages(run, 'uninstalled') == [run.message('UninstalledAll', DISPLAY_NAME)], '제거 완료 안내가 다르다')
    check_removed(run)
    check(tree(run.data) == data, '체크하지 않았는데 사용자 데이터가 바뀌었다')


def scenario_5(run):
    """체크 → 2차 확인의 기본 단추가 아니요다. 아니요 → 폼으로 돌아간다. 취소 → 앱도 데이터도 그대로다."""
    run.install()
    installed, data = tree(run.installed), tree(run.data)
    process = run.uninstaller()
    form = open_data_form(run, 'uninstall-form')
    tick_and_continue(run, form)
    run.answer(confirm_removal(run, 'second-confirmation'), IDNO)
    form = open_data_form(run, 'uninstall-form-after-refusal')
    run.click(form, form.control('TNewButton', '취소'))
    run.gone(form)
    run.expect_exit()
    _winapi.CloseHandle(process)
    check_untouched(run, installed, data)


def scenario_6(run):
    """체크 → 예 → Inno 기본 확인에서 아니요 → 앱도 데이터도 그대로다."""
    run.install()
    installed, data = tree(run.installed), tree(run.data)
    run.uninstaller()
    tick_and_continue(run, open_data_form(run))
    run.answer(confirm_removal(run), IDYES)
    confirm = confirm_uninstall(run, 'inno-confirm-with-data-removal')
    check(default_button(confirm) == IDNO, 'Inno 제거 확인의 기본 단추가 아니요가 아니다')
    run.answer(confirm, IDNO)
    run.expect_exit()
    check_untouched(run, installed, data)


def scenario_7(run):
    """체크 → 예 → 제거 완료 → 시험 데이터 폴더가 없어지고, 옆 폴더, 외부 --data-dir 역할의 폴더, 데이터 폴더 안 junction이 가리키던 영상 파일은 그대로다."""
    run.install()
    _winapi.CreateJunction(str(run.outside / 'videos'), str(run.data / 'linked-videos'))
    check((run.data / 'linked-videos/movie.mkv').read_bytes() == b'original video', 'junction을 만들지 못했다')
    outside = tree(run.outside)
    run.uninstaller()
    tick_and_continue(run, open_data_form(run))
    run.answer(confirm_removal(run), IDYES)
    run.answer(confirm_uninstall(run), IDYES)
    check(finish_messages(run, 'uninstalled-with-data') == [run.message('UninstalledAll', DISPLAY_NAME)],
          '제거 완료 안내가 다르다')
    check_removed(run)
    check(not os.path.lexists(run.data), f'사용자 데이터 폴더가 남았다: {tree(run.data)}')
    check(tree(run.profile) == {'Documents/keep.txt': hashlib.sha256(b'keep').hexdigest(), 'Documents/': 'folder'},
          f'프로필의 옆 폴더가 바뀌었다: {tree(run.profile)}')
    check(tree(run.outside) == outside, '외부 data-dir 폴더나 junction이 가리키던 영상이 바뀌었다')


def check_data_kept_notice(run, texts, inno_message):
    notice = '\n'.join((
        '설치 폴더에 파일이 남아 있어', '사용자 데이터를 삭제하지 않았습니다.', '',
        '설치 폴더:', str(run.installed), '',
        '사용자 데이터 폴더:', str(run.data), '',
        '설치 폴더에는 직접 넣은 파일이 있을 수 있습니다.', '남은 파일을 확인하고, 앱 파일이 남아 있으면',
        '앱을 완전히 종료한 뒤 그 파일만 삭제하세요.', '',
        '사용자 데이터 폴더는', '데이터를 지우려는 경우에만 삭제하세요.'))
    check(texts[:1] == [notice], f'설치 폴더에 파일이 남았을 때의 안내: {texts}')
    check(texts[1:] == [run.message(inno_message, DISPLAY_NAME)], f'안내 뒤에 뜬 Inno의 {inno_message}: {texts[1:]}')


def check_data_kept_when_a_program_file_is_left(run, locked, shot):
    run.install()
    data = tree(run.data)
    with open(run.installed / locked, 'rb'):
        run.uninstaller()
        tick_and_continue(run, open_data_form(run))
        run.answer(confirm_removal(run), IDYES)
        run.answer(confirm_uninstall(run), IDYES)
        texts = finish_messages(run, shot)
    check((run.installed / locked).is_file(), f'잠근 {locked}가 지워졌다')
    check(tree(run.data) == data, f'제거가 끝나지 않았는데 사용자 데이터가 바뀌었다: {tree(run.data)}')
    check_data_kept_notice(run, texts, 'UninstalledMost')


def scenario_8(run):
    """체크 → 예인데 my-video-manager.exe가 잠겨 있음 → 데이터가 그대로고 안내가 뜬다."""
    check_data_kept_when_a_program_file_is_left(run, 'my-video-manager.exe', 'executable-left')


def scenario_9(run):
    """UninstallString 누락, 파일 없음, 실행 실패 → 안내 뒤 재설치/취소를 고를 수 있다."""
    run.install()
    installed, data = tree(run.installed), tree(run.data)
    not_a_program = run.outside / 'not-a-program.exe'
    not_a_program.write_text('not an executable')
    for name, value, reason, pick in (
            ('missing-value', None, '설치 기록에 제거 프로그램 정보가 없습니다.', IDCANCEL),
            ('missing-file', f'"{run.outside / "gone.exe"}"',
             f'제거 프로그램 파일이 없습니다.\n{run.outside / "gone.exe"}', IDOK),
            ('not-executable', f'"{not_a_program}"', '제거 프로그램을 실행하지 못했습니다.\n', IDCANCEL)):
        run.set_uninstall_string(value)
        process = run.setup('same')
        run.answer(run.expect('choice'), IDNO)
        notice = run.expect('message', f'uninstaller-{name}')
        check(notice.text.startswith('제거 프로그램을 실행할 수 없습니다.\n\n' + reason) and '%1' not in notice.text,
              f'제거 프로그램을 띄우지 못한 안내: {notice.text!r}')
        run.answer(notice, IDOK)
        question = run.expect('reinstall-or-cancel', f'reinstall-or-cancel-after-{name}')
        check(question.labels == ['재설치(복구)', run.button('ButtonCancel')], f'안내 뒤의 선택지: {question.labels}')
        run.answer(question, pick)
        if pick == IDOK:
            cancel_wizard(run, run.expect('wizard', 'wizard-after-failed-uninstaller'))
        else:
            check(run.exit_code(process) != 0, '취소했는데 설치가 성공 코드로 끝났다')
            run.expect_exit()
        check(tree(run.installed) == installed and tree(run.data) == data, '설치 폴더나 사용자 데이터가 바뀌었다')


def link_data_folder(run):
    moved = run.outside / 'moved-data'
    run.data.rename(moved)
    _winapi.CreateJunction(str(moved), str(run.data))
    return moved, tree(moved)


def check_link_kept(run, moved, target):
    check_removed(run)
    check(tree(moved) == target and tree(run.profile).get(DATA_FOLDER) == 'link', '연결된 곳이나 링크가 바뀌었다')


def scenario_10(run):
    """데이터 폴더 자체가 junction → 연결된 곳이 그대로고 안내가 뜬다."""
    run.install()
    moved, target = link_data_folder(run)
    run.uninstaller()
    tick_and_continue(run, open_data_form(run))
    notice = run.expect('message', 'linked-data-folder-at-form')
    check('다른 위치로 연결된 링크여서 삭제할 수 없습니다' in notice.text and str(run.data) in notice.text,
          f'링크 안내: {notice.text!r}')
    run.answer(notice, IDOK)
    press_next(run, open_data_form(run))
    run.answer(confirm_uninstall(run), IDYES)
    check(finish_messages(run, 'uninstalled-linked') == [run.message('UninstalledAll', DISPLAY_NAME)], '제거 완료 안내가 다르다')
    check_link_kept(run, moved, target)


def scenario_11(run):
    """2차 확인 뒤에 데이터 폴더가 junction으로 바뀜 → 삭제 직전에 다시 보고 막는다. 연결된 곳이 그대로고 안내가 뜬다."""
    run.install()
    run.uninstaller()
    tick_and_continue(run, open_data_form(run))
    run.answer(confirm_removal(run), IDYES)
    confirm = confirm_uninstall(run)
    moved, target = link_data_folder(run)
    run.answer(confirm, IDYES)
    texts = finish_messages(run, 'linked-data-folder-at-removal')
    check(len(texts) == 2 and '다른 위치로 연결된 링크여서 삭제할 수 없습니다' in texts[0] and str(run.data) in texts[0],
          f'삭제 직전 링크 안내: {texts}')
    check_link_kept(run, moved, target)


def scenario_12(run):
    """/SUPPRESSMSGBOXES만 준 제거 → 폼을 띄우지 않고 사용자 데이터를 지우지 않는다."""
    run.install()
    data = tree(run.data)
    run.uninstaller('/SUPPRESSMSGBOXES')
    run.answer(confirm_uninstall(run, 'suppressed-message-boxes-uninstall'), IDYES)
    finish_messages(run, 'suppressed-message-boxes-uninstalled')
    check_removed(run)
    check(tree(run.data) == data, '메시지 상자만 끈 제거가 사용자 데이터를 바꿨다')


def scenario_13(run):
    """체크 → 예인데 실행 파일이 아닌 설치 파일(python310.dll)이 잠겨 있음 → 데이터가 그대로고 안내가 뜬다."""
    check_data_kept_when_a_program_file_is_left(run, 'python310.dll', 'other-program-file-left')


def scenario_14(run):
    """설치 폴더의 하위 폴더에 직접 넣은 영상 파일이 있음 → 체크 → 예 → 그 파일과 데이터가 그대로고 안내가 뜬다."""
    run.install()
    video = run.installed / 'my-videos/movie.mkv'
    video.parent.mkdir()
    video.write_bytes(b'personal video')
    data = tree(run.data)
    run.uninstaller()
    tick_and_continue(run, open_data_form(run))
    run.answer(confirm_removal(run), IDYES)
    run.answer(confirm_uninstall(run), IDYES)
    texts = finish_messages(run, 'personal-file-left')
    check(tree(run.installed) == {'my-videos/movie.mkv': hashlib.sha256(b'personal video').hexdigest(), 'my-videos/': 'folder'},
          f'설치 폴더에 직접 넣은 파일만 남아야 한다: {tree(run.installed)}')
    check(run.record() is None, '설치 기록이 남았다')
    check(tree(run.data) == data, f'설치 폴더에 파일이 남았는데 사용자 데이터가 바뀌었다: {tree(run.data)}')
    check_data_kept_notice(run, texts, 'UninstalledAll')


SCENARIOS = [scenario_1, scenario_2, scenario_3, scenario_4, scenario_5, scenario_6, scenario_7, scenario_8,
             scenario_9, scenario_10, scenario_11, scenario_12, scenario_13, scenario_14]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--output', type=Path, required=True, help='창마다 스크린샷을 남길 폴더')
    parser.add_argument('--only', type=int, nargs='+', help='이 번호의 시나리오만 실행한다')
    arguments = parser.parse_args()
    if sys.platform != 'win32':
        raise SystemExit('Windows에서만 실행합니다.')
    sys.stdout.reconfigure(line_buffering=True)
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    arguments.output.mkdir(parents=True, exist_ok=True)
    before, running = real_state(), real_app_running()
    passed, failed = [], []
    run = Run(arguments.output.resolve())
    try:
        run.build()
        for number, scenario in enumerate(SCENARIOS, 1):
            if arguments.only and number not in arguments.only:
                continue
            run.scenario, run.shots = number, 0
            print(f'{number}. {scenario.__doc__}')
            try:
                run.reset()
                scenario(run)
                passed.append(number)
                print('  통과')
            except CheckFailed as error:
                failed.append(number)
                print(f'  실패: {error}')
                for window in run.windows():
                    run.shot(window, 'failed')
    finally:
        run.close()
    running = running or real_app_running()
    differences = real_state_differences(before, real_state())
    print(f'실제 데이터 폴더·설치 폴더·제품 제거 키: {"다름" if differences else "그대로"}'
          f' (오너의 앱 실행 중: {"예" if running else "아니요"})')
    for line in differences:
        print(f'  다름: {line}')
    if differences and running:
        print('  앱이 실행 중이어서 앱이 바꿨을 수 있습니다. 앱을 완전히 종료하고 다시 실행해 가려내세요.')
    print(f'스크린샷: {arguments.output.resolve()}')
    if failed or differences:
        raise SystemExit(f'실패한 시나리오: {failed or "없음"}, 실제 상태 차이: {len(differences)}건')
    print(f'통과한 시나리오: {passed}')


if __name__ == '__main__':
    main()

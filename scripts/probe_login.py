"""임시 조사: 세 CLI의 login이 창 없는 파이프 실행에서 무엇을 출력하고 무엇을 자식으로 띄우는지."""
import ctypes, re, shutil, subprocess, sys, tempfile, threading, time
from ctypes import wintypes
from pathlib import Path
from my_video_manager.cli_install import ManagedClis
from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS, cli_environment


class Entry(ctypes.Structure):
    _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD), ('pid', wintypes.DWORD),
                ('heap', ctypes.c_size_t), ('module', wintypes.DWORD), ('threads', wintypes.DWORD),
                ('ppid', wintypes.DWORD), ('pri', wintypes.LONG), ('flags', wintypes.DWORD), ('exe', wintypes.WCHAR * 260)]


def processes():
    k = ctypes.WinDLL('kernel32')
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    for f in (k.Process32FirstW, k.Process32NextW):
        f.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k.CreateToolhelp32Snapshot(2, 0)
    e = Entry(); e.dwSize = ctypes.sizeof(e); out = {}
    more = k.Process32FirstW(snap, ctypes.byref(e))
    while more:
        out[e.pid] = (e.ppid, e.exe)
        more = k.Process32NextW(snap, ctypes.byref(e))
    k.CloseHandle(snap)
    return out


def tree(root, table):
    found, todo = [], [root]
    while todo:
        pid = todo.pop()
        for child, (parent, exe) in table.items():
            if parent == pid and child not in [f[0] for f in found] and child != pid:
                found.append((child, parent, exe)); todo.append(child)
    return found


def mask(text):
    return re.sub(r'((?:state|code_challenge|authorize\?|token)=?)[\w%-]{12,}', r'\1***', text)


def probe(label, cli, command):
    print(f'\n######## {label}: {command}', flush=True)
    before = set(processes())
    p = subprocess.Popen([*command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=cli_environment(cli, managed='managed' in label), creationflags=subprocess.CREATE_NO_WINDOW)
    chunks, start = [], time.monotonic()
    def read(name, stream):
        while data := stream.read1(4096):
            chunks.append((round(time.monotonic() - start, 1), name, data.decode('utf-8', 'replace')))
        chunks.append((round(time.monotonic() - start, 1), name, '<EOF>'))
    for name, stream in (('out', p.stdout), ('err', p.stderr)):
        threading.Thread(target=read, args=(name, stream), daemon=True).start()
    seen = {}
    while time.monotonic() - start < 25 and p.poll() is None:
        for pid, ppid, exe in tree(p.pid, processes()):
            seen.setdefault(pid, (round(time.monotonic() - start, 1), ppid, exe))
        time.sleep(.2)
    print('poll', p.poll(), 'root', p.pid)
    for c in chunks: print('  ', c[0], c[1], repr(mask(c[2]))[:1500])
    print('descendants (time, parent, exe):')
    for pid, info in list(seen.items())[:25]: print('  ', pid, info)
    table = processes()
    new = {pid: v for pid, v in table.items() if pid not in before and pid not in seen and pid != p.pid}
    print('다른 부모로 새로 생긴 프로세스:', sorted({v[1] for v in new.values()}), [(pid, v) for pid, v in new.items() if re.search('edge|chrome|firefox|iexplore|rundll', v[1], re.I)][:6])
    p.kill(); p.wait(); time.sleep(2)
    alive = processes()
    print('루트만 끝낸 뒤 남은 자손:', [(pid, v[2]) for pid, v in seen.items() if pid in alive][:25])
    print('EOF 받음:', [c[:2] for c in chunks if c[2] == '<EOF>'])
    for name in ('msedge.exe', 'chrome.exe', 'node.exe', *(c.executable + '.exe' for c in SUBSCRIPTION_CLIS.values())):
        subprocess.run(['taskkill', '/F', '/IM', name], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as data:
    subprocess.run('npm i -g @openai/codex @anthropic-ai/claude-code', shell=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    for name in ('codex', 'claude'):
        which = shutil.which(name)
        probe(f'npm {name}', name, [which, *(['login'] if name == 'codex' else ['auth', 'login'])])
    managed = ManagedClis(Path(data))
    for cli, args in (('codex', ['login']), ('claude', ['auth', 'login']), ('antigravity', ['login'])):
        exe = str(managed.install(cli).executable)
        if cli == 'antigravity':
            for extra in (['login', '--help'], ['--help'], ['login', '--status'], ['logout', '--help']):
                r = subprocess.run([exe, *extra], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
                print(extra, r.returncode, r.stdout[:5000], r.stderr[:1500], flush=True)
        probe(f'managed {cli}', cli, [exe, *args])

"""임시(#558): 가짜 서버를 끈 직후 프로세스와 포트가 언제 사라지는지 잰다."""
import ctypes, json, socket, sys, tempfile, time
from pathlib import Path
from threading import Event
from urllib.request import ProxyHandler, build_opener
from my_video_manager.llama_server import LlamaServer, ServerConfig
FAKE = str(Path('tests/fake_llama_server.py').resolve())
api = ctypes.WinDLL('kernel32', use_last_error=True)
api.OpenProcess.restype = ctypes.c_void_p
api.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
api.CloseHandle.argtypes = [ctypes.c_void_p]
def connect(port):
    with socket.socket() as s:
        s.settimeout(5)
        t = time.perf_counter(); e = s.connect_ex(('127.0.0.1', port))
        own = s.getsockname() if e == 0 else None
        data = None
        if e == 0:
            try:
                s.sendall(b'GET /health HTTP/1.0\r\n\r\n'); data = s.recv(40)
            except OSError as x: data = repr(x)
        return e, own, data, round(time.perf_counter() - t, 3)
for name, python in (('base', getattr(sys, '_base_executable', sys.executable)), ('venv', sys.executable)):
    for n in range(8):
        server = LlamaServer(start_seconds=30, command=lambda c, port: [python, FAKE, str(port), 'ready'])
        d = Path(tempfile.gettempdir())
        with server.using(ServerConfig(d / 'x.exe', d / 'm', 'cpu', 1), Event()) as url:
            with build_opener(ProxyHandler({})).open(url[:-3] + '/health', timeout=5) as r: pid = json.load(r)['pid']
            launched = server._server.process.pid
            handle = api.OpenProcess(0x100000, False, pid)
            t = time.perf_counter(); server.stop(); took = time.perf_counter() - t
            alive = api.WaitForSingleObject(handle, 0) == 258
            port = int(url.split(':')[2].split('/')[0]); tries = []
            while True:
                tries.append(connect(port))
                if tries[-1][0] or time.perf_counter() - t > 20: break
                time.sleep(0.01)
            print(name, 'same' if pid == launched else 'child', 'stop', round(took, 3), 'alive', alive, 'tries', len(tries), tries[0], tries[-1], 'gone', round(time.perf_counter() - t, 3), flush=True)
            api.CloseHandle(handle)

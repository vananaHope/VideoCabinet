import subprocess, sys, tempfile, os, time, collections
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path[:0] = ['tests', 'src']
import test_quit_handoff as t
APP = t.APP.replace('STALL_SECONDS', '60').replace('SAFETY_MS', '60000')
end = time.monotonic() + float(sys.argv[1])
def one(i):
    codes = collections.Counter()
    while time.monotonic() < end:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            d = Path(d); (d/'a.py').write_text(APP, encoding='utf-8'); (d/'data').mkdir(); (d/'s').mkdir()
            r = subprocess.run([sys.executable, str(d/'a.py'), 'second', str(d/'data'), str(d/'s')], capture_output=True,
                env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen', 'QTWEBENGINE_CHROMIUM_FLAGS': '--disable-gpu', 'MVM_BENCH_RELEASE': VARIANT})
            codes[r.returncode] += 1
            if r.returncode or b'raceback' in r.stderr or b'libshiboken' in r.stderr: print(repr(VARIANT), r.returncode, r.stderr[-800:].decode('utf-8','replace'), flush=True)
    return codes
W = int(sys.argv[3]); VARIANT = sys.argv[2]
with ThreadPoolExecutor(W) as p:
    total = sum(p.map(one, range(W)), collections.Counter())
print('RESULT', repr(VARIANT), W, dict(total), flush=True)

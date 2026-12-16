"""두 번째 실행을 실제 다른 프로세스로 띄운다.

실행 중인 앱(소유자)은 이벤트 루프에서 두 번째 실행에 응답한다. 같은 스레드에서 start()를 부르면 응답을
받을 수 없으므로 자식 프로세스로 띄우고, 끝나기를 기다리는 동안 이 프로세스의 Qt 이벤트를 처리한다.
"""
import json
import subprocess
import sys

from qt_wait import wait_for
from wait_helpers import CHILD_READY_TIMEOUT

SCRIPT = '''
import json
import sys
import time
from PySide6.QtCore import QCoreApplication
from my_video_manager import single_instance

app = QCoreApplication([])
if sys.argv[2]:
    single_instance.HANDOFF_WAIT_SECONDS = float(sys.argv[2])
instance = single_instance.SingleInstance(sys.argv[1])
print('ASKING', flush=True)
began = time.monotonic()
try:
    outcome = 'owner' if instance.start() else 'activated'
    error = ''
except RuntimeError as failure:
    outcome, error = 'failed', str(failure)
result = dict(outcome=outcome, error=error, waited=time.monotonic() - began,
              listening=instance.server.isListening())
instance.close()
print('RESULT ' + json.dumps(result), flush=True)
'''


def start_relaunch(directory, handoff_wait=''):
    """두 번째 실행을 띄우고, 소유자에게 묻기 직전까지 기다린다."""
    process = subprocess.Popen([sys.executable, '-c', SCRIPT, str(directory), str(handoff_wait)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                               errors='replace')
    line = process.stdout.readline()
    if line.strip() != 'ASKING':
        process.kill()
        raise AssertionError('두 번째 실행을 시작하지 못했습니다: ' + line + process.stderr.read())
    return process


def finish_relaunch(process, timeout=CHILD_READY_TIMEOUT):
    """두 번째 실행이 끝날 때까지 이벤트를 처리하며 기다리고 결과를 돌려준다."""
    try:
        wait_for(lambda: process.poll() is not None, timeout)
    except AssertionError:
        process.kill()
        raise AssertionError('두 번째 실행이 끝나지 않았습니다: ' + process.stderr.read()) from None
    output, errors = process.stdout.read(), process.stderr.read()
    assert process.returncode == 0, errors
    lines = [line for line in output.splitlines() if line.startswith('RESULT ')]
    assert lines, output + errors
    return json.loads(lines[-1][len('RESULT '):])


def relaunch(directory, handoff_wait=''):
    return finish_relaunch(start_relaunch(directory, handoff_wait))

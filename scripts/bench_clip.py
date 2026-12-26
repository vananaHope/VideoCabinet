import subprocess, sys, ctypes
CODE = '''
import sys
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer
app = QApplication([])
QTimer.singleShot(300, lambda: QApplication.clipboard().setText(sys.argv[2]))
QTimer.singleShot(900, app.quit)
app.exec()
print(app.platformName())
if sys.argv[1] == 'flush':
    import ctypes; print('hr', ctypes.windll.ole32.OleFlushClipboard())
if sys.argv[1] != 'normal':
    from my_video_manager.__main__ import exit_process
    exit_process(0)
'''
for i in range(3):
    for mode in ('normal', 'hard', 'flush'):
        r = subprocess.run([sys.executable, '-c', CODE, mode, f'clip-{mode}-{i}'], capture_output=True, text=True)
        got = subprocess.run(['powershell', '-NoProfile', '-c', 'Get-Clipboard'], capture_output=True, text=True).stdout.strip()
        print('CLIP', mode, i, r.stdout.split(), repr(got), r.stderr[-300:], flush=True)

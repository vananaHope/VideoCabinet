"""Linux에서 `check_web_*.py --offscreen`과 실제 앱 검사를 위한 글꼴과 실행 환경을 준비한다.

    python scripts/linux_offscreen_check.py scripts/check_web_queue.py --offscreen --output .local/shots/queue
    MVM_SHOT_MAX_DIR=.local/shots/queue-max MVM_SHOT_FONT_LOG=.local/shots/fonts.log \
        python scripts/linux_offscreen_check.py scripts/check_web_queue.py --offscreen --output .local/shots/queue

Windows 글꼴을 찾는 검사에는 번들 Pretendard를 임시 Fonts 폴더에 복사해 제공한다.
컨테이너에서 Chromium이 뜨도록 샌드박스를 끈다. 위젯 이벤트 필터는 앱이 설치한 그대로 쓴다.

환경 변수(선택):
- `MVM_SHOT_MAX_DIR`: 스크립트가 1100px 폭 PNG를 저장할 때마다 같은 상태에서 창을 1920×1017로 키워 한 장 더 저장한다.
  창 크기를 바꾸므로 뒤따르는 단언이 실패할 수 있다.
- `MVM_SHOT_FONT_LOG`: 저장하는 화면마다 웹 문서의 글꼴 이름과 번들 글꼴 로드 여부를 한 줄씩 적는다.
  대체 글꼴로 찍힌 화면을 가려내는 데 쓴다.
"""
import faulthandler
import os
import runpy
import shutil
import sys
import tempfile
from pathlib import Path

if sys.platform == 'win32':
    sys.exit('Windows에서는 check_web_*.py를 직접 실행하세요. 이 보조는 Linux offscreen 전용입니다.')
if len(sys.argv) < 2:
    sys.exit(__doc__)

faulthandler.enable()
ROOT = Path(__file__).resolve().parents[1]
fonts = Path(tempfile.mkdtemp(prefix='mvm-windir-')) / 'Fonts'
fonts.mkdir()
bundled = ROOT / 'src/my_video_manager/web/qt-fonts'
for source, name in (('Pretendard-Regular.ttf', 'malgun.ttf'), ('Pretendard-SemiBold.ttf', 'malgunbd.ttf')):
    if (bundled / source).exists():
        shutil.copy(bundled / source, fonts / name)
os.environ.setdefault('WINDIR', str(fonts.parent))
os.environ['QTWEBENGINE_DISABLE_SANDBOX'] = '1'

MAX_DIR = os.environ.get('MVM_SHOT_MAX_DIR')
FONT_LOG = os.environ.get('MVM_SHOT_FONT_LOG')
FONT_STATE = ("JSON.stringify({family: getComputedStyle(document.body).fontFamily,"
              " loaded: [400, 500, 600].map(weight => document.fonts.check(weight + ' 14px Pretendard', '가A1')),"
              " status: document.fonts.status})")
if MAX_DIR or FONT_LOG:
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtGui import QImage, QPixmap
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    _busy = [False]
    _save_pixmap = QPixmap.save

    def _evaluate(window, code):
        try:
            page = window.web_host.view.page()
        except Exception:
            return None
        result, loop = [], QEventLoop()
        page.runJavaScript(code, lambda value: (result.append(value), loop.quit()))
        QTimer.singleShot(3000, loop.quit)
        loop.exec()
        return result[0] if result else None

    def _hook(save):
        def saved(self, path, *args, **kwargs):
            ok = save(self, path, *args, **kwargs)
            name = os.path.basename(str(path))
            windows = [w for w in QApplication.topLevelWidgets() if type(w).__name__ == 'MainWindow' and w.isVisible()]
            if _busy[0] or not name.endswith('.png') or self.width() != 1100 or not windows:
                return ok
            window = windows[0]
            _busy[0] = True
            try:
                if FONT_LOG:
                    Path(FONT_LOG).parent.mkdir(parents=True, exist_ok=True)
                    with open(FONT_LOG, 'a', encoding='utf-8') as log:
                        log.write(f'{name}\t{_evaluate(window, FONT_STATE)}\n')
                if MAX_DIR:
                    os.makedirs(MAX_DIR, exist_ok=True)
                    size = window.size()
                    window.resize(1920, 1017)
                    QTest.qWait(700)
                    _save_pixmap(window.grab(), os.path.join(MAX_DIR, name))
                    window.resize(size)
                    QTest.qWait(400)
            finally:
                _busy[0] = False
            return ok
        return saved

    QPixmap.save = _hook(QPixmap.save)
    QImage.save = _hook(QImage.save)

script = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(os.path.abspath(script)))
runpy.run_path(script, run_name='__main__')

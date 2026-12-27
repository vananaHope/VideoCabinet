#!/usr/bin/env python3
"""Linux 클라우드에서 실제 앱을 켜 두고 명령 하나씩 마우스·키보드로 조작해 확인한다.

    python scripts/drive_app.py start                 # 데모 영상 6개로 앱을 켠다(--empty면 빈 라이브러리)
    python scripts/drive_app.py doctor                # 켜진 앱이 조작할 만한 상태인지 본다
    python scripts/drive_app.py tree                  # 웹 화면의 역할·이름 목록
    python scripts/drive_app.py click '추천' --role button
    python scripts/drive_app.py key ctrl+4            # X11 키 이름. 여러 개를 이어 적을 수 있다
    python scripts/drive_app.py type '바다'
    python scripts/drive_app.py wait '검색 결과'       # 웹 화면에 글자가 보일 때까지
    python scripts/drive_app.py shot search           # .local/drive-app/<이름>/shots/search.png
    python scripts/drive_app.py js 'document.title'
    python scripts/drive_app.py sql 'SELECT * FROM viewings'
    python scripts/drive_app.py reopen                # 앱을 한 번 더 실행한다(숨긴 창 열기, 완전 종료 뒤 다시 켜기)
    python scripts/drive_app.py stop                  # 켠 프로세스와 데이터만 치운다. 스크린샷은 남는다

`my_video_manager.__main__`을 임시 `--data-dir`로 켠다. 화면은 Xvfb, 입력은 xdotool이 보내는 X11 이벤트,
재생은 실제 mpv(소리 출력 없음)다.
구독 CLI의 배포처와 실행 파일은 `fake_subscription_clis.py`, Gemma 로컬의 것은 `fake_gemma.py`의 가짜다.
`--run <이름>`을 다르게 주면 여러 앱을 동시에 켤 수 있다.
Windows 전용 기능(OCR, DPAPI, 탐색기)은 없다.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'src/my_video_manager/web/index.html'
RUNS = ROOT / '.local/drive-app'
MARK = 'MVM_DRIVE_APP'
TOOLS = {'Xvfb': 'xvfb', 'openbox': 'openbox', 'xdotool': 'xdotool', 'import': 'imagemagick',
         'xmodmap': 'x11-xserver-utils', 'ffmpeg': 'ffmpeg', 'ffprobe': 'ffmpeg'}
LIBRARIES = ('libmpv2', 'libxcb-cursor0', 'libxcb-icccm4', 'libxcb-keysyms1', 'libxcb-shape0', 'libxcb-xkb1',
             'libxkbcommon-x11-0')
# (폴더, 파일 이름, 길이(초), 배경색). 시리즈 자동 묶기, 한글·공백 이름, 하위 폴더가 하나씩 들어 있다.
VIDEOS = (
    ('다큐', '심해의 빛 1화.mp4', 60, 'navy'), ('다큐', '심해의 빛 2화.mp4', 60, 'teal'),
    ('다큐', '심해의 빛 3화.mp4', 60, 'purple'), ('여행', '제주 바다 산책.mp4', 90, 'darkgreen'),
    ('여행/해외', '알프스 트레킹.mkv', 120, 'maroon'), ('여행/해외', 'Iceland Ring Road.mp4', 75, 'gray'),
)
SUBTITLES = '1\n00:00:05,000 --> 00:00:09,000\n바다가 보이면 절반쯤 온 겁니다\n\n' \
            '2\n00:00:20,000 --> 00:00:25,000\n여기서 잠깐 쉬어 갑니다\n'
# 원어·번역 자막이 있는 영상과 (시작, 끝, 원어, 번역). 받아쓰기·번역만 가짜 어댑터가 이 줄을 돌려준다.
SUBTITLED = '알프스 트레킹'
LINES = ((3, 30, 'The ridge is right above us.', '능선이 바로 위예요.'),
         (31, 60, 'We camp here tonight.', '오늘은 여기서 야영해요.'))


def fail(message):
    raise SystemExit(f'실패: {message}')


# ── 앱 프로세스 ───────────────────────────────────────────────────────────────────────────────────────────

def app_main(arguments):
    """앱 프로세스 안에서 돈다. 표시 가속이 없는 X 서버에서 mpv가 넘겨받은 창 안에 그리도록 고정하고 앱을 켠다."""
    import mpv

    from my_video_manager.theme import BUNDLED_FONT, QT_FONT_DIRECTORY

    class EmbeddedMPV(mpv.MPV):
        def __init__(self, *args, **options):
            super().__init__(*args, vo='x11', ao='null', sub_font=BUNDLED_FONT,
                             sub_fonts_dir=str(QT_FONT_DIRECTORY), **options)

    mpv.MPV = EmbeddedMPV

    class ReversibleProtector:
        """Linux에 없는 DPAPI 자리. 키를 저장하고 다시 읽는 화면을 볼 수 있게 할 뿐 암호화가 아니다."""

        def protect(self, data):
            return data[::-1]

        unprotect = protect

    from my_video_manager import api_key_store
    api_key_store.WindowsDPAPI = ReversibleProtector
    import fake_gemma
    import fake_subscription_clis
    folder = Path(arguments[arguments.index('--data-dir') + 1]).parent
    fake_subscription_clis.install(folder / 'cli')
    fake_gemma.install(folder / 'gemma')
    from my_video_manager.__main__ import run
    sys.argv = ['my_video_manager', *arguments]
    run()


def make_videos(folder):
    for index, (directory, name, seconds, color) in enumerate(VIDEOS):
        path = folder / directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'color={color}:size=640x360:rate=5',
                        '-f', 'lavfi', '-i', f'sine=frequency={300 + index * 60}', '-t', str(seconds),
                        '-vf', "drawtext=text='%{pts\\:hms}':fontcolor=white:fontsize=48:x=40:y=40",
                        '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '10', '-c:a', 'aac', '-y', str(path)], check=True)
    (folder / '여행/제주 바다 산책.ko.srt').write_text(SUBTITLES, encoding='utf-8')


def seed(data, folder, scenes):
    """감시 폴더를 검사해 등록하고 영상 하나에 원어·번역 자막을 붙인다. 썸네일은 앱이 만든다.

    scenes면 장면 모델 없이 만든 장면 색인도 넣는다. 맨 위 폴더가 같은 영상끼리 화면이 같다고 본다.
    """
    from datetime import datetime, timezone

    from my_video_manager.adapters import FFmpegMediaReader
    from my_video_manager.core import AppCore
    from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
    from my_video_manager.translation import TranslatedLine

    class Transcriber:
        def transcribe(self, path, spoken_language, **options):
            return TranscriberResult('en', tuple(TranscriptSegment(*line[:3]) for line in LINES), model='demo')

    class Translator:
        def translate(self, lines, spoken_language, **options):
            answers = {original: answer for _, _, original, answer in LINES}
            return tuple(TranslatedLine(line.id, answers[line.text]) for line in lines)

    core = AppCore(media=FFmpegMediaReader(), clock=lambda: datetime.now(timezone.utc), database=data / 'library.sqlite3',
                   transcriber=Transcriber(), translator=Translator())
    core.add_watched_folder(folder)
    core.scan()
    core.request_subtitles(next(video.id for video in core.videos() if video.title == SUBTITLED))
    while core.process_next_subtitle() is not None:
        pass
    while core.process_next_translation() is not None:
        pass
    if scenes:
        import numpy as np
        store, folders = core._scenes.store(), sorted({directory.split('/')[0] for directory, *_ in VIDEOS})
        for video in core.videos():
            top = video.locations[0].path.relative_to(folder).parts[0]
            vector = np.eye(768, dtype=np.float32)[folders.index(top)]
            store.append(video.fingerprint, [0.0, 2.0], [vector, vector], 4.0)
            store.finish(video.fingerprint, 4.0)
    core.close()


# ── 켜기·끄기 ─────────────────────────────────────────────────────────────────────────────────────────────

class Run:
    """켜 둔 앱 하나. 상태는 `state.json`에 있고 스크린샷·로그는 같은 폴더에 남는다."""

    def __init__(self, name):
        if not name or name in ('.', '..') or '/' in name or '\\' in name or Path(name).name != name:
            fail('--run에는 경로가 아닌 폴더 이름 하나만 쓸 수 있다')
        self.name, self.out = name, RUNS / name
        self.check_output()
        self.file = self.out / 'state.json'
        self.state = json.loads(self.file.read_text(encoding='utf-8')) if self.file.exists() else None

    def check_output(self):
        if self.out.resolve() != self.out or self.out.parent != RUNS:
            fail('실행 결과 폴더에 심볼릭 링크나 다른 경로를 쓸 수 없다')

    def need(self):
        if self.state is None:
            fail(f'켜 둔 앱이 없다(--run {self.name}). 먼저 start를 실행한다')
        return self.state

    def save(self):
        self.file.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding='utf-8')

    def owned(self, pid):
        """PID가 다른 프로세스에 다시 쓰였을 수 있으므로 이 스크립트가 넣은 표식이 있을 때만 우리 것으로 본다."""
        try:
            return f'{MARK}={self.state["temp"]}\0'.encode() in Path(f'/proc/{pid}/environ').read_bytes()
        except OSError:
            return False

    def spawn(self, label, command, **environment):
        log = open(self.out / f'{label}.log', 'wb')
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=ROOT,
                                   env={**os.environ, **environment, MARK: self.state['temp']}, start_new_session=True)
        self.state['pids'][label] = process.pid
        self.save()
        return process

    def close(self):
        # state.json의 경로만 믿고 다른 실행이나 사용자 폴더를 지우지 않는다.
        temp = Path(self.state['temp'])
        marker = temp / '.drive-app'
        if (temp.parent != Path(tempfile.gettempdir()) or not temp.name.startswith('mvm-drive-')
                or temp.is_symlink() or not marker.is_file() or marker.is_symlink()
                or marker.read_text(encoding='utf-8') != str(self.out)):
            fail('이 실행이 만든 임시 폴더인지 확인할 수 없다')
        for label in ('second', 'app', 'openbox', 'xvfb'):
            pid = self.state['pids'].get(label)
            if pid is None:
                continue
            for number in (signal.SIGTERM, signal.SIGKILL):
                if not self.owned(pid):
                    break
                os.killpg(pid, number)
                deadline = time.monotonic() + 5
                while self.owned(pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
        shutil.rmtree(temp, ignore_errors=True)
        self.file.unlink(missing_ok=True)
        self.state = None


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def until(predicate, label, seconds):
    deadline = time.monotonic() + seconds
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            fail(f'{seconds}초 안에 되지 않음: {label}')
        time.sleep(0.2)


def missing_packages():
    lost = sorted({package for tool, package in TOOLS.items() if shutil.which(tool) is None})
    for package in LIBRARIES:
        if subprocess.run(['dpkg', '-s', package], capture_output=True).returncode:
            lost.append(package)
    return lost


def start(run, args):
    if run.state is not None:
        fail(f'이미 켜져 있다(--run {run.name}). stop으로 끄거나 다른 --run 이름을 쓴다')
    lost = missing_packages()
    if lost:
        fail('패키지가 없다. 설치: apt-get update -q && apt-get install -y -q ' + ' '.join(lost))
    if not WEB.exists():
        fail('웹 빌드가 없다. 실행: (cd frontend && npm ci && npm run build)')
    run.check_output()
    if run.out.exists():
        shutil.rmtree(run.out)
    (run.out / 'shots').mkdir(parents=True)
    temp = Path(tempfile.mkdtemp(prefix='mvm-drive-'))
    (temp / '.drive-app').write_text(str(run.out), encoding='utf-8')
    data, videos = temp / 'data', temp / '영상'
    data.mkdir()
    run.state = dict(temp=str(temp), data=str(data), videos=str(videos), port=free_port(), scale=args.scale,
                     empty=args.empty, pids={})
    run.save()
    try:
        videos.mkdir()
        if not args.empty:
            make_videos(videos)
            seed(data, videos, args.scenes)
        number = temp / 'display'
        run.spawn('xvfb', ['sh', '-c', f'exec Xvfb -displayfd 3 -screen 0 {1500 * args.scale}x{950 * args.scale}x24 '
                                       f'-nolisten tcp 3>"{number}"'])
        until(lambda: number.exists() and number.read_text().strip(), 'Xvfb', 15)
        run.state['display'] = ':' + number.read_text().strip()
        display = {'DISPLAY': run.state['display']}
        # 창 테두리가 없어야 xdotool이 알려 주는 자리가 창 내용의 자리와 같다.
        rules = temp / 'openbox.xml'
        rules.write_text('<openbox_config xmlns="http://openbox.org/3.4/rc"><applications><application class="*">'
                         '<decor>no</decor></application></applications></openbox_config>')
        run.spawn('openbox', ['openbox', '--config-file', str(rules)], **display)
        launch(run)
        web = Web(run)
        if args.empty:
            until(lambda: '감시 폴더' in web.text(), '빈 라이브러리 안내', 60)
        else:
            ready = 'document.querySelectorAll("[id^=video-]").length'
            until(lambda: web.js(ready) == len(VIDEOS), f'영상 {len(VIDEOS)}개 카드', 25)
            until(lambda: web.js('[...document.images].filter(i => i.complete && i.naturalWidth).length') >= len(VIDEOS),
                  '썸네일', 60)
        x11(run, 'windowactivate', '--sync', window(run))
    except BaseException:
        try:
            if 'display' in run.state:
                capture(run, 'start-failed')
        except (OSError, subprocess.SubprocessError) as error:
            print(f'실패 화면을 찍지 못했다: {error}', file=sys.stderr)
        finally:
            run.close()
        raise
    print(f'켜짐: --run {run.name}, DISPLAY={run.state["display"]}, 결과 폴더 {run.out.relative_to(ROOT)}')


def launch(run, label='app'):
    if label == 'app':
        run.state['started'] = time.time()
    command = [sys.executable, 'scripts/linux_offscreen_check.py', 'scripts/drive_app.py', '_app',
               '--data-dir', run.state['data']]
    process = run.spawn(label, command, DISPLAY=run.state['display'], TMPDIR=run.state['temp'],
                        QT_QPA_PLATFORM='xcb', QT_SCALE_FACTOR=str(run.state['scale']),
                        QTWEBENGINE_REMOTE_DEBUGGING=f'127.0.0.1:{run.state["port"]}',
                        QTWEBENGINE_CHROMIUM_FLAGS='--disable-gpu --no-sandbox --remote-allow-origins=*')
    if label == 'app':
        until(lambda: page_address(run, starting=process), '앱의 웹 화면', 60)


def reopen(run, args):
    """사용자가 바로가기를 다시 누른 것과 같다. 켜져 있으면 그 창을 앞으로, 완전 종료했으면 같은 데이터로 새로 켠다."""
    if run.owned(run.need()['pids']['app']):
        launch(run, 'second')
        until(lambda: not run.owned(run.state['pids']['second']), '두 번째 실행이 끝남', 30)
        del run.state['pids']['second']
        run.save()
    else:
        launch(run)
    until(lambda: Web(run).js('document.querySelectorAll("nav button").length'), '웹 화면 그리기', 30)
    x11(run, 'windowactivate', '--sync', window(run))
    print('창이 앞에 있다')


def stop(run, args):
    run.need()
    run.close()
    print(f'껐다. 남은 증거: {run.out.relative_to(ROOT)}')


def doctor(run, args):
    state, problems = run.need(), []
    for label, pid in state['pids'].items():
        if not run.owned(pid):
            problems.append(f'{label} 프로세스가 죽었다({run.out.relative_to(ROOT)}/{label}.log)')
    if not problems:
        try:
            if Web(run).js('document.title') != 'VideoCabinet':
                problems.append('웹 화면이 VideoCabinet이 아니다')
        except (OSError, SystemExit) as error:
            problems.append(f'웹 화면이 답하지 않는다: {error}')
        active = subprocess.run(['xdotool', 'getactivewindow', 'getwindowname'], env=environment(run), capture_output=True, text=True)
        print('키 입력을 받는 창:', active.stdout.strip() or '없음')
        if not active.stdout.strip():
            problems.append('활성 창이 없어 키 입력이 앱에 가지 않는다')
    newest = max(path.stat().st_mtime for path in (ROOT / 'frontend/src').rglob('*') if path.is_file())
    if newest > WEB.stat().st_mtime:
        problems.append('웹 빌드가 frontend/src보다 오래됐다. npm run build 뒤 다시 켠다')
    if state['pids'].get('app') and run.owned(state['pids']['app']):
        started = state['started']
        changed = [path.name for path in (ROOT / 'src/my_video_manager').glob('*.py') if path.stat().st_mtime > started]
        if changed or WEB.stat().st_mtime > started:
            problems.append(f'앱을 켠 뒤 코드가 바뀌었다({", ".join(changed) or "웹 빌드"}). 다시 켠다')
    log = Path(state['data']) / 'logs/app.log'
    errors = [line for line in log.read_text(encoding='utf-8').splitlines() if ' ERROR ' in line] if log.exists() else []
    if errors:
        problems.append(f'앱 로그의 오류 {len(errors)}줄. 마지막: {errors[-1][:200]}')
    print('영상 폴더:', state['videos'])
    if problems:
        fail('\n  - '.join(['조작할 상태가 아니다', *problems]))
    print('정상')


# ── 웹 화면 읽기(CDP) ──────────────────────────────────────────────────────────────────────────────────────

def page_address(run, *, starting=None):
    if not run.owned(run.state['pids']['app']):
        # 실행 직후 /proc에서 표식을 아직 못 읽어도 실제 자식이 살아 있으면 다음 확인까지 기다린다.
        if starting is not None and starting.poll() is None:
            return None
        fail(f'앱이 시작하다 죽었다: {run.out.relative_to(ROOT)}/app.log')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f'http://127.0.0.1:{run.state["port"]}/json', timeout=3) as response:
            pages = [page for page in json.load(response) if page['type'] == 'page']
    except OSError:
        return None
    return pages[0]['webSocketDebuggerUrl'] if pages else None


class Web:
    """앱 안의 Chromium에 붙어 화면을 읽는다. 조작은 하지 않는다(조작은 X11 입력으로만 한다)."""

    def __init__(self, run):
        from PySide6.QtCore import QCoreApplication, QUrl
        from PySide6.QtNetwork import QNetworkProxy
        from PySide6.QtWebSockets import QWebSocket
        run.need()
        address = until(lambda: page_address(run), '앱의 웹 화면 연결 주소', 10)
        self.app = QCoreApplication.instance() or QCoreApplication([])
        self.answers, self.number = {}, 0
        self.socket = QWebSocket()
        self.socket.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.socket.textMessageReceived.connect(self.receive)
        connected = []
        self.socket.connected.connect(lambda: connected.append(True))
        self.socket.open(QUrl(address))
        self.spin(lambda: connected, '웹 화면 연결')

    def receive(self, text):
        message = json.loads(text)
        if 'id' in message:
            self.answers[message['id']] = message

    def spin(self, predicate, label, seconds=15):
        deadline = time.monotonic() + seconds
        while not predicate():
            self.app.processEvents()
            if time.monotonic() >= deadline:
                fail(f'응답 없음: {label}')
            time.sleep(0.005)

    def call(self, method, **parameters):
        self.number += 1
        number = self.number
        self.socket.sendTextMessage(json.dumps(dict(id=number, method=method, params=parameters)))
        self.spin(lambda: number in self.answers, method)
        answer = self.answers.pop(number)
        if 'error' in answer:
            fail(f'{method}: {answer["error"]["message"]}')
        return answer['result']

    def js(self, code):
        result = self.call('Runtime.evaluate', expression=code, returnByValue=True, awaitPromise=True)
        if 'exceptionDetails' in result:
            fail(result['exceptionDetails'].get('exception', {}).get('description', 'JavaScript 오류'))
        return result['result'].get('value')

    def text(self):
        return self.js('document.body.innerText')

    def nodes(self):
        """화면에 드러난 접근성 노드 (역할, 이름, 상태, DOM 번호)."""
        for node in self.call('Accessibility.getFullAXTree')['nodes']:
            name = node.get('name', {}).get('value', '').strip()
            role = node.get('role', {}).get('value', '')
            if node.get('ignored') or not name or role in ('StaticText', 'InlineTextBox', 'RootWebArea', 'none'):
                continue
            states = {item['name']: item['value'].get('value') for item in node.get('properties', ())}
            shown = ' '.join(key if states[key] in (True, 'true') else f'{key}={states[key]}'
                             for key in ('focused', 'selected', 'checked', 'pressed', 'expanded', 'disabled')
                             if states.get(key) not in (None, False, 'false'))
            yield role, name, shown, node.get('backendDOMNodeId')

    def center(self, backend):
        """배치가 멈춘 뒤의 가운데 자리. 대화상자가 열리는 전환처럼 움직이는 중에 재면 빗나간다."""
        self.call('DOM.scrollIntoViewIfNeeded', backendNodeId=backend)
        before = None
        for _ in range(20):
            quad = self.call('DOM.getContentQuads', backendNodeId=backend)['quads'][0]
            if quad == before:
                return sum(quad[0::2]) / 4, sum(quad[1::2]) / 4
            before = quad
            time.sleep(0.15)
        fail('누를 자리가 계속 움직인다')


# ── 조작·증거 ─────────────────────────────────────────────────────────────────────────────────────────────

def environment(run):
    return {**os.environ, 'DISPLAY': run.need()['display']}


def x11(run, *arguments):
    done = subprocess.run(['xdotool', *map(str, arguments)], env=environment(run), capture_output=True, text=True, timeout=30)
    if done.returncode:
        fail(f'xdotool {arguments[0]}: {done.stderr.strip()}')
    return done.stdout.strip()


def window(run):
    return until(lambda: subprocess.run(['xdotool', 'search', '--onlyvisible', '--name', '^VideoCabinet$'], env=environment(run),
                                        capture_output=True, text=True).stdout.split(), '보이는 주 창', 10)[-1]


def pick(web, name, role):
    if web.js('document.hidden'):
        fail('웹 화면이 재생 화면 뒤에 있거나 창이 숨었다. 재생 화면은 key나 --at으로 조작한다')
    found = [node for node in web.nodes() if role in (None, node[0]) and node[3]]
    matches = [node for node in found if node[1] == name] or [node for node in found if name in node[1]]
    if not matches:
        fail(f"화면에 없다: '{name}'" + (f' ({role})' if role else '') + '. tree로 이름을 확인한다')
    # 단추와 그 안의 제목처럼 겹친 노드는 같은 자리다. 자리가 다른 것이 여럿일 때만 고르지 못한다.
    spots = {tuple(map(round, web.center(node[3]))): node for node in matches}
    if len(spots) > 1:
        fail(f"'{name}'이(가) {len(spots)}곳에 있다. --role이나 더 긴 이름으로 좁힌다:\n" +
             '\n'.join(f'  {node[0]} {node[1][:80]}' for node in spots.values()))
    return next(iter(spots))


def click(run, args):
    if args.at:
        x, y = args.at
    elif args.name:
        x, y = pick(Web(run), args.name, args.role)
    else:
        fail('이름이나 --at X Y가 필요하다')
    scale = run.need()['scale']
    # 같은 자리를 다시 누를 때 --sync는 일어나지 않을 마우스 이동을 기다린다.
    x11(run, 'mousemove', '--window', window(run), round(x * scale), round(y * scale))
    x11(run, 'click', '--repeat', 2 if args.double else 1, '--delay', 80, 3 if args.right else 1)
    time.sleep(0.4)
    print(f'눌렀다: {x:.0f}, {y:.0f}')


def key(run, args):
    for name in args.keys:
        x11(run, 'key', name)
        time.sleep(0.15)
    time.sleep(0.3)


def bind_letters(run, text):
    """자판에 없는 글자(한글 등)를 빈 키에 붙여 둔다.

    xdotool은 그런 글자를 잠깐 붙였다가 바로 떼므로, 앱이 바쁘면 마지막 글자가 사라진다.
    """
    names = {f'U{ord(letter):04X}' for letter in text if ord(letter) > 0x7F}
    if not names:
        return
    table = subprocess.run(['xmodmap', '-pke'], env=environment(run), capture_output=True, text=True, check=True).stdout
    keys = {int(line.split()[1]): line.split('=')[1].split()[:1] for line in table.splitlines()}
    spare = [code for code, bound in keys.items() if code < 256 and (not bound or re.fullmatch('U[0-9A-F]{4,}', bound[0]))]
    if len(names) > len(spare):
        fail(f'한 번에 칠 수 있는 자판 밖 글자는 {len(spare)}가지다. 나눠서 친다')
    subprocess.run(['xmodmap', '-'], env=environment(run), check=True, text=True,
                   input=''.join(f'keycode {code} = {name}\n' for code, name in zip(spare, sorted(names))))


def type_text(run, args):
    bind_letters(run, args.text)
    x11(run, 'type', '--delay', 60, args.text)
    time.sleep(0.4)


def tree(run, args):
    for role, name, states, _ in Web(run).nodes():
        print(f'{role}\t{name[:120]}' + (f'\t[{states}]' if states else ''))


def wait(run, args):
    if (args.text is None) == (args.js is None):
        fail('기다릴 글자와 --js 중 하나만 준다')
    web = Web(run)
    met = (lambda: args.text in web.text()) if args.js is None else (lambda: bool(web.js(args.js)))
    # 재생 화면이나 숨긴 창 뒤에 남은 웹 화면의 옛 글자를 보고 넘어가지 않는다.
    until(lambda: web.js('!document.hidden') and met() != args.gone,
          f"'{args.text or args.js}'" + (' 사라짐' if args.gone else ''), args.timeout)
    print('사라졌다' if args.gone else '맞다' if args.js else '보인다')


def shot(run, args):
    print(capture(run, args.name).relative_to(ROOT))


def capture(run, name):
    path = run.out / 'shots' / f'{name}.png'
    subprocess.run(['import', '-window', 'root', '-crop', x11_crop(run), '+repage', str(path)], env=environment(run), check=True)
    return path


def x11_crop(run):
    """주 창이 있으면 그 자리만, 숨었으면(긴급 탈출) 화면 전체를 잡는다. 겹친 대화상자·메뉴도 함께 찍힌다."""
    found = subprocess.run(['xdotool', 'search', '--onlyvisible', '--name', '^VideoCabinet$', 'getwindowgeometry', '--shell'],
                           env=environment(run), capture_output=True, text=True).stdout
    values = dict(line.split('=') for line in found.splitlines() if '=' in line)
    return '{WIDTH}x{HEIGHT}+{X}+{Y}'.format(**values) if values else '100%x100%+0+0'


def js(run, args):
    print(json.dumps(Web(run).js(args.code), ensure_ascii=False, indent=1))


def sql(run, args):
    with sqlite3.connect(f'file:{run.need()["data"]}/library.sqlite3?mode=ro', uri=True) as db:
        cursor = db.execute(args.query)
        print('\t'.join(column[0] for column in cursor.description))
        for row in cursor:
            print('\t'.join(map(str, row)))


def main():
    if sys.argv[1:2] == ['_app']:
        return app_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--run', default='main', help='켜 둔 앱의 이름(기본 main)')
    commands = parser.add_subparsers(required=True, metavar='명령')

    def command(name, action, *arguments):
        sub = commands.add_parser(name)
        sub.set_defaults(action=action)
        for flags, options in arguments:
            sub.add_argument(*flags, **options)

    command('start', start, (['--empty'], dict(action='store_true')),
            (['--scenes'], dict(action='store_true', help='모델 없이 만든 장면 색인을 넣는다. 같은 맨 위 폴더의 영상끼리 닮았다')),
            (['--scale'], dict(type=int, choices=(1, 2), default=1, help='사람에게 보일 스크린샷은 2')))
    command('stop', stop)
    command('reopen', reopen)
    command('doctor', doctor)
    command('tree', tree)
    command('click', click, (['name'], dict(nargs='?')), (['--role'], {}), (['--double'], dict(action='store_true')),
            (['--right'], dict(action='store_true')),
            (['--at'], dict(nargs=2, type=float, metavar=('X', 'Y'), help='1100×720 창 안의 좌표')))
    command('key', key, (['keys'], dict(nargs='+')))
    command('type', type_text, (['text'], {}))
    command('wait', wait, (['text'], dict(nargs='?')), (['--js'], dict(help='참이 될 때까지 기다릴 식')),
            (['--gone'], dict(action='store_true')),
            (['--timeout'], dict(type=float, default=20)))
    command('shot', shot, (['name'], {}))
    command('js', js, (['code'], {}))
    command('sql', sql, (['query'], {}))
    args = parser.parse_args()
    if sys.platform != 'linux':
        fail('Linux 전용이다. Windows에서는 docs/verification.md의 검사를 쓴다')
    # ffmpeg·ffprobe가 이 스크립트를 부른 셸의 표준 입력(이어질 명령)을 읽지 않게 한다.
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    args.action(Run(args.run), args)


if __name__ == '__main__':
    sys.exit(main())

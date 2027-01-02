"""#535~#538: 비슷한 영상 제안 창과 배너의 화면 검사.

--offscreen은 1100×720에서 후보 0편·3편·20편·긴 제목·예시 부족·기다림 화면을 찍고, 창이 화면 안에 있고 단추 줄이 늘 보이며
카드가 한 줄에 네 장이고 넘치면 카드 격자만 스크롤되는지, 처음에 체크박스가 모두 꺼져 있는지, 카드를 누르면 고른 수가
주 단추에 보이고 붙이면 목록에서 빠지는지, 되돌리기 안내가 생기고 사라져도 카드가 밀리지 않고 누르면 다시 나오는지, ×를 마우스로 두 번 눌러도 한 편만 거절하고
빈자리에 다음 후보가 들며 초점이 다음 카드로 가는지, "현재 폴더만"이 후보를 바로 좁히고 되돌리는지, 태그 편집에서 붙인 뒤의 배너가
칩이 많고 태그 이름이 길어도 칩 줄 높이 안에 한 줄로 남아 격자를 밀지 않는지를 본다. 장면 벡터는 합성 값이고 DB는 임시 폴더에만 만든다.
Linux에서는 scripts/linux_offscreen_check.py로 띄운다.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path, PurePath
import sqlite3
import sys
import tempfile
import threading
from unittest.mock import patch

import numpy as np
from my_video_manager.similar_videos import SIMILAR_LIMIT

FRAME = '[data-dialog-frame]'
CARDS = f'{FRAME} [data-suggestion]'
UNDO = f"""document.querySelector('{FRAME} [aria-label="태그 붙이기 되돌리기"] button')"""
DISMISS = f'{FRAME} [aria-label$="제안 거절"]'
FIRST = f"document.querySelector('{CARDS}').dataset.suggestion"
DIMENSION = 16
LONG_TAG = '아주 긴 태그 이름으로 배너 한 줄 말줄임을 확인하는 VeryLongTagName 완결'
LONG_TITLE = '아주 긴 영상 제목으로 카드 한 줄 말줄임을 확인하는 VeryLongVideoTitleWithoutSpaces 2026 완결판'
CHIP_ROW = '[aria-label="적용한 검색 조건"]'
CHIP = f"[...document.querySelectorAll('{CHIP_ROW} button')].find(b => b.textContent === '비슷한 영상 제안')"
FOLDER_ONLY = f"""document.querySelector('{FRAME} [aria-label="현재 폴더만"]')"""
BANNER = '[aria-label="비슷한 영상 제안 알림"]'


def vector(axis, score, rest):
    """axis와의 코사인이 score이고 나머지는 rest 축에 둔 단위 벡터."""
    value = np.zeros(DIMENSION, dtype=np.float32)
    value[rest] = math.sqrt(max(0.0, 1 - score * score))
    value[axis] = score
    return value


def watched_folder_id(folders, root):
    target = root if isinstance(root, PurePath) else Path(root)
    path_type = type(target)
    return next(
        node['id']
        for node in folders
        if node['kind'] == 'folder' and not node.get('parent') and path_type(node['path']) == target
    )


def prepare_watched_folder(core, directory):
    root = directory / '영상'
    root.mkdir()
    return core.add_watched_folder(root).path


def restore_synthetic_locations(database, root):
    with closing(sqlite3.connect(database)) as db, db:
        rows = [(str(root / f'{video_id}.mp4'), video_id) for (video_id,) in db.execute('SELECT id FROM videos WHERE id % 7')]
        db.executemany('INSERT OR IGNORE INTO locations(path, video_id) VALUES (?, ?)', rows)


def cleanup_resources(*, window, app, core, temporary, wait):
    try:
        try:
            if window is not None:
                wait(lambda: not (window.worker and window.worker.isRunning()), 60)
                window.tray.quit()
                window.wait_for_database_workers()
                window.deleteLater()
                if app is not None:
                    from PySide6.QtCore import QEvent
                    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                    app.processEvents()
        finally:
            if core is not None:
                core.close()
    finally:
        if temporary is not None:
            temporary.cleanup()


def finalize_run(*, output, metrics, window, app, core, temporary, wait):
    try:
        (output / 'metrics.json').write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding='utf-8')
        sys.stdout.reconfigure(errors='backslashreplace')
        print(json.dumps({k: v for k, v in metrics.items() if k != 'layouts'}, ensure_ascii=False, indent=2))
    finally:
        cleanup_resources(window=window, app=app, core=core, temporary=temporary, wait=wait)


# (태그 이름, 축, 장면 색인을 마친 예시 수, 색인하지 않은 예시 수, 후보 점수). 태그마다 축이 달라 서로의 후보가 섞이지 않는다.
SCENARIOS = (
    ('후보 없음', 1, 2, 0, ()),
    ('후보 셋', 2, 2, 0, (0.99, 0.96, 0.93)),
    ('후보 스물', 3, 2, 0, tuple(0.995 - 0.004 * i for i in range(SIMILAR_LIMIT + 4))),
    ('예시 부족', 4, 1, 3, (0.99,)),
    (LONG_TAG, 5, 1, 0, (0.99, 0.98, 0.97)),
)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--offscreen', action='store_true', required=True)
    parser.add_argument('--output', type=Path, default=Path('.local/screens-535'))
    args = parser.parse_args(argv)
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    os.environ.setdefault('QTWEBENGINE_CHROMIUM_FLAGS', '--disable-gpu')

    from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
    from PySide6.QtGui import QColor, QFontDatabase, QImage, QMouseEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from my_video_manager.web_thumbnail import register_thumbnail_scheme
    register_thumbnail_scheme()
    from my_video_manager.core import AppCore, MediaInfo
    from my_video_manager.tags import tag_name_key
    from my_video_manager.ui import MainWindow
    from qt_check_wait import process_for, wait_for

    class FakeMedia:
        def read(self, path):
            return MediaInfo(120, 'matroska')

        def capture(self, path, destination, seconds):
            destination.write_bytes(b'thumbnail')

    app = QApplication([])
    for filename in ('malgun.ttf', 'malgunbd.ttf'):
        QFontDatabase.addApplicationFont(str(Path(os.environ.get('WINDIR', '')) / 'Fonts' / filename))
    args.output.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.TemporaryDirectory(prefix='mvm-535-')
    directory = Path(temporary.name)
    metrics = {'checks': [], 'screenshots': [], 'layouts': {}}
    core = None
    window = None

    def wait(predicate, seconds=30):
        if not wait_for(predicate, seconds):
            raise AssertionError('조건 대기 시간 초과')

    try:
        core = AppCore(media=FakeMedia(), clock=lambda: datetime.now(timezone.utc), database=directory / 'library.sqlite3')
        root = prepare_watched_folder(core, directory)
        (directory / 'thumbnails').mkdir(exist_ok=True)

        tags, plans, number = {}, [], 0
        with closing(sqlite3.connect(core.database)) as db, db:
            def video(title, scenes, tag=None, indexed=True):
                nonlocal number
                number += 1
                fingerprint = f'synthetic-{number:04d}'
                image = QImage(640, 360, QImage.Format.Format_RGB32)
                image.fill(QColor.fromHsv((number * 37) % 360, 120, 150))
                image.save(str(directory / 'thumbnails' / f'{fingerprint}.640.jpg'))
                vid = db.execute('''INSERT INTO videos(fingerprint,title,duration,format,thumbnail,registered_at,width,height,resolution_checked)
                    VALUES (?,?,?,?,?,?,?,?,1)''', (fingerprint, title, 95 + number * 61, 'mp4', f'thumbnails/{fingerprint}.640.jpg',
                                                     '2026-08-01T12:00:00+00:00', 1920, 1080)).lastrowid
                # 몇 편은 파일 없음 영상이다(위치가 없다).
                if number % 7:
                    db.execute('INSERT INTO locations(path,video_id) VALUES (?,?)', (str(root / f'{number}.mp4'), vid))
                if tag is not None:
                    db.execute('INSERT INTO video_tags(video_id, tag_id) VALUES (?, ?)', (vid, tag))
                if indexed:
                    plans.append((fingerprint, scenes))

            for name, axis, examples, unindexed, scores in SCENARIOS:
                tag = tags[name] = db.execute('INSERT INTO tags(name, name_key) VALUES (?, ?)', (name, tag_name_key(name))).lastrowid
                for i in range(examples + unindexed):
                    video(f'{name} 예시 {i + 1}', [vector(axis, 1.0, axis)] * 3, tag, indexed=i < examples)
                for i, score in enumerate(scores):
                    title = LONG_TITLE if (name, i) == ('후보 셋', 1) else f'{name} 후보 {i + 1:02d}'
                    video(title, [vector(axis, score, 8 + i % 8)] * 3)
            for i in range(6):
                video(f'관련 없는 영상 {i + 1}', [vector(15, 1.0, 15)] * 3)
        store = core._scenes.store()
        for fingerprint, scenes in plans:
            store.append(fingerprint, [2.0 * i for i in range(len(scenes))], scenes, 2.0 * len(scenes))
            assert store.finish(fingerprint, 2.0 * len(scenes))
        # 라이브러리는 태그 조건 하나로 연다. 칩 줄에 "비슷한 영상 제안"이 보인다.
        core.save_library_view_options({**core.library_view_options(), 'tags': [tags['후보 셋']]})

        window = MainWindow(core)
        window.resize(1100, 720)
        window.show()
        host, dialogs = window.web_host, window.web_host.dialogs

        def js(code):
            values = []
            host.engine_page.runJavaScript(f'JSON.stringify({code})', values.append)
            wait(lambda: bool(values))
            return json.loads(values[0]) if values[0] else None

        def settle(ms=250):
            process_for(ms)

        def capture(name):
            settle()
            path = args.output / f'{name}.png'
            assert window.grab().save(str(path))
            assert QImage(str(path)).size().width() == 1100
            metrics['screenshots'].append(str(path.resolve()))

        def state():
            return json.loads(dialogs.bridge.snapshot())['dialog']

        def layout(name, cards):
            """창 안에 있고, 단추 줄이 보이고, 틀은 스크롤하지 않으며, 카드는 한 줄에 네 장이고 가로로 넘치지 않는지 잰다."""
            measured = js(f"""(() => {{
              const frame = document.querySelector('{FRAME}'), f = frame.getBoundingClientRect()
              const footer = frame.querySelector('footer').getBoundingClientRect()
              const grid = frame.querySelector('[data-suggestions]')
              const cards = [...frame.querySelectorAll('[data-suggestion]')]
              const titles = cards.map(c => c.querySelector('.truncate'))
              return {{ top: f.top, bottom: f.bottom, left: f.left, right: f.right, innerWidth, innerHeight, footerBottom: footer.bottom,
                frameScroll: frame.scrollHeight > frame.clientHeight + 1, frameOverflowX: frame.scrollWidth > frame.clientWidth,
                cards: cards.length, columns: new Set(cards.map(c => Math.round(c.getBoundingClientRect().left))).size,
                gridScroll: grid ? grid.scrollHeight > grid.clientHeight + 1 : false,
                gridOverflowX: grid ? grid.scrollWidth > grid.clientWidth : false,
                truncated: titles.filter(t => t.scrollWidth > t.clientWidth).length,
                checked: cards.filter(c => c.querySelector('[role=checkbox]').getAttribute('aria-checked') === 'true').length }} }})()""")
            metrics['layouts'][name] = measured
            assert measured['top'] >= 0 and measured['left'] >= 0, measured
            assert measured['bottom'] <= measured['innerHeight'] and measured['right'] <= measured['innerWidth'], measured
            assert measured['footerBottom'] <= measured['bottom'] + 0.5, measured
            assert not measured['frameScroll'] and not measured['frameOverflowX'] and not measured['gridOverflowX'], measured
            assert measured['cards'] == cards, measured
            assert measured['columns'] == min(4, cards), measured
            return measured

        def suggestions(tag, scenario, *, ready=True):
            """태그의 제안 창을 열고 scenario를 실행한다. 창은 끝에서 닫는다."""
            dialog(lambda: dialogs.run('tag-suggestions', tag_id=tags[tag]), scenario, ready=ready)

        def dialog(start, scenario, *, ready=False):
            """start로 대화상자를 열고 scenario를 실행한다. 대화상자는 끝에서 모두 닫는다."""
            failures = []

            def run():
                try:
                    wait(lambda: js(f"!!document.querySelector('{FRAME}')"))
                    if ready:
                        wait(lambda: not state()['suggestions']['pending'])
                    settle()
                    scenario()
                except BaseException as error:
                    failures.append(error)
                finally:
                    while dialogs.active:
                        dialogs.pop()
            QTimer.singleShot(0, run)
            start()
            settle()
            if failures:
                raise failures[0]

        def press(point, timestamp):
            """웹 화면의 한 점을 왼쪽 단추로 누르고 뗀다. Chromium은 timestamp의 간격으로 두 번 누름을 가른다."""
            target = host.view.focusProxy()
            for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                                  (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
                event = QMouseEvent(kind, point, target.mapToGlobal(point), Qt.MouseButton.LeftButton, buttons,
                                    Qt.KeyboardModifier.NoModifier)
                event.setTimestamp(timestamp)
                app.sendEvent(target, event)

        def footer(prefix):
            return js(f"""(() => {{ const b = [...document.querySelectorAll('{FRAME} footer button')].find(b => b.textContent.startsWith('{prefix}'))
              return b ? [b.textContent, b.disabled] : null }})()""")

        def offscreen():
            wait(lambda: js(f'!!{CHIP}'))
            capture('library-chip')
            row = js(f"document.querySelector('{CHIP_ROW}').getBoundingClientRect().height")
            assert row == 32, row
            # 칩이 연 창은 자기 이벤트 루프를 돌린다. 열린 뒤 그 루프 안에서 확인하고 닫는다.
            seen, timer = [], QTimer()

            def opened():
                if dialogs.active:
                    timer.stop()
                    try:
                        wait(lambda: not state()['suggestions']['pending'])
                        seen.append(state()['description'])
                    finally:
                        dialogs.pop()
            timer.timeout.connect(opened)
            timer.start(20)
            js(f'({CHIP}.click(), true)')
            wait(lambda: bool(seen))
            settle()
            assert seen[0].startswith('‘후보 셋’'), seen
            metrics['checks'].append('라이브러리: 태그 조건이 하나면 칩 줄 끝에 비슷한 영상 제안, 칩 줄 높이 2rem 그대로, 누르면 그 태그의 제안 창')

            def none():
                capture('suggestions-0')
                layout('0', 0)
                text = js(f"document.querySelector('{FRAME}').innerText")
                assert '비슷한 영상을 찾지 못했습니다.' in text and '장면 색인 완료된' in text, text
                assert footer('태그 붙이기') == ['태그 붙이기', True]
            suggestions('후보 없음', none)
            metrics['checks'].append('후보 0편: 후보 없음 안내, 주 단추 비활성')

            def three():
                capture('suggestions-3')
                measured = layout('3', 3)
                assert measured['checked'] == 0 and measured['truncated'] == 1, measured
                first, second = (c['id'] for c in state()['suggestions']['videos'][:2])
                # 후보가 창보다 빨리 준비돼도 같은 키가 거절(×) 단추를 누르면 안 된다.
                assert js("document.activeElement.textContent === '닫기'")
                QTest.keyClick(host.view.focusProxy(), Qt.Key.Key_Tab)
                first_check = f"""document.querySelector('[data-suggestion="{first}"] [role=checkbox]')"""
                wait(lambda: js(f"document.activeElement === {first_check}"))
                for checked in ('true', 'false'):
                    QTest.keyClick(host.view.focusProxy(), Qt.Key.Key_Space)
                    wait(lambda expected=checked: js(f"{first_check}?.getAttribute('aria-checked') === '{expected}'"))
                for identifier in (first, second):
                    js(f"(document.querySelector('[data-suggestion=\"{identifier}\"] img').click(), true)")
                settle()
                assert footer('고른') == ['고른 2편에 태그 붙이기', False], footer('고른')
                capture('suggestions-3-chosen')
                js(f"([...document.querySelectorAll('{FRAME} footer button')].find(b => b.textContent.startsWith('고른')).click(), true)")
                wait(lambda: len(state()['suggestions']['videos']) == 1 and not state()['suggestions']['pending'])
                settle()
                capture('suggestions-3-attached')
                layout('3-attached', 1)
                assert '2편에 태그를 붙였습니다.' in js(f"document.querySelector('{FRAME}').innerText")
                # 되돌리기 안내가 저절로 사라져도 고르던 카드가 포인터 아래에서 밀리지 않는다.
                card = f"document.querySelector('{CARDS}').getBoundingClientRect().top"
                offered = js(card)
                dialogs.tag_undo.expire()
                wait(lambda: not js(f'!!{UNDO}'))
                assert js(card) == offered, (js(card), offered)
                js(f"(document.querySelector('{CARDS}').click(), true)")
                settle()
                js(f"([...document.querySelectorAll('{FRAME} footer button')].find(b => b.textContent.startsWith('고른')).click(), true)")
                wait(lambda: js(f'!!{UNDO}'))
                js(f"({UNDO}.click(), true)")
                wait(lambda: len(state()['suggestions']['videos']) == 1 and not state()['suggestions']['pending'])
                settle()
                capture('suggestions-3-undone')
                assert layout('3-undone', 1)['checked'] == 0
            # 첫 렌더에 이미 결과가 있는 경우를 재현한다. 대기 중인 화면은 아래에서 따로 검사한다.
            publish = dialogs.publish
            def publish_ready():
                if not dialogs.active or not state()['suggestions']['pending']:
                    publish()
            with patch.object(dialogs, 'publish', publish_ready):
                suggestions('후보 셋', three)
            metrics['checks'].append('후보 3편: 체크박스 모두 꺼짐, 긴 제목 한 줄 말줄임, 두 장 고르면 주 단추가 2편을 셈, 붙이면 목록에서 빠지고 '
                                     '되돌리기 안내, 안내가 사라져도 카드 자리 그대로, 되돌리면 꺼진 채 다시 나옴')

            def twenty():
                capture('suggestions-20')
                measured = layout('20', SIMILAR_LIMIT)
                assert measured['gridScroll'], measured
                js(f"(document.querySelector('{FRAME} [data-suggestions]').scrollTop = 1e6, true)")
                capture('suggestions-20-end')
                layout('20-end', SIMILAR_LIMIT)
                js(f"(document.querySelector('{FRAME} [data-suggestions]').scrollTop = 0, true)")
                settle()
                before = [video['id'] for video in state()['suggestions']['videos']]
                x, y = js(f"(r => [r.x + r.width / 2, r.y + r.height / 2])(document.querySelector('{DISMISS}').getBoundingClientRect())")
                press(QPointF(x, y), 10_000)
                # 다음 카드가 포인터 아래로 밀려온 뒤에 두 번 누름의 뒤쪽 누름이 온다.
                wait(lambda: js(FIRST) == before[1])
                assert js("document.activeElement.closest('[data-suggestion]')?.dataset.suggestion") == before[1]
                press(QPointF(x, y), 10_150)
                settle()
                wait(lambda: not state()['suggestions']['pending'])
                after = [video['id'] for video in state()['suggestions']['videos']]
                assert after[:-1] == before[1:] and after[-1] not in before, (before, after)
                capture('suggestions-20-dismissed')
                assert layout('20-dismissed', SIMILAR_LIMIT)['checked'] == 0
            suggestions('후보 스물', twenty)
            metrics['checks'].append('후보 20편: 넷씩 다섯 줄, 카드 격자만 스크롤하고 단추 줄은 늘 보임. ×를 두 번 눌러도 '
                                     '한 편만 거절하고 다음 후보가 들며 초점은 다음 카드로 감')

            def few():
                capture('suggestions-few-examples')
                layout('few', 0)
                text = js(f"document.querySelector('{FRAME}').innerText")
                assert '지금은 1편입니다' in text, text
            suggestions('예시 부족', few)
            metrics['checks'].append('예시 부족: 지금 색인된 예시 수와 장면 색인 만들기 안내')

            release = threading.Event()

            def held(tag_id, *, progress, cancelled):
                progress(3, 120)
                while not release.is_set() and not cancelled():
                    release.wait(0.02)
                return None
            original = core.similar_videos
            core.similar_videos = held

            def waiting():
                wait(lambda: '3/120편' in (js(f"document.querySelector('{FRAME}').innerText") or ''))
                assert js("document.activeElement.textContent === '닫기'")
                capture('suggestions-waiting')
                layout('waiting', 0)
                assert footer('태그 붙이기') == ['태그 붙이기', True]
            try:
                suggestions('후보 셋', waiting, ready=False)
            finally:
                release.set()
                core.similar_videos = original
            metrics['checks'].append('기다림: 처음 한 번 장면 요약을 만드는 중 진행 문구, 같은 자리')

        def folder_and_banner():
            page = window.library_page
            core.set_auto_subtitle_rule(tag_id=tags['후보 스물'])
            # 시작 검사는 실제 파일이 없는 위치를 모두 지운다. 검사가 끝난 뒤 처음처럼 일곱 편에 한 편만 빼고 다시 둔다.
            wait(lambda: window.worker is None and not window._startup_scan_timer.isActive())
            restore_synthetic_locations(core.database, root)
            page.refresh()
            page.set_view({**page.options, 'tags': [], 'folder': watched_folder_id(page.index.folders, root)})
            page.publish_library()

            def folder():
                assert not js(f"{FOLDER_ONLY}.getAttribute('aria-checked') === 'true'")
                everywhere = [video['id'] for video in state()['suggestions']['videos']]
                assert any(video['missing'] for video in state()['suggestions']['videos'])
                js(f'({FOLDER_ONLY}.click(), true)')
                wait(lambda: state()['suggestions']['folder_only'])
                settle()
                capture('suggestions-folder-only')
                assert not any(video['missing'] for video in state()['suggestions']['videos'])
                layout('folder-only', len(state()['suggestions']['videos']))
                js(f'({FOLDER_ONLY}.click(), true)')
                wait(lambda: [video['id'] for video in state()['suggestions']['videos']] == everywhere)
            suggestions('후보 스물', folder)
            metrics['checks'].append('현재 폴더만: 켜면 그 폴더에 없는 후보(파일 없음)가 빠지고 끄면 전체로 돌아옴, 처음에는 꺼짐')

            page.set_view({**page.options, 'folder': '', 'viewing': 'unwatched', 'added_preset': '30', 'modified_preset': '30', 'viewed_preset': '30',
                           'tags': [tags[LONG_TAG]]})
            page.set_view({**page.options, 'tags': []})
            page.publish_library()
            settle()
            grid = "document.getElementById('library-grid').getBoundingClientRect().top"
            before = js(grid)
            page.selected_id = next(video.id for video in core.videos() if video.title == f'{LONG_TAG} 후보 01')

            def attach():
                identifier = state()['id']
                assert 'error' not in json.loads(dialogs.bridge.act(identifier, 'add', json.dumps({'name': LONG_TAG})))
            dialog(page.edit_video_tags, attach)
            wait(lambda: js(f"!!document.querySelector('{BANNER}')"))
            settle()
            capture('library-banner')
            measured = js(f"""(() => {{
              const banner = document.querySelector('{BANNER}'), b = banner.getBoundingClientRect(), row = document.querySelector('{CHIP_ROW}').getBoundingClientRect()
              const [name, rest] = banner.querySelectorAll('p > span')
              return {{ top: b.top, bottom: b.bottom, left: b.left, right: b.right, rowTop: row.top, rowBottom: row.bottom, rowRight: row.right, innerWidth,
                nameCut: name.scrollWidth > name.clientWidth, restCut: rest.scrollWidth > rest.clientWidth, text: rest.textContent }} }})()""")
            metrics['layouts']['banner'] = measured
            assert js(grid) == before, (js(grid), before)
            assert measured['rowTop'] <= measured['top'] and measured['bottom'] <= measured['rowBottom'], measured
            assert measured['rowRight'] <= measured['left'] and measured['right'] <= measured['innerWidth'], measured
            assert not measured['restCut'] and measured['text'] == ' 태그와 비슷한 영상 2편 제안', measured
            metrics['checks'].append('배너: 칩 줄 높이 안의 한 줄, 격자 자리 그대로, 긴 태그 이름만 줄고 편수는 다 보임')

        wait(lambda: js("!!document.getElementById('library-grid')"))
        settle()
        offscreen()
        folder_and_banner()
        metrics['result'] = 'passed'
    except Exception as error:
        metrics['result'] = 'failed'
        metrics['failure'] = repr(error)
        raise
    finally:
        finalize_run(output=args.output, metrics=metrics, window=window, app=app, core=core, temporary=temporary, wait=wait)


if __name__ == '__main__':
    main()

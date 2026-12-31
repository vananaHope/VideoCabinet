"""#619 설정의 '저장 공간' 수동 정리 1100×720 화면·잠금·오류·대량 규모와 키보드 흐름 검사.

화면: python scripts/check_web_storage.py --offscreen --output .local/screens-619
실창: python scripts/check_web_storage.py --verify
모든 앱 데이터와 임시 영상은 OS 임시 폴더에만 만들고 끝날 때 지운다.
"""
import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(encoding='utf-8', errors='replace')

ROOT = Path(__file__).resolve().parents[1]
PARTS = ('flow', 'locks-errors', 'many')


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--offscreen', action='store_true', help='오프스크린 화면·레이아웃·상태 검사')
    mode.add_argument('--verify', action='store_true', help='실창 키보드 정리 흐름 검사(스크린샷 없음)')
    parser.add_argument('--output', type=Path, default=ROOT / '.local/screens-619')
    parser.add_argument('--part', choices=PARTS, help='offscreen 검사 가운데 하나만. 없으면 모두 동시에 돌린다')
    return parser.parse_args()


def _run_offscreen_parallel(args: argparse.Namespace) -> int:
    args.output.mkdir(parents=True, exist_ok=True)
    runs = {
        part: subprocess.Popen(
            [sys.executable, __file__, '--offscreen', '--output', str(args.output), '--part', part]
        )
        for part in PARTS
    }
    codes = {part: run.wait() for part, run in runs.items()}

    merged_checks: list[str] = []
    merged_layouts: dict[str, object] = {}
    merged_measured: dict[str, object] = {}
    part_results: dict[str, object] = {}
    failed_parts: dict[str, object] = {}

    for part in PARTS:
        code = codes[part]
        part_file = args.output / f'offscreen-{part}-results.json'
        if code != 0:
            failed_parts[part] = {'exit_code': code}
        if part_file.is_file():
            data = json.loads(part_file.read_text(encoding='utf-8'))
            part_results[part] = {
                'exit_code': code,
                'passed': data.get('passed', len(data.get('checks', []))),
                'checks': data.get('checks', []),
            }
            merged_checks.extend(data.get('checks', []))
            merged_layouts.update(data.get('layouts', {}))
            merged_measured.update(data.get('measured', {}))
        else:
            part_results[part] = {'exit_code': code, 'missing_result_file': True}
            failed_parts.setdefault(part, {'exit_code': code, 'missing_result_file': True})

    summary = {
        'mode': 'offscreen',
        'ok': not failed_parts,
        'parts': part_results,
        'failed_parts': failed_parts,
        'passed': len(merged_checks),
        'checks': merged_checks,
        'layouts': merged_layouts,
        'measured': merged_measured,
    }
    (args.output / 'offscreen-results.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    print(
        json.dumps(
            {
                'mode': 'offscreen',
                'ok': summary['ok'],
                'passed': summary['passed'],
                'failed_parts': failed_parts,
                'measured': merged_measured,
                'checks': merged_checks,
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    if failed_parts:
        nonzero = [abs(code) for code in codes.values() if code != 0]
        return max(nonzero) if nonzero else 1
    return 0


args = _parse_args()
if args.offscreen and not args.part:
    sys.exit(_run_offscreen_parallel(args))

os.environ['QT_QPA_PLATFORM'] = 'offscreen' if args.offscreen else 'windows'
if args.offscreen:
    os.environ['QTWEBENGINE_CHROMIUM_FLAGS'] = '--disable-gpu'
if not shutil.which('ffprobe'):
    os.environ['PATH'] = str(ROOT / '.runtime/ffmpeg') + os.pathsep + os.environ['PATH']

import numpy as np
from PySide6.QtCore import QEvent, QEventLoop, QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QFocusEvent, QFontDatabase, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog
from my_video_manager.web_thumbnail import register_thumbnail_scheme

register_thumbnail_scheme()

from my_video_manager.core import AppCore, MediaInfo, ScanResult
from my_video_manager.scene_index import SCENE_INDEX_FILE
from my_video_manager.seek_preview import PreviewCache, preview_times
from my_video_manager.storage_cleanup import (
    StorageCategorySummary,
    StorageCleanupCategory,
    StorageCleanupResult,
    StorageCleanupSummary,
    StorageKindResult,
    StorageKindSummary,
)
from my_video_manager.ui import MainWindow

app = QApplication([])
if args.offscreen and os.name == 'nt':
    # Windows offscreen 플러그인은 시스템 글꼴을 자동으로 열거하지 않는다.
    for font_name in ('malgun.ttf', 'malgunbd.ttf'):
        QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR']) / 'Fonts' / font_name))

if args.offscreen:
    args.output.mkdir(parents=True, exist_ok=True)

_temp_dir = tempfile.TemporaryDirectory(prefix='mvm-storage-check-')
workspace = Path(_temp_dir.name).resolve()

checks: list[str] = []
layouts: dict[str, object] = {}
measured: dict[str, object] = {}
_open_sessions: list[tuple[MainWindow, AppCore]] = []

SECTION = 'section[aria-label="저장 공간 설정"]'
SUMMARY_CARD = '[aria-label="정리 가능 용량 요약"]'
CLEAN_CARD = '[aria-label="선택 항목 정리"]'
RESULT_CARD = '[aria-label="정리 결과 요약"]'
CLEAN_BUTTON = '[data-storage-clean]'
REFRESH_BUTTON = '[data-storage-refresh]'
DIALOG = '[role=alertdialog]'
MISSING_WARNING = '썸네일을 지우면 라이브러리 카드가 빈 썸네일로 바뀝니다'


class FakeMedia:
    def __init__(self, *, frame_count: int = 80):
        self.frame_count = frame_count

    def read(self, path: Path) -> MediaInfo:
        return MediaInfo(120.0, 'mp4', 1920, 1080)

    def capture(self, path: Path, destination: Path, seconds: float) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        image = QImage(320, 180, QImage.Format.Format_RGB32)
        image.fill(QColor(54, 88, 122))
        image.save(str(destination), 'JPG')

    def scene_frames(self, path: Path, *, start: float, interval: float, size: int, cancellation, hardware: bool = False):
        frame = bytes(size * size * 3)
        for index in range(self.frame_count):
            if cancellation.is_set():
                return
            yield start + index * interval, frame

    def capture_frames(self, path: Path, times, *, size: int, cancellation):
        for seconds in times:
            if cancellation.is_set():
                return
            yield seconds, b'\xff\xd8\xff\xd9' + bytes(64)


class FakeSceneEncoder:
    def __init__(self, dim: int = 512):
        self.dim = dim

    def prepare_images(self, acceleration: str) -> str:
        return 'cpu'

    def encode_images(self, pixels):
        vec = np.zeros((1, self.dim), dtype=np.float32)
        vec[0, 0] = 1.0
        return vec

    def encode_text(self, query: str):
        vec = np.zeros(self.dim, dtype=np.float32)
        vec[0] = 1.0
        return vec


class DummyPlayer:
    def __init__(self, surface):
        self.commands = []

    def play(self, *args, **kwargs):
        pass

    def close(self):
        pass

    def take_positions(self):
        return []

    def take_eof(self):
        return False

    def execute(self, command):
        self.commands.append(command)


@dataclass
class CleanupFixture:
    kept_id: int
    excluded_id: int
    missing_id: int
    kept_fingerprint: str
    excluded_fingerprint: str
    excluded_video_path: Path
    kept_thumb: Path
    excluded_thumb: Path
    missing_thumb: Path
    kept_preview: Path
    excluded_preview: Path
    missing_preview: Path
    orphan_thumb: Path
    orphan_preview: Path
    temp_file: Path
    user_file: Path
    scene_bytes_before: int


def settle(ms: int = 200) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_until(predicate, message: str = '조건 대기', timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        # QTest.qWait는 GIL을 쥔 채 기다리므로 QEventLoop로 배경 스레드가 진행되게 한다.
        settle(20)
    raise AssertionError(f'{message} 시간 초과')


def js(window: MainWindow, expression: str):
    values = []
    window.web_host.engine_page.runJavaScript(f'JSON.stringify({expression})', values.append)
    wait_until(lambda: bool(values), f'JS 평가: {expression[:80]}')
    raw = values[0]
    return None if raw is None else json.loads(raw)


def key(window: MainWindow, code, modifiers=Qt.KeyboardModifier.NoModifier) -> None:
    if not args.offscreen and not window.isActiveWindow():
        window.raise_()
        window.activateWindow()
        assert QTest.qWaitForWindowActive(window, 5000), '검증 창 활성화 실패'
    target = window.web_host.view.focusProxy() or window.focusWidget() or window
    QTest.keyClick(target, code, modifiers)
    settle(120)


def click_selector(window: MainWindow, selector: str) -> None:
    if not args.offscreen and not window.isActiveWindow():
        window.raise_()
        window.activateWindow()
        assert QTest.qWaitForWindowActive(window, 5000), '검증 창 활성화 실패'
    window.web_host.view.setFocus()
    point = js(
        window,
        f"""(() => {{
            const e = document.querySelector({json.dumps(selector)});
            if (!e) return null;
            e.scrollIntoView({{block: 'nearest'}});
            const r = e.getBoundingClientRect();
            return [r.x + r.width / 2, r.y + r.height / 2];
        }})()""",
    )
    assert point is not None, f'요소를 찾을 수 없음: {selector}'
    QTest.mouseClick(
        window.web_host.view.focusProxy(),
        Qt.MouseButton.LeftButton,
        pos=QPoint(int(point[0]), int(point[1])),
    )
    settle(120)


def click_button_text(window: MainWindow, text: str, inside: str = 'body') -> None:
    if not args.offscreen and not window.isActiveWindow():
        window.raise_()
        window.activateWindow()
        assert QTest.qWaitForWindowActive(window, 5000), '검증 창 활성화 실패'
    window.web_host.view.setFocus()
    point = js(
        window,
        f"""(() => {{
            const buttons = [...document.querySelectorAll({json.dumps(inside)} + ' button')];
            const e = buttons.find(el => el.textContent?.trim() === {json.dumps(text)} && el.getClientRects().length > 0);
            if (!e) return null;
            e.scrollIntoView({{block: 'nearest'}});
            const r = e.getBoundingClientRect();
            return [r.x + r.width / 2, r.y + r.height / 2];
        }})()""",
    )
    assert point is not None, f'단추를 찾을 수 없음: {text} (안쪽: {inside})'
    QTest.mouseClick(
        window.web_host.view.focusProxy(),
        Qt.MouseButton.LeftButton,
        pos=QPoint(int(point[0]), int(point[1])),
    )
    settle(120)


def storage_state(window: MainWindow) -> dict:
    bridge = window.web_host.controllers['settings'].bridge
    return json.loads(bridge.storageSnapshot())


def wait_storage_idle(window: MainWindow, *, require_loaded: bool = True, timeout: float = 20.0) -> dict:
    def ready():
        state = storage_state(window)
        if state['busy']:
            return False
        if require_loaded and not state['loaded']:
            return False
        return True

    wait_until(ready, '저장 공간 작업 완료', timeout=timeout)
    settle(150)
    return storage_state(window)


def scroll_storage(window: MainWindow, top: int) -> int:
    value = js(
        window,
        f"""(() => {{
            const section = document.querySelector({json.dumps(SECTION)});
            const box = section?.closest('.overflow-y-auto');
            if (!box) return -1;
            box.scrollTop = {int(top)};
            return Math.round(box.scrollTop);
        }})()""",
    )
    assert value >= 0, '저장 공간 스크롤 컨테이너를 찾을 수 없음'
    settle(180)
    return value


def capture(window: MainWindow, name: str) -> None:
    if not args.offscreen:
        return
    settle(250)
    picture = window.grab().toImage()
    assert (picture.width(), picture.height()) == (1100, 720), (picture.width(), picture.height())
    picture.save(str(args.output / f'web-{name}.png'))


def assert_layout(window: MainWindow, label: str) -> dict:
    state = js(
        window,
        f"""(() => {{
            const section = document.querySelector({json.dumps(SECTION)});
            if (!section || section.hidden) return {{found: false}};
            const box = section.closest('.overflow-y-auto');
            const boxRect = box ? box.getBoundingClientRect() : null;
            const cards = [...section.querySelectorAll(':scope > section')].filter(el => !el.hidden && el.getClientRects().length > 0);
            const cardReports = cards.map(card => {{
                const rect = card.getBoundingClientRect();
                const controls = [...card.querySelectorAll('button, [role="checkbox"]')].filter(el => el.getClientRects().length > 0);
                const badControls = controls
                    .map(el => {{
                        const r = el.getBoundingClientRect();
                        const ok = r.width > 0 && r.height > 0 && r.left >= rect.left - 1 && r.right <= rect.right + 1;
                        return ok ? null : {{
                            text: (el.textContent || el.id || el.getAttribute('aria-label') || '').trim(),
                            left: Math.round(r.left),
                            right: Math.round(r.right),
                            width: Math.round(r.width),
                            height: Math.round(r.height),
                            cardLeft: Math.round(rect.left),
                            cardRight: Math.round(rect.right),
                        }};
                    }})
                    .filter(Boolean);
                return {{
                    label: card.getAttribute('aria-label') || card.getAttribute('data-storage-category') || 'card',
                    top: Math.round(rect.top),
                    bottom: Math.round(rect.bottom),
                    overflow: card.scrollWidth > card.clientWidth + 1,
                    scrollWidth: card.scrollWidth,
                    clientWidth: card.clientWidth,
                    insideViewport: boxRect ? (rect.left >= boxRect.left - 1 && rect.right <= boxRect.right + 1) : true,
                    controlCount: controls.length,
                    badControls,
                }};
            }});
            const cardGaps = [];
            for (let i = 1; i < cardReports.length; i++) {{
                cardGaps.push({{
                    from: cardReports[i - 1].label,
                    to: cardReports[i].label,
                    gap: Math.round(cards[i].getBoundingClientRect().top - cards[i - 1].getBoundingClientRect().bottom),
                }});
            }}
            return {{
                found: true,
                docOverflow: document.documentElement.scrollWidth > innerWidth,
                docScrollWidth: document.documentElement.scrollWidth,
                innerWidth,
                containerOverflow: box ? box.scrollWidth > box.clientWidth + 1 : false,
                containerScrollWidth: box ? box.scrollWidth : 0,
                containerClientWidth: box ? box.clientWidth : 0,
                scrollHeight: box ? box.scrollHeight : 0,
                clientHeight: box ? box.clientHeight : 0,
                cards: cardReports,
                cardGaps,
            }};
        }})()""",
    )
    layouts[label] = state
    assert state and state.get('found'), f'[{label}] 저장 공간 설정 구역이 보이지 않음: {state}'
    assert not state['docOverflow'], f'[{label}] 문서 가로 넘침: {state}'
    assert not state['containerOverflow'], f'[{label}] 스크롤 영역 가로 넘침: {state}'
    assert len(state['cards']) >= 5, f'[{label}] 카드 수가 부족함: {state}'
    for card in state['cards']:
        assert not card['overflow'], f'[{label}] 카드 가로 넘침 ({card["label"]}): {card}'
        assert card['insideViewport'], f'[{label}] 카드가 뷰포트 폭을 벗어남 ({card["label"]}): {card}'
        assert not card['badControls'], f'[{label}] 카드 밖/잘린 조작 요소 ({card["label"]}): {card}'
    for gap_info in state['cardGaps']:
        assert 11 <= gap_info['gap'] <= 13, f'[{label}] 카드 간격 이상 ({gap_info["from"]} -> {gap_info["to"]}): {gap_info}'
    return state


def make_core(name: str, *, media: FakeMedia | None = None, encoder: FakeSceneEncoder | None = None) -> AppCore:
    core = AppCore(
        database=workspace / name / 'data' / 'library.sqlite3',
        media=media or FakeMedia(),
        clock=lambda: datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        scene_encoder=encoder or FakeSceneEncoder(),
    )
    core.set_automatic_detection_enabled(False)
    return core


def make_window(core: AppCore) -> MainWindow:
    window = MainWindow(core, player_factory=DummyPlayer)
    window.resolutions.shutdown()
    window.resize(1100, 720)
    _open_sessions.append((window, core))
    window.show()
    if not args.offscreen:
        window.raise_()
        window.activateWindow()
    wait_until(
        lambda: window.web_host._frontend_ready and 'settings' in window.web_host._ready_pages,
        'React 초기화',
    )
    settle(200)
    return window


def close_session(window: MainWindow, core: AppCore) -> None:
    if hasattr(window, '_startup_scan_timer'):
        window._startup_scan_timer.stop()
    try:
        settings = window.web_host.controllers.get('settings')
        if settings is not None:
            if settings.backups.busy:
                wait_until(lambda: not json.loads(settings.bridge.backupSnapshot())['busy'], '백업 정리 대기', timeout=10)
            if settings.storage.busy:
                wait_until(lambda: not storage_state(window)['busy'], '저장 공간 정리 대기', timeout=10)
        if window.library_page.worker is not None:
            wait_until(lambda: window.library_page.worker is None, '검사 작업 대기', timeout=10)
    finally:
        window.tray.quit()
        window.wait_for_database_workers()
        window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        core.close()
        if (window, core) in _open_sessions:
            _open_sessions.remove((window, core))


def open_storage_tab(window: MainWindow) -> None:
    window.navigate_web_tab('settings')
    wait_until(lambda: js(window, "!!document.querySelector('[data-category=storage]')"), '설정 분류 목록')
    click_selector(window, '[data-category=storage]')
    wait_until(
        lambda: js(window, f"(() => {{ const e = document.querySelector({json.dumps(SECTION)}); return !!e && !e.hidden; }})()"),
        '저장 공간 구역 표시',
    )
    wait_storage_idle(window, require_loaded=True)


def _write_preview(core: AppCore, fingerprint: str, payload: bytes = b'P' * 4096) -> Path:
    cache = PreviewCache(core.database.parent / 'previews')
    times = preview_times(120.0)
    cache.save(fingerprint, times, {times[0]: b'\xff\xd8\xff\xd9' + payload})
    return cache.path(fingerprint)


def _scene_disk_bytes(core: AppCore) -> int:
    base = core.database.parent / SCENE_INDEX_FILE
    total = 0
    for path in (base, Path(str(base) + '-wal')):
        if path.exists():
            total += path.stat().st_size
    return total


def _index_videos(core: AppCore, video_ids: list[int]) -> None:
    before = core.scene_index_finished_count
    core.request_scene_index(video_ids)
    wait_until(
        lambda: not core.scene_index_status().running
        and core.scene_index_finished_count >= before + len(video_ids),
        '장면 색인 완료',
    )


def seed_cleanup_fixture(name: str) -> tuple[AppCore, CleanupFixture]:
    core = make_core(name, media=FakeMedia(frame_count=80), encoder=FakeSceneEncoder(dim=512))
    folder = workspace / name / 'videos'
    folder.mkdir(parents=True, exist_ok=True)
    core.add_watched_folder(folder)

    kept_path = folder / 'kept.mp4'
    excluded_path = folder / 'excluded.mp4'
    missing_path = folder / 'missing.mp4'
    kept_path.write_bytes(b'kept-video-content-' * 200)
    excluded_path.write_bytes(b'excluded-video-content-' * 200)
    missing_path.write_bytes(b'missing-video-content-' * 200)
    core.scan()

    by_title = {v.title: v for v in core.videos()}
    kept_v = by_title['kept']
    excluded_v = by_title['excluded']
    missing_v = by_title['missing']

    core.add_video_tag(kept_v.id, '보관태그')
    core.playback.start(kept_v.id, 10.0)
    core.playback.report(25.0)
    kept_hl = core._highlights.add_point()
    core.update_highlight(kept_hl.id, start=25.0, end=None, note='보관 하이라이트')
    core.end_playback()

    core.add_video_tag(excluded_v.id, '제외태그')
    core.playback.start(excluded_v.id, 5.0)
    core.playback.report(40.0)
    excl_hl = core._highlights.add_point()
    core.update_highlight(excl_hl.id, start=40.0, end=None, note='제외 하이라이트')
    core.end_playback()

    _index_videos(core, [kept_v.id, excluded_v.id])
    assert {kept_v.fingerprint, excluded_v.fingerprint} <= core._scenes.indexed()

    kept_preview = _write_preview(core, kept_v.fingerprint, payload=b'K' * 4096)
    excluded_preview = _write_preview(core, excluded_v.fingerprint, payload=b'E' * 4096)
    missing_preview = _write_preview(core, missing_v.fingerprint, payload=b'M' * 4096)

    core.exclude_video(excluded_v.id)
    assert excluded_path.is_file()

    missing_path.unlink()
    core.scan()
    assert core.video(missing_v.id).missing and not core.video(missing_v.id).excluded

    kept_thumb = core.video(kept_v.id).thumbnail
    excluded_thumb = core.video(excluded_v.id).thumbnail
    missing_thumb = core.video(missing_v.id).thumbnail
    assert kept_thumb and kept_thumb.is_file()
    assert excluded_thumb and excluded_thumb.is_file()
    assert missing_thumb and missing_thumb.is_file()

    thumbs_dir = core.database.parent / 'thumbnails'
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    orphan_hash = 'a' * 64
    orphan_thumb = thumbs_dir / f'{orphan_hash}.640.jpg'
    orphan_thumb.write_bytes(b'\xff\xd8\xff\xe0' + b'O' * 2048)
    orphan_preview = _write_preview(core, f'v1:10:{orphan_hash}', payload=b'O' * 4096)
    temp_file = thumbs_dir / '.prefetch-deadbeef.jpg'
    temp_file.write_bytes(b'T' * 512)
    user_file = thumbs_dir / 'notes.txt'
    user_file.write_bytes(b'user-notes-keep-intact\n')

    scene_bytes_before = _scene_disk_bytes(core)
    assert scene_bytes_before > 0

    fixture = CleanupFixture(
        kept_id=kept_v.id,
        excluded_id=excluded_v.id,
        missing_id=missing_v.id,
        kept_fingerprint=kept_v.fingerprint,
        excluded_fingerprint=excluded_v.fingerprint,
        excluded_video_path=excluded_path,
        kept_thumb=kept_thumb,
        excluded_thumb=excluded_thumb,
        missing_thumb=missing_thumb,
        kept_preview=kept_preview,
        excluded_preview=excluded_preview,
        missing_preview=missing_preview,
        orphan_thumb=orphan_thumb,
        orphan_preview=orphan_preview,
        temp_file=temp_file,
        user_file=user_file,
        scene_bytes_before=scene_bytes_before,
    )
    core._check_storage_fixture = fixture
    return core, fixture


def run_keyboard_cleanup_flow(window: MainWindow, core: AppCore, *, offscreen: bool, capture_fn=None) -> None:
    fixture: CleanupFixture = core._check_storage_fixture
    host = window.web_host

    if offscreen and not js(window, 'document.hasFocus()'):
        QApplication.sendEvent(
            host.view.focusProxy(),
            QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.TabFocusReason),
        )
        wait_until(lambda: js(window, 'document.hasFocus()'), '오프스크린 창 초점')
    elif not offscreen:
        window.raise_()
        window.activateWindow()
        assert QTest.qWaitForWindowActive(window, 5000), '실창 활성화 실패'

    key(window, Qt.Key.Key_8, Qt.KeyboardModifier.ControlModifier)
    wait_until(
        lambda: host.active_tab == 'settings'
        and js(window, "document.activeElement?.closest('#settings-category') !== null"),
        'Ctrl+8 설정 탭 초점',
    )

    for _ in range(15):
        if js(window, "document.activeElement?.dataset?.category") == 'storage':
            break
        key(window, Qt.Key.Key_Tab)
    assert js(window, "document.activeElement?.dataset?.category") == 'storage', '저장 공간 분류 초점 실패'
    key(window, Qt.Key.Key_Return)

    wait_storage_idle(window, require_loaded=True)
    wait_until(
        lambda: js(
            window,
            f"""(() => {{
                const sec = document.querySelector({json.dumps(SECTION)});
                const clean = document.querySelector({json.dumps(CLEAN_BUTTON)});
                return !!sec && !sec.hidden && !!clean && !clean.disabled;
            }})()""",
        ),
        '저장 공간 화면 집계 반영',
    )

    assert js(window, "document.getElementById('storage-category-excluded')?.getAttribute('aria-checked')") == 'true'
    assert js(window, "document.getElementById('storage-category-orphan')?.getAttribute('aria-checked')") == 'true'
    assert js(window, "document.getElementById('storage-category-missing')?.getAttribute('aria-checked')") == 'false'

    missing_text = js(window, "document.querySelector('[data-storage-category=missing]')?.textContent ?? ''")
    assert MISSING_WARNING in missing_text, missing_text

    if capture_fn:
        scroll_storage(window, 0)
        capture_fn('storage-few')
        assert_layout(window, 'storage-few')

    for _ in range(30):
        if js(window, "document.activeElement?.hasAttribute('data-storage-clean') ?? false"):
            break
        key(window, Qt.Key.Key_Tab)
    assert js(window, "document.activeElement?.hasAttribute('data-storage-clean') ?? false"), '선택 항목 정리 버튼 초점 실패'
    key(window, Qt.Key.Key_Return)

    wait_until(
        lambda: host.dialogs.blocks_shell_actions and js(window, f"!!document.querySelector({json.dumps(DIALOG)})"),
        '확인 대화상자 표시',
    )
    dialog_text = js(window, f"document.querySelector({json.dumps(DIALOG)})?.textContent ?? ''")
    assert '제외 영상' in dialog_text and 'DB에 연결되지 않은 고아 캐시' in dialog_text, dialog_text
    assert '파일 없음 영상' not in dialog_text, dialog_text
    assert '예상 확보 용량' in dialog_text, dialog_text
    assert '원본 영상 파일은 그대로 남습니다' in dialog_text, dialog_text

    if capture_fn:
        capture_fn('storage-confirm')

    key(window, Qt.Key.Key_Escape)
    wait_until(
        lambda: not host.dialogs.blocks_shell_actions
        and not js(window, f"!!document.querySelector({json.dumps(DIALOG)})"),
        'Esc 확인 대화상자 취소',
    )
    assert fixture.excluded_thumb.is_file() and fixture.excluded_preview.is_file()
    assert fixture.orphan_thumb.is_file() and fixture.orphan_preview.is_file()
    assert core.video(fixture.excluded_id).thumbnail is not None
    assert fixture.excluded_fingerprint in core._scenes.indexed()

    wait_until(
        lambda: js(window, "document.activeElement?.hasAttribute('data-storage-clean') ?? false"),
        '취소 후 선택 항목 정리 버튼 초점 복귀',
    )
    key(window, Qt.Key.Key_Return)
    wait_until(
        lambda: host.dialogs.blocks_shell_actions and js(window, f"!!document.querySelector({json.dumps(DIALOG)})"),
        '확인 대화상자 재열기',
    )
    for _ in range(6):
        if js(window, "document.activeElement?.textContent?.trim()") == '정리 실행':
            break
        key(window, Qt.Key.Key_Tab)
    assert js(window, "document.activeElement?.textContent?.trim()") == '정리 실행', '정리 실행 버튼 초점 실패'
    key(window, Qt.Key.Key_Return)

    wait_until(
        lambda: (not storage_state(window)['busy'])
        and storage_state(window)['lastResult'] is not None
        and js(window, f"!!document.querySelector({json.dumps(RESULT_CARD)})"),
        '저장 공간 정리 완료',
    )
    settle(200)
    done_state = storage_state(window)
    assert done_state['error'] == '', done_state
    last_result = done_state['lastResult']
    assert last_result['reclaimedBytes'] > 0, last_result
    assert last_result['sceneIndex']['cleaned'] == 1, last_result
    assert last_result['thumbnails']['cleaned'] == 2, last_result
    assert last_result['previews']['cleaned'] == 2, last_result

    result_text = js(window, f"document.querySelector({json.dumps(RESULT_CARD)})?.textContent ?? ''")
    assert '실제 회수' in result_text, result_text
    assert '정리 1건' in result_text and '정리 2건' in result_text, result_text
    assert '장면 색인 만들기' in result_text, result_text

    if capture_fn:
        scroll_storage(window, 100000)
        capture_fn('storage-done-success')
        assert_layout(window, 'storage-done-success')

    assert not fixture.excluded_thumb.exists(), '제외 영상 썸네일이 지워지지 않음'
    assert not fixture.excluded_preview.exists(), '제외 영상 미리보기가 지워지지 않음'
    assert core.video(fixture.excluded_id).thumbnail is None, '제외 영상 DB 썸네일 컬럼이 비워지지 않음'
    assert len(core.video_tags(fixture.excluded_id)) == 1, '제외 영상 태그가 손실됨'
    assert len(core.highlights(fixture.excluded_id)) == 1, '제외 영상 하이라이트가 손실됨'
    assert len(core.viewings(fixture.excluded_id)) >= 1, '제외 영상 시청 기록이 손실됨'
    assert fixture.excluded_video_path.is_file(), '제외 영상 원본 파일이 사라짐'
    assert fixture.excluded_fingerprint not in core._scenes.indexed(), '제외 영상 장면 색인이 남아 있음'

    assert not fixture.orphan_thumb.exists(), '고아 썸네일이 지워지지 않음'
    assert not fixture.orphan_preview.exists(), '고아 미리보기가 지워지지 않음'
    assert fixture.temp_file.is_file(), '진행 중 임시 파일이 지워짐'
    assert fixture.user_file.is_file(), '사용자 파일이 지워짐'

    assert fixture.missing_thumb.is_file(), '선택하지 않은 파일 없음 영상 썸네일이 지워짐'
    assert core.video(fixture.missing_id).thumbnail is not None, '파일 없음 영상 DB 썸네일이 비워짐'
    assert fixture.missing_preview.is_file(), '선택하지 않은 파일 없음 영상 미리보기가 지워짐'

    assert fixture.kept_thumb.is_file(), '보관 영상 썸네일이 지워짐'
    assert core.video(fixture.kept_id).thumbnail is not None, '보관 영상 DB 썸네일이 비워짐'
    assert fixture.kept_preview.is_file(), '보관 영상 미리보기가 지워짐'
    assert fixture.kept_fingerprint in core._scenes.indexed(), '보관 영상 장면 색인이 사라짐'
    assert core.scene_indexed_video_count() == 1
    assert len(core.video_tags(fixture.kept_id)) == 1
    assert len(core.highlights(fixture.kept_id)) == 1

    scene_bytes_after = _scene_disk_bytes(core)
    assert scene_bytes_after < fixture.scene_bytes_before, (scene_bytes_after, fixture.scene_bytes_before)
    measured['scene_bytes_before'] = fixture.scene_bytes_before
    measured['scene_bytes_after'] = scene_bytes_after
    checks.append(
        '키보드 흐름(Ctrl+8→Tab/Enter→확인 Esc 취소→Tab/Enter 정리 실행): '
        '제외·고아 캐시·장면 색인 회수, 파일 없음·보관·임시·사용자 파일·원본·기록 보존'
    )


def check_part_flow() -> None:
    empty_core = make_core('empty')
    empty_window = make_window(empty_core)
    try:
        open_storage_tab(empty_window)
        summary_text = js(empty_window, f"document.querySelector({json.dumps(SUMMARY_CARD)})?.textContent ?? ''")
        assert '정리할 캐시나 장면 색인이 없습니다' in summary_text, summary_text
        assert js(empty_window, f"document.querySelector({json.dumps(CLEAN_BUTTON)})?.disabled === true")
        scroll_storage(empty_window, 0)
        capture(empty_window, 'storage-empty')
        assert_layout(empty_window, 'storage-empty')
        checks.append('0개 빈 상태: 안내 문구 표시, 정리 버튼 비활성, 레이아웃 정상')
    finally:
        close_session(empty_window, empty_core)

    core, fixture = seed_cleanup_fixture('flow')
    window = make_window(core)
    try:
        run_keyboard_cleanup_flow(
            window,
            core,
            offscreen=True,
            capture_fn=lambda name: capture(window, name),
        )

        thumbs_dir = core.database.parent / 'thumbnails'
        extra_orphan = thumbs_dir / ('b' * 64 + '.640.jpg')
        extra_orphan.write_bytes(b'\xff\xd8\xff\xe0' + b'X' * 2048)
        click_selector(window, REFRESH_BUTTON)
        wait_storage_idle(window, require_loaded=True)
        wait_until(
            lambda: js(window, f"document.querySelector({json.dumps(CLEAN_BUTTON)})?.disabled === false"),
            '진행 중 검사 준비(정리 버튼 활성)',
        )

        entered, release = threading.Event(), threading.Event()
        real_clean = core.clean_storage

        def slow_clean(categories):
            entered.set()
            if not release.wait(15):
                raise TimeoutError('정리 진행 중 barrier 시간 초과')
            return real_clean(categories)

        with patch.object(core, 'clean_storage', side_effect=slow_clean):
            try:
                click_selector(window, CLEAN_BUTTON)
                wait_until(
                    lambda: js(window, f"!!document.querySelector({json.dumps(DIALOG)})"),
                    '진행 중 확인 대화상자',
                )
                click_button_text(window, '정리 실행', inside=DIALOG)
                wait_until(entered.is_set, '정리 작업 진입')
                wait_until(
                    lambda: '선택한 항목을 정리하는 중…'
                    in js(window, f"document.querySelector({json.dumps(SECTION)})?.textContent ?? ''"),
                    '진행 중 안내 문구',
                )
                assert js(window, f"document.querySelector({json.dumps(CLEAN_BUTTON)})?.disabled === true")
                assert js(window, f"document.querySelector({json.dumps(REFRESH_BUTTON)})?.disabled === true")
                assert js(window, "document.getElementById('storage-category-excluded')?.disabled === true")
                scroll_storage(window, 0)
                capture(window, 'storage-progress')
                assert_layout(window, 'storage-progress')
                checks.append('진행 중 상태: 진행 안내 표시, 정리·새로고침·체크박스 비활성, 레이아웃 정상')
            finally:
                release.set()
                wait_storage_idle(window, require_loaded=True)

        _check_selection_survives_delayed_refresh(window, core)
        _check_tab_return_refreshes_preserving_selection_and_result(window, core)
    finally:
        close_session(window, core)


def _check_tab_return_refreshes_preserving_selection_and_result(window: MainWindow, core: AppCore) -> None:
    before_state = storage_state(window)
    assert before_state['lastResult'] is not None
    before_orphan = next(c for c in before_state['categories'] if c['category'] == 'orphan')['thumbnails']['count']

    window.navigate_web_tab('library')
    wait_until(lambda: window.web_host.active_tab == 'library', '라이브러리 탭 이동')
    settle(120)

    thumbs_dir = core.database.parent / 'thumbnails'
    new_orphan = thumbs_dir / ('c' * 64 + '.640.jpg')
    new_orphan.write_bytes(b'\xff\xd8\xff\xe0' + b'R' * 2048)

    summary_calls = 0
    real_summary = core.storage_cleanup_summary

    def counted_summary():
        nonlocal summary_calls
        summary_calls += 1
        return real_summary()

    with patch.object(core, 'storage_cleanup_summary', side_effect=counted_summary):
        window.navigate_web_tab('settings')
        wait_until(
            lambda: window.web_host.active_tab == 'settings'
            and summary_calls >= 1
            and not storage_state(window)['busy'],
            '설정 탭 복귀 자동 재집계',
        )
        settle(150)
        assert summary_calls == 1, summary_calls
        for _ in range(5):
            window.web_host.controllers['settings'].refresh()
        assert summary_calls == 1, f'1초 타이머가 디스크를 훑어서는 안 됨: {summary_calls}'

    after_state = storage_state(window)
    after_orphan = next(c for c in after_state['categories'] if c['category'] == 'orphan')['thumbnails']['count']
    assert after_orphan == before_orphan + 1, (before_orphan, after_orphan)
    assert after_state['lastResult'] == before_state['lastResult']
    assert js(window, f"!!document.querySelector({json.dumps(RESULT_CARD)})")
    assert js(window, "document.getElementById('storage-category-missing')?.getAttribute('aria-checked')") == 'true'
    assert js(window, "document.getElementById('storage-category-orphan')?.getAttribute('aria-checked')") == 'false'
    assert js(window, "document.getElementById('storage-category-excluded')?.getAttribute('aria-checked')") == 'true'
    assert_layout(window, 'storage-tab-return')
    checks.append('설정 탭 복귀 자동 재집계: 새 항목 반영, 체크박스 선택·마지막 정리 결과 유지, 1초 타이머 미호출, 카드 간격 정상')


def _check_selection_survives_delayed_refresh(window: MainWindow, core: AppCore) -> None:
    before_gen = storage_state(window)['generation']
    refresh_entered, refresh_release = threading.Event(), threading.Event()
    real_summary = core.storage_cleanup_summary

    def slow_summary():
        refresh_entered.set()
        if not refresh_release.wait(15):
            raise TimeoutError('새로고침 지연 barrier 시간 초과')
        return real_summary()

    with patch.object(core, 'storage_cleanup_summary', side_effect=slow_summary):
        try:
            scroll_storage(window, 0)
            click_selector(window, REFRESH_BUTTON)
            wait_until(refresh_entered.is_set, '새로고침 작업 진입')
            click_selector(window, '#storage-category-missing')
            click_selector(window, '#storage-category-orphan')
            wait_until(
                lambda: js(window, "document.getElementById('storage-category-missing')?.getAttribute('aria-checked')") == 'true'
                and js(window, "document.getElementById('storage-category-orphan')?.getAttribute('aria-checked')") == 'false',
                '지연 새로고침 중 사용자 체크박스 변경 반영',
            )
        finally:
            refresh_release.set()
            wait_until(
                lambda: (not storage_state(window)['busy'])
                and storage_state(window)['generation'] > before_gen,
                '지연된 새로고침 완료',
            )
    settle(150)
    assert js(window, "document.getElementById('storage-category-missing')?.getAttribute('aria-checked')") == 'true'
    assert js(window, "document.getElementById('storage-category-orphan')?.getAttribute('aria-checked')") == 'false'
    assert js(window, "document.getElementById('storage-category-excluded')?.getAttribute('aria-checked')") == 'true'
    checks.append('늦은 새로고침 응답: 진행 중 바꾼 사용자 체크박스 선택(missing 켜짐·orphan 꺼짐) 유지')


def check_part_locks_errors() -> None:
    core, _ = seed_cleanup_fixture('locks-errors')
    window = make_window(core)
    settings = window.web_host.controllers['settings']
    bridge = settings.bridge
    try:
        open_storage_tab(window)
        wait_until(
            lambda: js(window, f"document.querySelector({json.dumps(CLEAN_BUTTON)})?.disabled === false"),
            '잠금 검사 전 정리 버튼 활성',
        )

        def assert_locked(keyword: str, screenshot_name: str) -> None:
            wait_until(
                lambda: keyword in storage_state(window)['lockReason']
                and '작업 진행 중 잠금'
                in js(window, f"document.querySelector({json.dumps(SUMMARY_CARD)})?.textContent ?? ''")
                and keyword
                in js(window, f"document.querySelector({json.dumps(SECTION)})?.textContent ?? ''")
                and js(window, f"document.querySelector({json.dumps(CLEAN_BUTTON)})?.disabled === true"),
                f'잠금 반영({keyword})',
            )
            scroll_storage(window, 0)
            capture(window, screenshot_name)
            assert_layout(window, screenshot_name)

        def assert_unlocked(label: str) -> None:
            wait_until(
                lambda: storage_state(window)['lockReason'] == ''
                and '작업 진행 중 잠금'
                not in js(window, f"document.querySelector({json.dumps(SUMMARY_CARD)})?.textContent ?? ''")
                and js(window, f"document.querySelector({json.dumps(CLEAN_BUTTON)})?.disabled === false"),
                f'실시간 잠금 해제({label})',
            )

        scan_entered, scan_release = threading.Event(), threading.Event()

        def slow_scan():
            scan_entered.set()
            if not scan_release.wait(15):
                raise TimeoutError('폴더 검사 barrier 시간 초과')
            return ScanResult(0, ())

        try:
            window.library_page.scan(operation=slow_scan)
            wait_until(scan_entered.is_set, '폴더 검사 진입')
            assert_locked('폴더 검사', 'storage-lock-scan')
        finally:
            scan_release.set()
            wait_until(lambda: window.library_page.worker is None, '폴더 검사 종료')
        assert_unlocked('폴더 검사')

        dup_entered, dup_release = threading.Event(), threading.Event()

        def slow_dup():
            dup_entered.set()
            if not dup_release.wait(15):
                raise TimeoutError('중복 정리 barrier 시간 초과')
            return None

        try:
            window.library_page.cleaning = True
            window.library_page.start_worker(slow_dup, lambda _: None, lambda _: None)
            window.library_page.worker.start()
            wait_until(dup_entered.is_set, '중복 정리 진입')
            assert_locked('중복 정리', 'storage-lock-duplicates')
        finally:
            dup_release.set()
            wait_until(lambda: window.library_page.worker is None, '중복 정리 종료')
        assert_unlocked('중복 정리')

        with patch.object(core._scenes, 'is_busy', return_value=True):
            settings.storage.sync_lock_reason()
            assert_locked('장면 색인', 'storage-lock-scenes')
        settings.storage.sync_lock_reason()
        assert_unlocked('장면 색인')

        backup_entered, backup_release = threading.Event(), threading.Event()
        real_create_backup = core.create_backup
        backup_archive = workspace / 'locks-errors' / 'lock-test.zip'

        def slow_backup(*b_args, **b_kwargs):
            backup_entered.set()
            if not backup_release.wait(15):
                raise TimeoutError('백업 barrier 시간 초과')
            return real_create_backup(*b_args, **b_kwargs)

        with (
            patch.object(core, 'create_backup', side_effect=slow_backup),
            patch.object(QFileDialog, 'getSaveFileName', return_value=(str(backup_archive), '')),
        ):
            try:
                bridge.backupAction('create', '', False)
                wait_until(backup_entered.is_set, '백업 진입')
                assert_locked('백업', 'storage-lock-backup')
            finally:
                backup_release.set()
                wait_until(lambda: not json.loads(bridge.backupSnapshot())['busy'], '백업 종료')
        assert_unlocked('백업')
        checks.append('잠금 이유 4종(폴더 검사·중복 정리·장면 색인·백업) 배지·경고·비활성 및 수동 새로고침 없는 실시간 해제')

        partial_result = StorageCleanupResult(
            categories=frozenset({StorageCleanupCategory.EXCLUDED, StorageCleanupCategory.ORPHAN}),
            reclaimed_bytes=1_572_864,
            scene_index=StorageKindResult(cleaned=2, skipped=1, failed=0, reclaimed_bytes=1_048_576),
            thumbnails=StorageKindResult(cleaned=3, skipped=1, failed=2, reclaimed_bytes=262_144),
            previews=StorageKindResult(cleaned=1, skipped=0, failed=1, reclaimed_bytes=262_144),
            compaction_warning='장면 색인 정리는 마쳤지만 데이터베이스 압축(VACUUM)에 실패했습니다: 디스크 공간 부족',
        )
        with patch.object(core, 'clean_storage', return_value=partial_result):
            click_selector(window, CLEAN_BUTTON)
            wait_until(lambda: js(window, f"!!document.querySelector({json.dumps(DIALOG)})"), '부분 실패 확인 대화상자')
            click_button_text(window, '정리 실행', inside=DIALOG)
            wait_until(
                lambda: (not storage_state(window)['busy'])
                and storage_state(window)['lastResult'] is not None
                and js(window, f"!!document.querySelector({json.dumps(RESULT_CARD)})"),
                '부분 실패 정리 완료',
            )
        settle(200)
        result_text = js(window, f"document.querySelector({json.dumps(RESULT_CARD)})?.textContent ?? ''")
        assert '건너뜀 1건' in result_text and '실패 2건' in result_text and '실패 1건' in result_text, result_text
        assert '데이터베이스 압축(VACUUM)에 실패했습니다' in result_text, result_text
        badge_class = js(
            window,
            f"document.querySelector({json.dumps(RESULT_CARD)} + ' [data-slot=status-badge]')?.className ?? ''",
        )
        assert 'bg-status-warning' in badge_class, badge_class
        scroll_storage(window, 100000)
        capture(window, 'storage-done-partial')
        assert_layout(window, 'storage-done-partial')
        checks.append('완료(실패·건너뜀·압축 경고): 경고 배지·건너뜀/실패 수치·압축 경고 표시, 레이아웃 정상')

        scroll_storage(window, 0)
        with patch.object(core, 'storage_cleanup_summary', side_effect=OSError('디스크 읽기 오류')):
            click_selector(window, REFRESH_BUTTON)
            wait_until(
                lambda: (not storage_state(window)['busy'])
                and '디스크 읽기 오류' in storage_state(window)['error']
                and js(window, f"!!document.querySelector({json.dumps(SECTION)} + ' [role=alert]')"),
                '집계 실패 오류 표시',
            )
        alert_text = js(window, f"document.querySelector({json.dumps(SECTION)} + ' [role=alert]')?.textContent ?? ''")
        assert '디스크 읽기 오류' in alert_text, alert_text
        assert js(window, f"document.querySelector({json.dumps(REFRESH_BUTTON)})?.disabled === false")
        assert js(window, "document.getElementById('storage-category-excluded')?.disabled === false")
        scroll_storage(window, 0)
        capture(window, 'storage-refresh-error')
        assert_layout(window, 'storage-refresh-error')

        click_selector(window, REFRESH_BUTTON)
        wait_until(
            lambda: (not storage_state(window)['busy']) and storage_state(window)['error'] == '',
            '집계 실패 후 재시도 복구',
        )
        checks.append('집계 실패: 오류 안내 표시, 조작 재활성 및 재시도 복구, 레이아웃 정상')
    finally:
        close_session(window, core)


def check_part_many() -> None:
    bench_core = make_core('many-5000')
    try:
        thumbs_dir = bench_core.database.parent / 'thumbnails'
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        now_iso = '2026-12-31T12:00:00+00:00'
        video_rows = []
        location_rows = []
        for idx in range(5000):
            digest = f'{idx:064x}'
            fp = f'v1:1024:{digest}'
            thumb = f'{digest}.640.jpg'
            excluded = 1 if idx < 2000 else 0
            video_rows.append((idx + 1, fp, f'영상 {idx + 1}', 120.0, 'mp4', thumb, now_iso, excluded, 1920, 1080, 1))
            if idx >= 3000:
                location_rows.append((str(workspace / 'many-5000' / f'v{idx}.mp4'), idx + 1, 1024, 1700000000000000000))
        with closing(sqlite3.connect(bench_core.database)) as db:
            with db:
                db.executemany(
                    'INSERT INTO videos (id, fingerprint, title, duration, format, thumbnail, registered_at, excluded, width, height, resolution_checked) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    video_rows,
                )
                db.executemany(
                    'INSERT INTO locations (path, video_id, size, mtime_ns) VALUES (?, ?, ?, ?)',
                    location_rows,
                )
        for idx in range(30):
            (thumbs_dir / f'{(900000 + idx):064x}.640.jpg').write_bytes(b'O' * 256)

        started = time.perf_counter()
        real_summary = bench_core.storage_cleanup_summary()
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
        assert real_summary.by_category(StorageCleanupCategory.EXCLUDED).target_count == 2000
        assert real_summary.by_category(StorageCleanupCategory.MISSING).target_count == 1000
        assert real_summary.by_category(StorageCleanupCategory.ORPHAN).thumbnails.count == 30
        measured['summary_5000_videos_ms'] = elapsed_ms
        checks.append(f'실제 DB 5,000편(제외 2,000·파일 없음 1,000·보관 2,000 + 고아 30) 집계: {elapsed_ms} ms')
    finally:
        bench_core.close()

    ui_core = make_core('many-ui')
    large_summary = StorageCleanupSummary(
        categories=(
            StorageCategorySummary(
                category=StorageCleanupCategory.EXCLUDED,
                target_count=5420,
                scene_index=StorageKindSummary(count=4810, bytes=12_845_000_000),
                thumbnails=StorageKindSummary(count=5420, bytes=1_420_500_000),
                previews=StorageKindSummary(count=3980, bytes=3_890_250_000),
            ),
            StorageCategorySummary(
                category=StorageCleanupCategory.ORPHAN,
                target_count=12345,
                scene_index=StorageKindSummary(count=1245, bytes=2_150_400_000),
                thumbnails=StorageKindSummary(count=8765, bytes=680_120_000),
                previews=StorageKindSummary(count=2335, bytes=1_290_880_000),
            ),
            StorageCategorySummary(
                category=StorageCleanupCategory.MISSING,
                target_count=2345,
                scene_index=StorageKindSummary(count=1890, bytes=4_567_890_000),
                thumbnails=StorageKindSummary(count=2345, bytes=512_340_000),
                previews=StorageKindSummary(count=1620, bytes=1_987_650_000),
            ),
        ),
        blocked_reason='',
    )
    window = make_window(ui_core)
    try:
        with patch.object(ui_core, 'storage_cleanup_summary', return_value=large_summary):
            open_storage_tab(window)
            section_text = js(window, f"document.querySelector({json.dumps(SECTION)})?.textContent ?? ''")
            assert '5,420편' in section_text, section_text
            assert '12,345개' in section_text, section_text
            assert '2,345편' in section_text, section_text
            assert 'GB' in section_text, section_text

            scroll_storage(window, 0)
            capture(window, 'storage-many')
            assert_layout(window, 'storage-many')

            scroll_storage(window, 100000)
            capture(window, 'storage-many-bottom')
            assert_layout(window, 'storage-many-bottom')
            checks.append('5,000+ 규모·수십 GB 긴 숫자: 상단·하단 가로 넘침 없음, 모든 카드·조작 뷰포트 안')
    finally:
        close_session(window, ui_core)


def check_verify() -> None:
    core, _ = seed_cleanup_fixture('verify')
    window = make_window(core)
    try:
        run_keyboard_cleanup_flow(window, core, offscreen=False, capture_fn=None)
    finally:
        close_session(window, core)


def main() -> int:
    try:
        if args.verify:
            check_verify()
            result = {
                'mode': 'verify',
                'ok': True,
                'passed': len(checks),
                'checks': checks,
                'measured': measured,
            }
            print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
            return 0

        part_handlers = {
            'flow': check_part_flow,
            'locks-errors': check_part_locks_errors,
            'many': check_part_many,
        }
        part_handlers[args.part]()
        result = {
            'mode': f'offscreen {args.part}',
            'part': args.part,
            'ok': True,
            'passed': len(checks),
            'checks': checks,
            'layouts': layouts,
            'measured': measured,
        }
        (args.output / f'offscreen-{args.part}-results.json').write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        print(json.dumps({'part': args.part, 'passed': len(checks), 'checks': checks, 'measured': measured}, ensure_ascii=False), flush=True)
        return 0
    finally:
        for window, core in list(_open_sessions):
            close_session(window, core)
        _temp_dir.cleanup()


if __name__ == '__main__':
    sys.exit(main())

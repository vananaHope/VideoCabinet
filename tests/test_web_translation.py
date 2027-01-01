"""실제 WebEngine에서 번역 편집·취소와 키보드를 확인한다."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('QTWEBENGINE_CHROMIUM_FLAGS', '--disable-gpu')

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtTest import QTest

from test_translation_connection import connected, save  # noqa: F401
from test_web_library_page import window_factory as base_window_factory  # noqa: F401
from test_web_dialogs import within, wait_for, state
from web_input_wait import wait_web_input


@pytest.fixture
def window_factory(base_window_factory):
    def create():
        window = base_window_factory()
        window.activateWindow()
        window.web_host.view.setFocus()
        wait_for(lambda: window.web_host._loaded_notified)
        # 초기 라이브러리 focus 신호의 두 프레임 적용까지 끝낸 뒤 모달을 연다.
        js(window, 'window.translationTestReady = false; requestAnimationFrame(() => requestAnimationFrame(() => {window.translationTestReady = true}))')
        wait_for(lambda: js(window, 'window.translationTestReady'))
        return window
    return create


@pytest.fixture
def core(connected):
    return connected[0]


def js(window, source):
    result = []
    window.web_host.engine_page.runJavaScript(source, result.append)
    wait_for(lambda: bool(result))
    return result[0]


def loaded(window):
    window.subtitles.timer.stop()
    window.translations.timer.stop()
    wait_for(lambda: js(window, '!!document.querySelector("[data-translation-form]")'))
    wait_for(lambda: js(window, 'document.activeElement.getAttribute("aria-label")') == '번역 방식')


def rendered(window):
    # 입력/React 갱신이 두 프레임을 통과했는지 확인한다. 고정 시간에 기대지 않는다.
    js(window, 'window.translationRendered = false; requestAnimationFrame(() => requestAnimationFrame(() => {window.translationRendered = true}))')
    wait_for(lambda: js(window, 'window.translationRendered'))


def click(window, text):
    assert js(window, f"""(() => {{ const e = Array.from(document.querySelectorAll('[role=dialog] button')).find(e => e.textContent === {json.dumps(text)});
        if (!e || e.disabled) return false; e.click(); return true; }})()""")
    rendered(window)


def input_text(window, label, value):
    js(window, f"""(() => {{ const e = document.querySelector('[aria-label={json.dumps(label)}]');
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(e, {json.dumps(value)});
        e.dispatchEvent(new Event('input', {{bubbles:true}})); e.focus(); }})()""")
    rendered(window)


def open_choice(window, label):
    js(window, f"""(() => {{ const e = document.querySelector('[aria-label={json.dumps(label)}]');
        e.focus(); e.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}})); }})()""")
    wait_for(lambda: js(window, '!!document.querySelector("[data-slot=select-content]")'))


def choose(window, label, value):
    # Radix Select는 목록을 연 뒤 바깥 값(data-value)이 같은 항목을 눌러 고른다.
    open_choice(window, label)
    js(window, f"document.querySelector('[data-slot=select-item][data-value={json.dumps(value)}]').click()")
    wait_for(lambda: js(window, '!document.querySelector("[data-slot=select-content]")'))
    rendered(window)


def choice_options(window, label):
    open_choice(window, label)
    text = js(window, 'document.querySelector("[data-slot=select-content]").textContent')
    js(window, "document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
    wait_for(lambda: js(window, '!document.querySelector("[data-slot=select-content]")'))
    return text


def capture(window, name):
    if output := os.environ.get('MVM_TRANSLATION_SCREEN_DIR'):
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        rendered(window)
        pixmap = window.grab()
        assert (pixmap.width(), pixmap.height()) == (1100, 720)
        assert pixmap.save(str(directory / (name + '.png')))


@pytest.mark.parametrize('provider,long_model', [
    ('codex', False), ('claude', False), ('antigravity', False), ('antigravity', True), ('codex', True),
])
def test_real_translation_layout_and_keyboard(window_factory, connected, provider, long_model):
    core = connected[0]
    model = 'extremely-long-custom-model-' * 12 if long_model else None
    save(core, provider, model=model)
    has_efforts = provider != 'antigravity' or long_model
    window = window_factory()
    # 공통 글꼴은 창을 만들 때 등록한다. Windows에서는 대체 글꼴도 읽어 둔다.
    if os.name == 'nt':
        for name in ('malgun.ttf', 'malgunbd.ttf'):
            QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR']) / 'Fonts' / name))
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        assert js(window, 'document.activeElement.getAttribute("aria-label")') == '번역 방식'
        assert js(window, 'document.querySelector("[data-dialog-frame]").scrollWidth <= document.querySelector("[data-dialog-frame]").clientWidth')
        assert js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")') == has_efforts
        if provider == 'antigravity':
            assert 'Google Antigravity 서버' in js(window, 'document.querySelector("[role=dialog]").textContent')
        if long_model:
            assert js(window, 'document.querySelector("[aria-label=\'모델 직접 입력\']").value') == model
        geometry = json.loads(js(window, """JSON.stringify((() => {
            const footer = document.querySelector('[role=dialog] footer').getBoundingClientRect();
            const last = document.querySelector('[data-dialog-body]').getBoundingClientRect();
            return {bottom: footer.bottom, top: footer.top, fields: last.bottom, height: innerHeight};
        })())"""))
        assert geometry['bottom'] <= geometry['height'] and geometry['fields'] <= geometry['top'], geometry
        # 기본값 버튼은 모든 방식에서 모델 묶음 머리 행에 있어 따로 한 줄을 차지하지 않는다(#135).
        reset = json.loads(js(window, f"""JSON.stringify((() => {{
            const button = [...document.querySelectorAll('[role=dialog] button')].find(e => e.textContent === {json.dumps(RESET)}).getBoundingClientRect();
            const select = document.querySelector('[aria-label="모델 목록"]').getBoundingClientRect();
            const last = document.querySelector('[aria-label="{'추론 강도' if has_efforts else '모델 직접 입력'}"]').getBoundingClientRect();
            const grid = document.querySelector('[aria-label="모델 목록"]').closest('.grid').getBoundingClientRect();
            return {{button: button.bottom, select: select.top, last: last.bottom, grid: grid.bottom}};
        }})())"""))
        assert reset['button'] <= reset['select'] and reset['grid'] - reset['last'] < 1, reset
        capture(window, f'{provider}-long-{long_model}')
        view = window.web_host.view.focusProxy() or window.web_host.view
        # 번역 방식과 모델 사이에는 CLI 설치·로그인 단추가 있고, 개수는 그 PC의 CLI 상태에 따라 다르다.
        focused = '(e => e.getAttribute("aria-label") || (e.closest("[data-cli]") ? "CLI " + e.textContent : e.tagName))(document.activeElement)'
        for _ in range(10):
            before = js(window, focused)
            QTest.keyClick(view, Qt.Key.Key_Tab)
            wait_for(lambda: js(window, focused) != before)
            if not js(window, focused).startswith('CLI '):
                break
        assert before.startswith('CLI ') and js(window, focused) == '모델 목록'
        QTest.keyClick(view, Qt.Key.Key_Tab)
        wait_for(lambda: js(window, 'document.activeElement.getAttribute("aria-label")') == '모델 직접 입력')
        assert js(window, 'document.activeElement.getAttribute("aria-label")') == '모델 직접 입력'
        for keycode in range(Qt.Key.Key_1, Qt.Key.Key_8 + 1):
            QTest.keyClick(view, Qt.Key(keycode), Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(view, Qt.Key.Key_S, Qt.KeyboardModifier.AltModifier)
        QTest.keyClick(view, Qt.Key.Key_F1)
        assert dialogs.active and window.web_host.active_tab == 'library'
        # 합성 IME 조합 중 Esc는 닫지 않고, 조합 종료 뒤 Esc는 초안을 버린다.
        js(window, "document.activeElement.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}))")
        wait_web_input(
            window,
            lambda: QTest.keyClick(view, Qt.Key.Key_Escape),
            inside='[role=dialog]',
            expected=({'type': 'keydown', 'key': 'Escape'},),
        )
        assert dialogs.active
        js(window, "document.activeElement.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}))")
        rendered(window)
        QTest.keyClick(view, Qt.Key.Key_Escape)
        wait_for(lambda: not dialogs.active)
    within(window.translations.settings, dialogs, check)


RESET = '모델·강도 기본값'


@pytest.mark.parametrize('provider,changed,default', [
    ('codex', 'my-codex', 'gpt-5.6-terra'),
    ('antigravity', 'my-agy', 'gemini-4-neon-high'),
    ('claude', 'custom-model', 'claude-sonnet-5-5'),
])
def test_reset_button_restores_provider_default_model_and_effort(window_factory, connected, provider, changed, default):
    window = window_factory()
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        choose(window, '번역 방식', provider)
        input_text(window, '모델 직접 입력', changed)
        choose(window, '추론 강도', 'max')
        assert js(window, 'document.querySelector("[aria-label=\'모델 직접 입력\']").value') == changed
        click(window, RESET)
        assert js(window, 'document.querySelector("[aria-label=\'모델 직접 입력\']").value') == default
        assert js(window, 'document.querySelector("[aria-label=\'모델 목록\']").dataset.value') == default
        if provider == 'antigravity':
            assert not js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
        else:
            assert js(window, 'document.querySelector("[aria-label=\'추론 강도\']").dataset.value') == ''
        click(window, '취소')
    within(window.translations.settings, dialogs, check)


def test_antigravity_cli_default_enables_effort_and_preset_resets_it(window_factory, connected):
    core = connected[0]
    window = window_factory()
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        # codex는 -high 접미사 직접 입력에서도 추론 강도를 유지한다.
        input_text(window, '모델 직접 입력', 'x-high')
        assert js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
        choose(window, '번역 방식', 'antigravity')
        assert not js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
        choose(window, '모델 목록', '')
        assert js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
        choose(window, '추론 강도', 'low')
        # 직접 입력 도중 접미사를 지나쳐도(gemini-low → gemini-low-latency) 고른 강도를 보존한다.
        input_text(window, '모델 직접 입력', 'gemini-low')
        assert not js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
        input_text(window, '모델 직접 입력', 'gemini-low-latency')
        assert js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
        assert js(window, 'document.querySelector("[aria-label=\'추론 강도\']").dataset.value') == 'low'
        # 모델 목록에서 접미사 모델을 고르면 즉시 강도를 되돌리고 안내한다.
        choose(window, '모델 목록', 'gemini-4-neon-high')
        assert not js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
        assert '지원하지 않는 추론 강도를 기본으로 되돌렸습니다.' in js(window, 'document.querySelector("[role=dialog]").textContent')
        # 다시 강도를 고른 뒤 접미사 직접 입력 모델로 저장하면 저장 시 강도가 비워진다.
        choose(window, '모델 목록', '')
        choose(window, '추론 강도', 'low')
        input_text(window, '모델 직접 입력', 'gemini-3.8-flash-High')
        assert not js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
        click(window, '확인')
    within(window.translations.settings, dialogs, check)
    assert core.translation_cli == 'antigravity'
    selected = next(s for s in core.translation_settings()['selections'] if s['provider'] == 'antigravity')
    assert selected == {'provider': 'antigravity', 'model': 'gemini-3.8-flash-High', 'effort': ''}


@pytest.mark.parametrize('stored_model', [None, 17, ['x'], True, False])
def test_non_string_stored_antigravity_model_renders_and_saves_without_crash(window_factory, connected, stored_model):
    core = connected[0]
    core.settings.set('translation.model.antigravity', stored_model)
    core.settings.set('translation.effort.antigravity', 123)
    window = window_factory()
    console_errors = []
    original_console = window.web_host.engine_page.javaScriptConsoleMessage
    def capture_console(level, message, line, source_id):
        if int(level.value) >= 2:
            console_errors.append(message)
        return original_console(level, message, line, source_id)
    window.web_host.engine_page.javaScriptConsoleMessage = capture_console
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        assert js(window, 'document.querySelector("#root").innerHTML.length > 0')
        choose(window, '번역 방식', 'antigravity')
        assert js(window, 'document.querySelector("[aria-label=\'모델 직접 입력\']").value') == 'gemini-4-neon-high'
        click(window, '확인')
    within(window.translations.settings, dialogs, check)
    assert not console_errors
    assert core.translation_cli == 'antigravity'
    selected = next(s for s in core.translation_settings()['selections'] if s['provider'] == 'antigravity')
    assert selected == {'provider': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': ''}


def test_real_editor_preserves_each_provider_and_discards_draft_on_cancel(window_factory, connected):
    core = connected[0]
    window = window_factory()
    dialogs = window.web_host.dialogs
    def cancel():
        loaded(window)
        input_text(window, '모델 직접 입력', 'my-codex')
        choose(window, '추론 강도', 'max')
        choose(window, '번역 방식', 'claude')
        input_text(window, '모델 직접 입력', 'my-claude')
        choose(window, '번역 방식', 'codex')
        assert js(window, 'document.querySelector("[aria-label=\'모델 직접 입력\']").value') == 'my-codex'
        assert js(window, 'document.querySelector("[aria-label=\'추론 강도\']").dataset.value') == 'max'
        click(window, '취소')
    within(window.translations.settings, dialogs, cancel)
    assert core.translation_settings()['selections'][0]['model'] == 'gpt-5.6-terra'
    def commit():
        loaded(window)
        input_text(window, '모델 직접 입력', 'saved-model')
        click(window, '확인')
    within(window.translations.settings, dialogs, commit)
    assert core.translation_settings()['selections'][0]['model'] == 'saved-model'


def test_saved_provider_is_shown_in_status_bar_and_settings(window_factory, connected):
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        assert [p['id'] for p in state(dialogs)['translation']['providers']] == [
            'codex', 'claude', 'antigravity', 'openai_compatible', 'gemma_local']
        choose(window, '번역 방식', 'claude')
        click(window, '확인')
    within(window.translations.settings, dialogs, check)
    assert 'Claude (CLI)' in window.statusBar().currentMessage()
    window.navigate_web_tab('settings')
    wait_for(lambda: js(window, '!!document.querySelector("[data-category=translation]")'))
    js(window, 'document.querySelector("[data-category=translation]").click()')
    wait_for(lambda: js(window, '!!document.querySelector("[aria-label=\'번역 설정\']")'))
    # 지금 설정은 정의 목록(항목: 값)으로 보인다.
    text = js(window, """[...document.querySelectorAll("[aria-label='번역 설정'] dl > div")]
      .map(row => `${row.children[0].textContent}: ${row.children[1].textContent}`).join('\\n')""")
    assert 'Claude (CLI)' in text and 'claude-sonnet-5-5' in text
    capture(window, 'settings-translation')


def test_high_effort_notice_stays_above_footer(window_factory):
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        choose(window, '추론 강도', 'max')
        assert '구독 사용량을 더 씁니다' in js(window, 'document.querySelector("[role=dialog]").textContent')
        geometry = json.loads(js(window, """JSON.stringify((() => {
            const d=document.querySelector('[role=dialog]'), f=d.querySelector('footer').getBoundingClientRect();
            return {footer:f.top, body:d.querySelector('[data-dialog-body]').getBoundingClientRect().bottom};
        })())"""))
        assert geometry['body'] <= geometry['footer'], geometry
        capture(window, 'high-effort-notice')
        click(window, '취소')
    within(window.translations.settings, dialogs, check)


def test_past_opencode_go_lines_show_no_provider_label_in_review(window_factory, connected):
    from test_translation import source, finish
    from my_video_manager.web_dialogs_entries import ReviewDialog
    core = connected[0]
    video = core.videos()[0]
    manual, past, checked, *rest = source(core, video.id).lines
    core.edit_transcript_line(video.id, checked.id, 'Edited line')
    finish(core)
    core.edit_translation_line(video.id, manual.id, '직접 고친 번역')
    with closing(sqlite3.connect(core.database)) as db, db:
        db.execute("UPDATE translation_line_providers SET provider='opencode_go' WHERE line_id IN (?, ?)", (past.id, checked.id))
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def check():
        wait_for(lambda: js(window, '!!document.querySelector("[role=dialog]")'))
        status = {row['id']: row['status'] for row in state(dialogs)['rows']}
        assert status == {manual.id: '직접 수정', past.id: '', checked.id: '원어 검수됨', **{line.id: 'Codex (CLI)' for line in rest}}
        text = js(window, 'document.querySelector("[role=dialog]").textContent')
        assert '1.000–2.000초Line 1' in text and '3.000–4.000초 · Codex (CLI)' in text
        capture(window, 'review-past-provider')
    within(lambda: ReviewDialog(core, video.id, window.review_jump, window.review_changed, window).exec(), dialogs, check)


def test_model_choice_keeps_cli_default_apart_from_sentinel_like_model(window_factory):
    # Select 내부 값이 직접 입력한 모델 이름과 겹치면 선택 표시가 둘이 되고 기본값으로 돌아가지 못한다(#120).
    window = window_factory()
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        choose(window, '번역 방식', 'codex')
        input_text(window, '모델 직접 입력', '__mvm-empty__')
        open_choice(window, '모델 목록')
        checked = json.loads(js(window, 'JSON.stringify([...document.querySelectorAll("[data-slot=select-item][data-state=checked]")].map(e => e.dataset.value))'))
        assert checked == ['__mvm-empty__']
        js(window, "document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
        wait_for(lambda: js(window, '!document.querySelector("[data-slot=select-content]")'))
        assert dialogs.active
        choose(window, '모델 목록', '')
        assert js(window, 'document.querySelector("[aria-label=\'모델 직접 입력\']").value') == ''
        assert js(window, 'document.querySelector("[aria-label=\'모델 목록\']").dataset.value') == ''
        click(window, '취소')
    within(window.translations.settings, dialogs, check)

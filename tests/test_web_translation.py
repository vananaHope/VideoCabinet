"""실제 WebEngine에서 번역 편집·취소·비동기 수명과 키보드를 확인한다."""
from datetime import timedelta
from dataclasses import replace
import json
import os
from pathlib import Path
import sys

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('QTWEBENGINE_CHROMIUM_FLAGS', '--disable-gpu')

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtTest import QTest

from test_translation_connection import connected, save
from test_web_library_page import window_factory as base_window_factory
from test_web_dialogs import within, wait_for, state, act

# 모든 테스트가 Windows 사용자 암호화(DPAPI)를 쓰는 키 저장소에 기댄다.
pytestmark = pytest.mark.usefixtures('portable_dpapi')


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


# 모델 정책은 공용 안내(role=note)다. 위계는 data-tone으로 확인한다.
POLICY = 'document.querySelector(\'[role=note][aria-label="모델 정책"]\')'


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


@pytest.mark.parametrize('provider,key,expired,long_model', [
    ('codex', False, False, False), ('claude', False, False, False),
    ('antigravity', False, False, False), ('antigravity', True, False, True),
    ('opencode_go', False, False, False), ('opencode_go', True, False, False),
    ('opencode_go', True, True, False), ('codex', True, False, True),
])
def test_real_translation_layout_and_keyboard(window_factory, connected, provider, key, expired, long_model):
    core, _, _, store, clock, _ = connected
    if key:
        store.save('screenshot-fake-key-1234')
    if expired:
        clock[0] += timedelta(days=20)
    model = 'extremely-long-custom-model-' * 12 if long_model else None
    save(core, provider, model=model)
    has_efforts = provider != 'opencode_go' and not (provider == 'antigravity' and not long_model)
    window = window_factory()
    for name in ('malgun.ttf', 'malgunbd.ttf'):
        QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR']) / 'Fonts' / name))
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        assert js(window, 'document.activeElement.getAttribute("aria-label")') == '번역 방식'
        assert js(window, 'document.querySelector("[data-dialog-frame]").scrollWidth <= document.querySelector("[data-dialog-frame]").clientWidth')
        assert js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")') == has_efforts
        # 이어받기는 구독 CLI 방식에만, 모델 목록 조회는 OpenCode Go에만 있다(#135).
        assert js(window, '!!document.querySelector("[data-translation-form] [role=checkbox]")') == (provider != 'opencode_go')
        assert ('모델 목록 조회' in js(window, 'document.querySelector("[aria-label=\'OpenCode Go 키\']").textContent')) == (provider == 'opencode_go')
        text = js(window, 'document.querySelector("[role=dialog]").textContent')
        if provider == 'opencode_go':
            assert '무보존 계약 만료: 2026. 10. 31.' in text and 'OpenCode 서버' in text
            assert ('주의:' in text) == expired
        elif provider == 'antigravity':
            assert 'Google Antigravity 서버' in text
        assert ('등록됨 (****1234)' in text) == key
        if expired:
            assert js(window, f'{POLICY}.dataset.tone') == 'warning'
            assert '무보존 계약 만료' in js(window, f'{POLICY}.textContent')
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
        capture(window, f'{provider}-key-{key}-expired-{expired}-long-{long_model}')
        view = window.web_host.view.focusProxy() or window.web_host.view
        QTest.keyClick(view, Qt.Key.Key_Tab)
        wait_for(lambda: js(window, 'document.activeElement.getAttribute("aria-label")') == '모델 목록')
        assert js(window, 'document.activeElement.getAttribute("aria-label")') == '모델 목록'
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
        QTest.keyClick(view, Qt.Key.Key_Escape)
        rendered(window)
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
    ('opencode_go', 'custom-model', 'deepseek-v4.1-flash'),
])
def test_reset_button_restores_provider_default_model_and_effort(window_factory, connected, provider, changed, default):
    window = window_factory()
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        choose(window, '번역 방식', provider)
        input_text(window, '모델 직접 입력', changed)
        if provider in ('codex', 'antigravity'):
            choose(window, '추론 강도', 'max')
        assert js(window, 'document.querySelector("[aria-label=\'모델 직접 입력\']").value') == changed
        click(window, RESET)
        assert js(window, 'document.querySelector("[aria-label=\'모델 직접 입력\']").value') == default
        assert js(window, 'document.querySelector("[aria-label=\'모델 목록\']").dataset.value') == default
        if provider == 'codex':
            assert js(window, 'document.querySelector("[aria-label=\'추론 강도\']").dataset.value') == ''
        elif provider == 'antigravity':
            assert not js(window, '!!document.querySelector("[aria-label=\'추론 강도\']")')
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


def test_real_editor_preserves_each_provider_and_discards_key_on_cancel(window_factory, connected):
    core, _, _, store, _, _ = connected
    store.save('existing-key-1234')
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
        input_text(window, 'OpenCode Go 키 입력', 'replacement-key-5678')
        click(window, '키 지우기')
        assert js(window, 'document.querySelector("[data-translation-form] [role=checkbox]").disabled')
        assert js(window, 'document.querySelector("[data-translation-form] [role=checkbox]").getAttribute("aria-checked")') == 'false'
        click(window, '취소')
    within(window.translations.settings, dialogs, cancel)
    assert store.read().reveal() == 'existing-key-1234'
    assert core.translation_settings()['selections'][0]['model'] == 'gpt-5.6-terra'
    def commit():
        loaded(window)
        input_text(window, '모델 직접 입력', 'saved-model')
        input_text(window, 'OpenCode Go 키 입력', 'replacement-key-5678')
        click(window, '확인')
    within(window.translations.settings, dialogs, commit)
    assert store.read().reveal() == 'replacement-key-5678'
    assert core.translation_settings()['selections'][0]['model'] == 'saved-model'


@pytest.mark.parametrize('action', ['check-key', 'load-models'])
def test_async_key_request_cancels_without_saving_or_stale_dialog_update(window_factory, connected, action):
    core, http, _, store, _, _ = connected
    window = window_factory()
    dialogs = window.web_host.dialogs
    http.delay = True
    def check():
        loaded(window)
        act(dialogs, action, key_action='replace', key='draft-secret-1234')
        wait_for(http.waiting.is_set)
        assert state(dialogs)['network_busy']
        assert store.read() is None
        click(window, '취소')
        wait_for(lambda: dialogs.translation_worker is None)
        assert store.read() is None
    within(window.translations.settings, dialogs, check)
    assert len(http.requests) == 1
    def reopened():
        loaded(window)
        assert not state(dialogs)['network_busy'] and not state(dialogs)['warning']
    within(window.translations.settings, dialogs, reopened)


def test_explicit_key_check_models_and_settings_status(window_factory, connected):
    core, http, _, store, _, _ = connected
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        assert not http.requests
        input_text(window, 'OpenCode Go 키 입력', 'draft-secret-1234')
        click(window, '키 확인')
        wait_for(lambda: dialogs.translation_worker is None)
        assert '키 확인 성공' in state(dialogs)['information']
        assert not state(dialogs)['warning']
        assert store.read() is None
        assert '키 확인 성공' in js(window, 'document.querySelector("[data-key-result]").textContent')
        choose(window, '번역 방식', 'opencode_go')
        click(window, '모델 목록 조회')
        wait_for(lambda: dialogs.translation_worker is None)
        assert 'custom-model' in choice_options(window, '모델 목록')
        assert dialogs.active
        click(window, '확인')
    within(window.translations.settings, dialogs, check)
    assert store.read().reveal() == 'draft-secret-1234'
    assert 'OpenCode Go (API)' in window.statusBar().currentMessage()
    assert 'opencode_go' not in window.statusBar().currentMessage()
    window.navigate_web_tab('settings')
    wait_for(lambda: js(window, '!!document.querySelector("[data-category=translation]")'))
    js(window, 'document.querySelector("[data-category=translation]").click()')
    wait_for(lambda: js(window, '!!document.querySelector("[aria-label=\'번역 설정\']")'))
    # 지금 설정은 정의 목록(항목: 값)으로 보인다.
    text = js(window, """[...document.querySelectorAll("[aria-label='번역 설정'] dl > div")]
      .map(row => `${row.children[0].textContent}: ${row.children[1].textContent}`).join('\\n')""")
    assert 'OpenCode Go (API)' in text and 'deepseek-v4.1-flash' in text
    assert 'OpenCode Go 키: 등록됨 (****1234)' in text and '이어서: 켬' in text
    capture(window, 'settings-translation')


def test_training_policy_warning_comes_from_bridge_data(window_factory, connected, monkeypatch):
    from my_video_manager import translation_options
    core = connected[0]
    go = translation_options.PROVIDERS[-1]
    choice = go.models[0]
    training = replace(choice, policy=replace(choice.policy, training=True))
    monkeypatch.setattr(translation_options, 'PROVIDERS', (*translation_options.PROVIDERS[:-1], replace(go, models=(training,))))
    core.set_translation_cli('opencode_go')
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        text = js(window, f'{POLICY}.textContent')
        assert '학습 사용 ·' in text and '주의:' in text
        assert '학습 사용 주의' in text
        assert js(window, f'{POLICY}.dataset.tone') == 'warning'
        capture(window, 'opencode-policy-training-fixture')
    within(window.translations.settings, dialogs, check)


def test_high_effort_and_key_feedback_scroll_above_footer(window_factory):
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        choose(window, '추론 강도', 'max')
        input_text(window, 'OpenCode Go 키 입력', 'draft-key-1234')
        click(window, '키 확인')
        wait_for(lambda: dialogs.translation_worker is None)
        assert '키 확인 성공' in state(dialogs)['information']
        assert not state(dialogs)['warning']
        geometry = json.loads(js(window, """JSON.stringify((() => {
            const d=document.querySelector('[role=dialog]'), f=d.querySelector('footer').getBoundingClientRect();
            const b=d.querySelector('[data-dialog-body]');
            return {footer:f.top, body:b.getBoundingClientRect().bottom, height:b.clientHeight, content:b.scrollHeight};
        })())"""))
        assert geometry['body'] <= geometry['footer'], geometry
        assert geometry['content'] > geometry['height'], geometry
        js(window, "document.querySelector('[data-dialog-body]').scrollTop = 9999")
        capture(window, 'high-effort-feedback')
        click(window, '취소')
    within(window.translations.settings, dialogs, check)


def test_fallback_notice_and_manual_label_in_real_window(window_factory, connected):
    from test_translation import source, finish
    from my_video_manager.translation import TranslationError
    from my_video_manager.web_dialogs_entries import ReviewDialog
    core, _, cli, store, _, _ = connected
    store.save('key')
    video = core.videos()[0]
    transcript = source(core, video.id)
    cli.error = TranslationError('usage_limit', 'quota')
    results = finish(core)
    line = transcript.lines[0]
    core.edit_translation_line(video.id, line.id, '직접 고친 번역')
    window = window_factory()
    window.resize(1100, 720)
    window.translations.completed(results[-1])
    assert '사용량 한도' in window.statusBar().currentMessage()
    assert 'OpenCode Go로 이어서 번역' in window.statusBar().currentMessage()
    dialogs = window.web_host.dialogs
    def check():
        wait_for(lambda: js(window, '!!document.querySelector("[role=dialog]")'))
        row = next(r for r in state(dialogs)['rows'] if r['id'] == line.id)
        assert '직접 수정' in row['status'] and 'OpenCode' not in row['status']
        capture(window, 'manual-review-fallback-notice')
    within(lambda: ReviewDialog(core, video.id, window.review_jump, window.review_changed, window).exec(), dialogs, check)
    window.navigate_web_tab('queue')
    wait_for(lambda: '사용량 한도' in js(window, 'document.body.textContent'))
    assert '사용량 한도' in js(window, 'document.body.textContent')
    capture(window, 'queue-fallback-notice')


def test_key_failure_diagnostic_is_rendered(window_factory, connected, tmp_path, monkeypatch):
    core, http, _, _, _, _ = connected
    http.status = 402
    window = window_factory()
    window.resize(1100, 720)
    for name in ('malgun.ttf', 'malgunbd.ttf'):
        QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR']) / 'Fonts' / name))
    dialogs = window.web_host.dialogs
    def check():
        loaded(window)
        input_text(window, 'OpenCode Go 키 입력', 'fake-key-for-check')
        click(window, '키 확인')
        wait_for(lambda: dialogs.translation_worker is None)
        rendered(window)
        warning = state(dialogs)['warning']
        assert 'HTTP 402: quota_exceeded' in warning and '구독 또는 결제' in warning
        assert warning in js(window, 'document.querySelector("[role=dialog]").textContent')
        if output := os.environ.get('MVM_KEY_FAILURE_SCREEN_DIR'):
            monkeypatch.setenv('MVM_TRANSLATION_SCREEN_DIR', output)
            js(window, "document.querySelector('[data-key-result]').scrollIntoView({block:'center',behavior:'instant'})")
            QTest.qWait(500)
            capture(window, 'key-check-failure')
        click(window, '취소')
    within(window.translations.settings, dialogs, check)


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


def key_result(window):
    rendered(window)
    return json.loads(js(window, """JSON.stringify((() => {
        const slot = document.querySelector('[data-key-result]');
        const outside = [...document.querySelectorAll('[role=dialog] [data-slot=notice]')].filter(e => !slot || !slot.contains(e));
        return {tones: slot ? [...slot.querySelectorAll('[data-slot=notice]')].map(e => e.dataset.tone) : [], text: slot ? slot.textContent : '',
                outside: outside.map(e => e.textContent).join('|')};
    })())"""))


def test_key_check_states_share_one_slot(window_factory, connected):
    # 확인 중·성공·실패가 키 입력 아래 같은 자리에서 위계로 구분되고, 대화상자 아래쪽 안내로 새지 않는다(#135).
    core, http, _, _, _, _ = connected
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs
    def scroll():
        js(window, "document.querySelector('[data-key-result]').scrollIntoView({block:'center',behavior:'instant'})")
        QTest.qWait(300)
    def pending():
        loaded(window)
        assert key_result(window)['tones'] == []
        http.delay = True
        input_text(window, 'OpenCode Go 키 입력', 'draft-key-1234')
        click(window, '키 확인')
        wait_for(http.waiting.is_set)
        wait_for(lambda: key_result(window)['tones'] == ['info'])
        result = key_result(window)
        assert '키 확인 중' in result['text'] and '취소하면 요청도 중단합니다.' in result['text']
        assert '키 확인 중' not in result['outside'] and '요청 처리 중' not in result['outside']
        scroll()
        capture(window, 'key-check-pending')
        click(window, '취소')
        wait_for(lambda: dialogs.translation_worker is None)
    within(window.translations.settings, dialogs, pending)
    http.delay = False
    def results():
        loaded(window)
        input_text(window, 'OpenCode Go 키 입력', 'draft-key-1234')
        click(window, '키 확인')
        wait_for(lambda: dialogs.translation_worker is None)
        result = key_result(window)
        assert result['tones'] == ['success'] and '키 확인 성공' in result['text'], result
        assert '키 확인 성공' not in result['outside']
        scroll()
        capture(window, 'key-check-success')
        http.status = 402
        click(window, '키 확인')
        wait_for(lambda: dialogs.translation_worker is None)
        result = key_result(window)
        assert result['tones'] == ['error'] and 'HTTP 402' in result['text'], result
        assert 'HTTP 402' not in result['outside']
        scroll()
        capture(window, 'key-check-failure')
        # 결과는 요청한 키 초안의 것이다. 키를 고치면 지난 결과를 숨긴다.
        input_text(window, 'OpenCode Go 키 입력', 'other-key-5678')
        assert key_result(window)['tones'] == []
        click(window, '취소')
    within(window.translations.settings, dialogs, results)

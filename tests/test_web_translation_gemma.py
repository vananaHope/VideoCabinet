"""번역 대화상자와 설정의 Gemma 로컬: 받기·취소·지우기, 파일 고르기, 저장. 받을 파일과 장치 확인은 가짜다."""
import json
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QMainWindow

from my_video_manager import cuda_runtime, web_dialogs_host
from my_video_manager.gemma_assets import GemmaAssets
from my_video_manager.gemma_controls import GemmaControls
from my_video_manager.runtime_assets import GEMMA_PRESETS
from my_video_manager.translation_models import GEMMA_PROVIDER
from my_video_manager.web_dialogs_models import DialogModel, review_row
from my_video_manager.web_translation_gemma import gemma_summary
from qt_wait import wait_for
from test_gemma_assets import channel, preset, runtime  # noqa: F401
from test_translation import setup, source  # noqa: F401
from test_translation_connection import connected  # noqa: F401
from test_web_dialogs import within
from test_web_library_page import window_factory as base_window_factory  # noqa: F401
from test_web_translation import capture, choose, click, core, input_text, js, loaded, window_factory  # noqa: F401
from wait_helpers import CHILD_READY_TIMEOUT


class IdleClis:
    """이 테스트가 보지 않는 구독 CLI."""

    def __init__(self, core):
        self.clis = SimpleNamespace(auto_update=lambda cli: False)

    def start(self, *args, **options):
        return True

    def status(self, cli):
        return None

    task = outcome = status


def use_fakes(core, channel, detected='cuda'):  # noqa: F811
    assets = GemmaAssets(core.database.parent, presets=tuple(preset(channel, id=item.id) for item in GEMMA_PRESETS),
                         runtimes=tuple(runtime(channel, version=name, backend=name) for name in ('cuda', 'vulkan', 'cpu')))
    core.gemma._assets = assets
    core.gemma._detect = lambda choice, cancellation=None: detected
    return assets


@pytest.fixture
def pause(monkeypatch):
    """받는 도중 멈춘다. reached 뒤에 resume을 켜면 이어진다."""
    state = SimpleNamespace(reached=Event(), resume=Event())
    report = cuda_runtime._report

    def paused(progress, cancellation, phase, asset, completed, total):
        report(progress, cancellation, phase, asset, completed, total)
        if phase == 'download' and completed:
            state.reached.set()
            assert state.resume.wait(CHILD_READY_TIMEOUT)
            report(progress, cancellation, phase, asset, completed, total)
    monkeypatch.setattr(cuda_runtime, '_report', paused)
    yield state
    state.resume.set()


@pytest.fixture
def dialog(setup, channel):  # noqa: F811
    """웹 화면 없이 번역 대화상자 모델만 연다."""
    QApplication.instance() or QApplication([])
    core, *_ = setup  # noqa: F811
    use_fakes(core, channel)
    host = QMainWindow()
    host.core = core
    controls = GemmaControls(host)
    owner = SimpleNamespace(core=core, window=SimpleNamespace(clis=IdleClis(core), gemma=controls, statusBar=host.statusBar),
                            publish=lambda: None, pop=lambda **options: None)
    model = DialogModel(owner, 'translation')
    wait_for(lambda: core.gemma.snapshot()['detected'])
    yield model
    controls.wait_for_workers()
    host.deleteLater()


def shown(dialog):
    return dialog.snapshot()['translation_gemma']


def draft(dialog, **changes):
    return {**dialog.snapshot()['values']['gemma'], **changes}


def press(dialog, command, **changes):
    dialog.act('gemma', {'command': command, 'gemma': draft(dialog, **changes)})


def settled(dialog):
    wait_for(lambda: shown(dialog)['task'] is None)
    return shown(dialog)


def installed(dialog):
    data = shown(dialog)
    return [item['id'] for item in (*data['models'], *data['devices']) if item['installed'] and item['id'] != 'file']


def test_choices_show_size_and_memory_and_the_detected_device(dialog):
    data = shown(dialog)
    assert [item['id'] for item in data['models']] == ['light', 'balanced', 'quality', 'file']
    assert all('그래픽 메모리' in item['detail'] and 'RAM' in item['detail'] for item in data['models'][:3])
    assert [item['id'] for item in data['devices']] == ['auto', 'cuda', 'vulkan', 'cpu']
    assert data['devices'][0]['label'] == '자동 · NVIDIA (CUDA)'
    assert data['devices'][0]['size'] == data['devices'][1]['size'] > 0
    assert GEMMA_PROVIDER in [item['id'] for item in dialog.snapshot()['choices']]


def test_one_press_downloads_the_model_and_the_runtime_of_this_pc(dialog, pause):
    press(dialog, 'install')
    wait_for(pause.reached.is_set)
    wait_for(lambda: shown(dialog)['task']['percent'] is not None)
    assert '내려받는 중' in shown(dialog)['task']['label'] and shown(dialog)['task']['cancellable']
    with pytest.raises(ValueError, match='끝난 뒤'):
        press(dialog, 'install', model='quality')
    pause.resume.set()
    assert settled(dialog)['notice']['tone'] == 'success'
    assert installed(dialog) == ['light', 'auto', 'cuda']


def test_cancelled_download_leaves_nothing(dialog, pause):
    press(dialog, 'install')
    wait_for(pause.reached.is_set)
    press(dialog, 'cancel')
    assert shown(dialog)['task'] == {'label': '취소하는 중…', 'percent': None, 'cancellable': False}
    pause.resume.set()
    assert settled(dialog)['notice']['tone'] == 'info'
    assert installed(dialog) == [] and not list(dialog.core.database.parent.rglob('*.partial'))


def test_failed_download_says_why_and_can_be_tried_again(dialog, channel):  # noqa: F811
    path = next(path for path in channel.bodies if 'light' in path)
    body, channel.bodies[path] = channel.bodies[path], b'broken'
    press(dialog, 'install')
    assert settled(dialog)['notice']['tone'] == 'error'
    channel.bodies[path] = body
    press(dialog, 'install')
    assert settled(dialog)['notice']['tone'] == 'success'


@pytest.mark.parametrize('command, left', [('remove-model', ['auto', 'cuda']), ('remove-runtime', ['light'])])
def test_files_are_removed_only_after_confirmation(dialog, command, left):
    press(dialog, 'install')
    settled(dialog)
    press(dialog, command)
    assert dialog.snapshot()['confirm_destructive'] and installed(dialog) == ['light', 'auto', 'cuda']
    dialog.act('confirm', {})
    assert settled(dialog)['notice']['tone'] == 'success'
    assert installed(dialog) == left


def test_result_seen_once_is_not_shown_again(dialog):
    press(dialog, 'install')
    settled(dialog)
    dialog.dispose()
    dialog = DialogModel(dialog.owner, 'translation')
    assert shown(dialog)['notice']  # 보지 못한 결과는 다시 연 창에 남는다.
    press(dialog, 'seen')
    dialog.dispose()
    assert shown(DialogModel(dialog.owner, 'translation'))['notice'] is None


def test_saving_keeps_the_choice_and_bad_input_saves_nothing(dialog):
    def save(**changes):
        dialog.act('save', {'choice': GEMMA_PROVIDER, 'gemma': draft(dialog, **changes)})

    for changes, message in ((dict(batch_size='많이'), '묶음 크기'), (dict(temperature=''), 'Temperature'),
                             (dict(model='file', path=''), '.gguf')):
        with pytest.raises(ValueError, match=message):
            save(**changes)
    assert dialog.core.translation_cli != GEMMA_PROVIDER
    save(model='balanced', device='cpu', batch_size='30', context_size='16384', temperature='0.5')
    assert dialog.core.translation_cli == GEMMA_PROVIDER
    again = DialogModel(dialog.owner, 'translation')
    assert again.snapshot()['values']['gemma'] == dict(model='balanced', path='', device='cpu', batch_size='30',
                                                       context_size='16384', temperature='0.5')
    assert shown(again)['defaults']['batch_size'] == '24'


def test_summary_tells_what_is_missing(dialog, tmp_path):
    controls, gemma = dialog.owner.window.gemma, dialog.core.gemma
    assert '모델이 없습니다' in gemma_summary(controls)['state']
    gemma.install_model('light')
    assert '실행 파일이 없습니다' in gemma_summary(controls)['state']
    gemma.install_runtime('cpu')  # 자동은 받아 둔 다음 장치로 번역한다.
    assert gemma_summary(controls) == dict(model='경량', device='자동 · NVIDIA (CUDA)', state='준비됨', ready=True)
    path = tmp_path / '내 모델.gguf'
    path.write_bytes(b'GGUF')
    gemma.save(model='file', path=str(path), device='cpu', batch_size=24, context_size=8192, temperature=0.3)
    assert gemma_summary(controls)['model'] == path.name and gemma_summary(controls)['ready']
    path.unlink()
    assert '쓸 수 없습니다' in gemma_summary(controls)['state']


def test_review_row_names_the_provider():
    line = SimpleNamespace(original=SimpleNamespace(id=1, text='Hi', start=0, end=1), translation='안녕',
                           original_reviewed=False, translation_reviewed=False)
    task = SimpleNamespace(kind='translation', label='번역')
    assert review_row(line, task, {1: GEMMA_PROVIDER}, '원어 검수됨')['status'] == 'Gemma 로컬'


def test_real_screen_downloads_picks_a_file_and_saves(window_factory, core, channel, pause, tmp_path, monkeypatch):  # noqa: F811
    use_fakes(core, channel)
    model = tmp_path / '내 모델.gguf'
    model.write_bytes(b'GGUF')
    monkeypatch.setattr(web_dialogs_host.QFileDialog, 'getOpenFileName', lambda *args: (str(model), ''))
    window = window_factory()
    window.resize(1100, 720)

    def text():
        return js(window, 'document.querySelector("[data-gemma]").textContent')

    def value(label):
        return js(window, f'document.querySelector(\'[aria-label="{label}"]\').value')

    def check():
        loaded(window)
        choose(window, '번역 방식', GEMMA_PROVIDER)
        wait_for(lambda: '모델과 실행 파일 내려받기' in text())
        capture(window, 'gemma-missing')
        button = json.loads(js(window, '''JSON.stringify((button => {
            button.focus(); button.dispatchEvent(new FocusEvent('focusin', {bubbles: true})); return button.textContent})(
            [...document.querySelectorAll('[data-gemma] button')].find(e => e.textContent.includes('내려받기'))))'''))
        click(window, button)
        wait_for(pause.reached.is_set)
        wait_for(lambda: '내려받는 중' in text())
        # 누른 단추가 취소로 바뀌어도 초점은 취소로 가지 않는다.
        wait_for(lambda: js(window, 'document.activeElement.getAttribute("aria-label")') == '장치')
        capture(window, 'gemma-downloading')
        pause.resume.set()
        wait_for(lambda: '다 받았습니다' in text())
        assert '준비됨' in text() and '모델 지우기' in text()
        capture(window, 'gemma-ready')
        input_text(window, 'Temperature', '1.5')
        input_text(window, '묶음 크기(줄)', '10')
        click(window, '기본값 복원')
        assert (value('Temperature'), value('묶음 크기(줄)')) == ('0.3', '24')
        input_text(window, 'Temperature', '0.7')
        choose(window, '모델', 'file')
        click(window, '파일 고르기…')
        wait_for(lambda: value('모델 파일 경로') == str(model))
        assert value('Temperature') == '0.7'
        capture(window, 'gemma-file')
        # 고른 파일은 한 번만 적용한다. 다른 방식에 다녀와도 그 뒤에 고른 모델이 남는다.
        choose(window, '모델', 'light')
        choose(window, '번역 방식', 'codex')
        choose(window, '번역 방식', GEMMA_PROVIDER)
        assert not js(window, '!!document.querySelector(\'[aria-label="모델 파일 경로"]\')')
        choose(window, '모델', 'file')
        assert value('모델 파일 경로') == str(model)
        click(window, '확인')
    within(window.translations.settings, window.web_host.dialogs, check)
    saved = core.gemma.snapshot()
    assert (saved['model'], saved['path'], saved['temperature']) == ('file', str(model.resolve()), 0.7)
    window.navigate_web_tab('settings')
    wait_for(lambda: js(window, '!!document.querySelector("[data-category=translation]")'))
    js(window, 'document.querySelector("[data-category=translation]").click()')
    wait_for(lambda: '준비됨' in js(window, 'document.querySelector("[aria-label=\'번역 설정\']").textContent'))
    capture(window, 'settings-gemma')

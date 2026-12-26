"""번역 대화상자의 범용 API 설정: 연결 확인 상태와 저장·키 삭제, 실제 화면의 입력 흐름."""
import json
from types import SimpleNamespace

import pytest

from my_video_manager.translation_models import API_PRESETS, API_PROVIDER
from my_video_manager.web_dialogs_models import DialogModel
from qt_wait import wait_for
from test_api_translation import (KEY, configure, controls, core, finish, media, models,  # noqa: F401
                                  no_proxy_environment, reopen, second_server, server, source, video)
from test_web_dialogs import act as bridge_act, state, within
from test_web_library_page import window_factory as base_window_factory  # noqa: F401
from test_web_translation import capture, choice_options, choose, click, input_text, js, loaded, window_factory  # noqa: F401


def unqueried_clis(core):  # noqa: F811
    """상태를 조회한 적이 없는 구독 CLI. CLI 화면은 test_web_translation_cli.py가 본다."""
    return SimpleNamespace(clis=core.subscription_clis, start=lambda *args: True, status=lambda cli: None,
                           task=lambda cli: None, outcome=lambda cli: None, forget_outcome=lambda cli: None)


def idle_gemma(core):  # noqa: F811
    """아무 작업도 하지 않는 Gemma 로컬. 그 화면은 test_web_translation_gemma.py가 본다."""
    return SimpleNamespace(gemma=core.gemma, detect=lambda: None, task=None, outcome=None)


@pytest.fixture
def dialog(core, controls):  # noqa: F811
    """웹 화면 없이 번역 대화상자 모델만 연다."""
    messages, closed = [], []
    window = SimpleNamespace(translations=controls, clis=unqueried_clis(core), gemma=idle_gemma(core),
                             statusBar=lambda: SimpleNamespace(showMessage=lambda *args: messages.append(args[0])))
    owner = SimpleNamespace(core=core, window=window, publish=lambda: None, pop=lambda accepted=False: closed.append(accepted))
    model = DialogModel(owner, 'translation')
    model.messages, model.closed = messages, closed
    return model


def draft(dialog, server, **changes):  # noqa: F811
    return {**dialog.values['api'], 'preset': 'custom', 'base_url': server.url, 'model': 'm', **changes}


def checked(dialog, api):
    dialog.act('check-api', {'api': api})
    wait_for(lambda: not dialog.snapshot()['translation_api_check']['pending'])
    return dialog.snapshot()['translation_api_check']


def test_dialog_starts_from_the_first_preset_then_from_saved_values(core, server, dialog):  # noqa: F811
    first = API_PRESETS[0]
    assert dialog.snapshot()['values']['api'] == dict(preset=first.id, base_url=first.base_url, model='',
                                                      request_interval='0', batch_size='80', api_key='')
    configure(core, server, api_key=KEY, request_interval=1.5, batch_size=30)
    data = DialogModel(dialog.owner, 'translation').snapshot()
    assert data['values']['choice'] == API_PROVIDER
    assert data['values']['api'] == dict(preset='custom', base_url=server.url + '/v1', model='local-model',
                                         request_interval='1.5', batch_size='30', api_key='')
    assert data['translation_api']['key']['masked'] == '****1234' and KEY not in json.dumps(data)


@pytest.mark.parametrize('response,tone,message,names', [
    (models('b', 'a'), 'success', '모델 2개를 불러왔습니다', ['b', 'a']),
    (models(), 'warning', '쓸 수 있는 모델이 없습니다', []),
    ((404, {}, {}), 'warning', '모델 ID를 직접 입력', []),
    ((401, {}, {'error': {'message': f'bad {KEY}'}}), 'error', 'API 키가 거부', []),
    ((429, {}, {}), 'error', '요청 한도', []),
    ((500, {}, {'error': {'message': 'overloaded'}}), 'error', 'overloaded', []),
    ((200, {}, {'data': 'x'}), 'error', '모델 목록 형식이 아닙니다', []),
])
def test_check_shows_each_result(server, dialog, response, tone, message, names):  # noqa: F811
    server.default = response
    result = checked(dialog, draft(dialog, server, api_key=KEY))
    assert (result['tone'], result['models']) == (tone, names) and message in result['message']
    assert KEY not in json.dumps(dialog.snapshot())
    assert not dialog.core.translation_api_settings()['saved'] and dialog.closed == []


@pytest.mark.parametrize('address,message', [
    ('http://192.168.0.2:11434', 'https://여야'), ('', 'Base URL 형식'), (None, 'Base URL 형식'),
    ('https://example.com', '이 서버에는 API 키가 필요합니다'), ('http://127.0.0.1:1/v1', '서버가 켜져 있는지'),
])
def test_check_explains_addresses_it_cannot_use(server, dialog, address, message):  # noqa: F811
    result = checked(dialog, draft(dialog, server, base_url=address))
    assert result['tone'] == 'error' and message in result['message']


def test_new_check_replaces_the_running_one_and_closing_drops_it(server, second_server, dialog):  # noqa: F811
    server.default = 'hang'
    dialog.act('check-api', {'api': draft(dialog, server)})
    wait_for(lambda: server.requests)
    second_server.default = models('second')
    assert checked(dialog, draft(dialog, second_server))['models'] == ['second']
    dialog.act('check-api', {'api': draft(dialog, server)})
    dialog.dispose()
    wait_for(lambda: not dialog.owner.window.translations.api_checks)
    assert dialog.snapshot()['translation_api_check']['pending']


@pytest.mark.parametrize('changes,message', [
    (dict(base_url='http://192.168.0.2:11434'), 'https://여야'), (dict(base_url='https://example.com'), 'API 키가 필요'),
    (dict(model=' '), '모델 ID를 입력'), (dict(request_interval=''), '요청 최소 간격'), (dict(request_interval='nan'), '요청 최소 간격'),
    (dict(batch_size='0'), '묶음 크기'), (dict(batch_size='1.5'), '묶음 크기'),
])
def test_invalid_input_saves_nothing(server, dialog, changes, message):  # noqa: F811
    with pytest.raises(ValueError, match=message):
        dialog.act('save', {'choice': API_PROVIDER, 'api': draft(dialog, server, **changes)})
    assert dialog.core.translation_cli == 'codex' and not dialog.core.translation_api_settings()['saved']
    assert dialog.closed == []


def test_unused_api_input_does_not_block_another_provider(server, dialog):  # noqa: F811
    dialog.act('save', {'choice': 'claude', 'api': draft(dialog, server, base_url='', model='')})
    assert dialog.core.translation_cli == 'claude' and not dialog.core.translation_api_settings()['saved']


def test_save_then_translate_and_label_each_line_in_review(core, video, server, dialog):  # noqa: F811
    dialog.act('save', {'choice': API_PROVIDER, 'api': draft(dialog, server, request_interval='0.1', batch_size='7')})
    assert dialog.closed == [True] and '범용 API (OpenAI 호환)' in dialog.messages[0]
    settings = core.translation_api_settings()
    assert (settings['base_url'], settings['request_interval'], settings['batch_size']) == (server.url + '/v1', 0.1, 7)
    source(core, video)
    assert finish(core)[-1].state == 'completed'
    rows = DialogModel(dialog.owner, 'review', video_id=video).snapshot()['rows']
    assert rows and {row['status'] for row in rows} == {'범용 API (OpenAI 호환)'}


def test_key_is_deleted_only_after_confirmation(core, server, dialog):  # noqa: F811
    configure(core, server, api_key=KEY)
    server.default = models('alpha')
    closed, dialog = dialog.closed, DialogModel(dialog.owner, 'translation')
    assert checked(dialog, dialog.api.draft())['models'] == ['alpha']
    dialog.act('delete-api-key', {})
    assert dialog.snapshot()['confirm_destructive'] and core.translation_api_settings()['key']
    dialog.act('cancel-confirm', {})
    assert core.translation_api_settings()['key']
    dialog.act('delete-api-key', {})
    dialog.act('confirm', {})
    data = dialog.snapshot()
    assert data['translation_api']['key'] is None and core.translation_api_settings()['key'] is None
    assert data['translation_api_check'] is None
    assert '지웠습니다' in data['information'] and closed == []


FIELDS = """JSON.stringify(Object.fromEntries([...document.querySelectorAll('[data-translation-form] input')]
    .map(e => [e.getAttribute('aria-label'), e.value])))"""


def test_real_form_fills_presets_checks_and_saves(window_factory, core, server):  # noqa: F811
    server.default = models('alpha', 'beta')
    window = window_factory()
    window.resize(1100, 720)
    dialogs = window.web_host.dialogs

    def text():
        return js(window, 'document.querySelector("[role=dialog]").textContent')

    def check():
        loaded(window)
        choose(window, '번역 방식', API_PROVIDER)
        for preset in API_PRESETS[:-1]:
            choose(window, '제공자', preset.id)
            assert json.loads(js(window, FIELDS))['Base URL'] == preset.base_url
            assert ('로컬 서버는 키 없이' in text()) is (not preset.requires_key)
        # 다른 서버로 옮기면 입력 중인 키와 모델을 가져가지 않는다. 직접 입력은 지금 주소를 그대로 둔다.
        input_text(window, 'API 키', KEY)
        input_text(window, '모델 ID', 'old')
        choose(window, '제공자', 'openai')
        assert {json.loads(js(window, FIELDS))[name] for name in ('API 키', '모델 ID')} == {''}
        choose(window, '제공자', 'custom')
        assert json.loads(js(window, FIELDS))['Base URL'] == API_PRESETS[0].base_url
        input_text(window, 'Base URL', 'http://192.168.0.2:11434')
        input_text(window, '모델 ID', 'typed')
        click(window, '확인')
        wait_for(lambda: 'https://여야 합니다' in text())
        assert dialogs.active and core.translation_cli == 'codex'
        input_text(window, 'Base URL', server.url)
        click(window, '연결 확인 · 모델 불러오기')
        wait_for(lambda: '모델 2개를 불러왔습니다' in text())
        capture(window, 'api-models')
        assert 'alphabeta' in choice_options(window, '모델 목록')
        choose(window, '모델 목록', 'beta')
        assert json.loads(js(window, FIELDS))['모델 ID'] == 'beta'
        # 주소를 바꾸면 앞 서버의 목록과 결과를 감춘다.
        input_text(window, 'Base URL', server.url + '/v1')
        assert '모델 2개를 불러왔습니다' not in text() and not js(window, '!!document.querySelector("[aria-label=\'모델 목록\']")')
        click(window, '확인')
    within(window.translations.settings, dialogs, check)
    assert core.translation_cli == API_PROVIDER and core.translation_api_settings()['model'] == 'beta'
    window.navigate_web_tab('settings')
    wait_for(lambda: js(window, '!!document.querySelector("[data-category=translation]")'))
    js(window, 'document.querySelector("[data-category=translation]").click()')
    summary = '[...document.querySelectorAll("[aria-label=\'번역 설정\'] dd")].map(e => e.textContent).join("|")'
    wait_for(lambda: js(window, summary) == f'범용 API (OpenAI 호환)|직접 입력 · {server.url}/v1|beta|없음 · 로컬 서버')


def test_real_form_confirms_key_deletion_and_keeps_input(window_factory, core, server):  # noqa: F811
    configure(core, server, api_key=KEY)
    window = window_factory()
    dialogs = window.web_host.dialogs

    def check():
        loaded(window)
        # 직접 입력을 저장했으면 다른 제공자를 골랐다가 돌아와도 저장한 주소와 모델이 돌아온다.
        saved = js(window, FIELDS)
        choose(window, '제공자', 'openai')
        assert js(window, FIELDS) != saved
        choose(window, '제공자', 'custom')
        assert js(window, FIELDS) == saved
        input_text(window, '모델 ID', 'unsaved')
        click(window, '저장한 키 지우기')
        wait_for(lambda: state(dialogs)['confirmation'])
        bridge_act(dialogs, 'confirm')
        wait_for(lambda: not js(window, '[...document.querySelectorAll("[role=dialog] button")].some(e => e.textContent === "저장한 키 지우기")'))
        assert json.loads(js(window, FIELDS))['모델 ID'] == 'unsaved'
        click(window, '취소')
    within(window.translations.settings, dialogs, check)
    assert core.translation_api_settings()['key'] is None and core.translation_api_settings()['model'] == 'local-model'

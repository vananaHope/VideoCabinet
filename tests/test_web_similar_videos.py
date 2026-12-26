"""비슷한 영상 제안 창: 두 여는 길, 처음 상태와 안내, 고른 영상만 붙이기, 계산 중 닫기·종료·실패를 웹 공개 브리지와 화면으로 본다."""
import json
import os
import threading
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
if os.environ['QT_QPA_PLATFORM'] == 'offscreen':
    os.environ.setdefault('QTWEBENGINE_CHROMIUM_FLAGS', '--disable-gpu')

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest

from my_video_manager.web_dialogs_entries import TagManager
from qt_wait import wait_for
from test_similar_videos import add_videos, axis, index, open_core, toward
from test_web_library_page import window_factory  # noqa: F401  창 만들기는 이웃 테스트와 같다.

NOT_FOUND = '비슷한 영상을 찾지 못했습니다.'
RULE_NOTE = '일괄 태깅에서는 자동 자막이 자동 실행되지 않습니다.'


@pytest.fixture
def core(tmp_path):
    core = open_core(tmp_path)
    yield core
    core.close()


@pytest.fixture
def library(core, tmp_path):
    """예시 둘(바다), 닮은 후보 둘, 닮지 않은 하나, 색인하지 않은 하나."""
    first, second, close, closer, far, unindexed = add_videos(core, tmp_path, 6)
    tag = core.create_tag('바다')
    for video in (first, second):
        core.add_video_tag(video.id, tag.name)
        index(core, video, [axis(0)] * 3)
    index(core, close, [toward(0.95)] * 3)
    index(core, closer, [toward(0.99)] * 3)
    index(core, far, [axis(3)] * 3)
    return dict(tag=tag, close=close, closer=closer, far=far, unindexed=unindexed)


def state(dialogs):
    return json.loads(dialogs.bridge.snapshot())['dialog']


def act(dialogs, action, **payload):
    result = json.loads(dialogs.bridge.act(state(dialogs)['id'], action, json.dumps(payload)))
    assert 'error' not in result, result
    return result['dialog']


def refused(dialogs, action, **payload):
    return 'error' in json.loads(dialogs.bridge.act(state(dialogs)['id'], action, json.dumps(payload)))


def js(window, source):
    """웹 화면에서 식을 계산한다. 배열도 받도록 JSON으로 주고받는다."""
    result = []
    window.web_host.engine_page.runJavaScript(f'JSON.stringify({source})', result.append)
    wait_for(lambda: bool(result))
    return json.loads(result[0]) if result[0] else None


def opened(dialogs, start, callback):
    """start로 대화상자를 열고, 열린 동안(대화상자 이벤트 루프 안에서) callback을 부른 뒤 모두 닫는다.
    start가 바로 돌아오는 길(웹 단추)과 닫힐 때까지 막는 길(진입 함수) 모두 쓴다."""
    errors, done = [], []
    timer = QTimer()
    timer.setInterval(20)

    def tick():
        if not dialogs.active:
            return
        timer.stop()
        try:
            callback()
        except BaseException as error:
            errors.append(error)
        finally:
            while dialogs.active:
                dialogs.pop()
            done.append(True)
    timer.timeout.connect(tick)
    timer.start()
    start()
    wait_for(lambda: done)
    timer.stop()
    # 닫은 뒤의 초점 복귀와 보낸 스크립트 응답을 창 정리 전에 받는다(test_web_dialogs.within과 같다).
    QTest.qWait(100)
    flushed = []
    dialogs.host.engine_page.runJavaScript('0', lambda _: flushed.append(True))
    wait_for(lambda: flushed)
    if errors:
        raise errors[0]


def settled(dialogs):
    wait_for(lambda: not state(dialogs)['suggestions']['pending'])
    return state(dialogs)


def shown_ids(data):
    return [int(video['id']) for video in data['suggestions']['videos']]


CARDS = """Array.from(document.querySelectorAll('[data-suggestion]')).map(card => [
    Number(card.dataset.suggestion), card.querySelector('[role="checkbox"]').getAttribute('aria-checked')])"""


def dialog_text(window):
    return js(window, "document.querySelector('[data-dialog-frame]')?.innerText ?? ''")


def footer_button(window, prefix):
    return js(window, f"""(() => {{ const b = Array.from(document.querySelectorAll('[data-dialog-frame] button'))
        .find(b => b.textContent.startsWith({json.dumps(prefix)})); return b ? [b.textContent, b.disabled] : null }})()""")


def click_footer(window, prefix):
    js(window, f"""(Array.from(document.querySelectorAll('[data-dialog-frame] button'))
        .find(b => b.textContent.startsWith({json.dumps(prefix)})).click(), true)""")


def test_tag_manager_opens_suggestions_and_attaches_only_the_chosen_card(window_factory, core, library):
    window = window_factory()
    dialogs, tag = window.web_host.dialogs, library['tag']
    close, closer = library['close'], library['closer']

    def check():
        assert state(dialogs)['kind'] == 'tag-manager'
        act(dialogs, 'suggest', selected=str(tag.id))
        data = state(dialogs)
        assert (data['kind'], data['title']) == ('tag-suggestions', '비슷한 영상 제안')
        data = settled(dialogs)
        # 예시 둘과 후보 셋이 장면 색인을 마쳤다. 색인하지 않은 영상과 닮지 않은 영상은 후보가 아니다.
        assert data['description'] == '‘바다’ 태그가 붙은 영상과 화면이 비슷한 영상입니다. 장면 색인 완료된 5편 기준'
        assert shown_ids(data) == [closer.id, close.id]
        assert data['values']['members'] == [] and data['suggestions']['rule_note'] == ''
        # 화면: 카드 두 장이 점수 순으로, 체크박스는 모두 꺼진 채 열린다. 규칙 안내는 없다.
        wait_for(lambda: len(js(window, CARDS)) == 2)
        assert js(window, CARDS) == [[closer.id, 'false'], [close.id, 'false']]
        assert '장면 색인 완료된 5편 기준' in dialog_text(window) and RULE_NOTE not in dialog_text(window)
        assert footer_button(window, '태그 붙이기') == ['태그 붙이기', True]
        # 브리지 경계: 빈 목록, 보이지 않은 영상, 문자열이 아닌 ID는 거절하고 아무것도 붙이지 않는다.
        assert refused(dialogs, 'attach', members=[])
        assert refused(dialogs, 'attach', members=[str(library['far'].id)])
        assert refused(dialogs, 'attach', members=[close.id])
        assert refused(dialogs, 'attach')
        assert [t.name for t in core.video_tags(close.id)] == []
        # 카드 어디를 눌러도(여기서는 제목) 켜진다. 주 단추가 고른 수를 센다.
        js(window, f"(document.querySelector('[data-suggestion=\"{close.id}\"] .truncate').click(), true)")
        wait_for(lambda: js(window, CARDS) == [[closer.id, 'false'], [close.id, 'true']])
        assert footer_button(window, '고른') == ['고른 1편에 태그 붙이기', False]
        click_footer(window, '고른')
        # 고른 영상만 붙고 목록에서 바로 빠진다. 붙인 뒤에도 다시 찾은 결과에 남은 후보는 그대로다.
        wait_for(lambda: shown_ids(state(dialogs)) == [closer.id])
        assert state(dialogs)['information'] == '1편에 태그를 붙였습니다.'
        assert [t.name for t in core.video_tags(close.id)] == ['바다']
        assert core.video_tags(closer.id) == ()
        data = settled(dialogs)
        assert shown_ids(data) == [closer.id] and '장면 색인 완료된 5편 기준' in data['description']
        wait_for(lambda: js(window, CARDS) == [[closer.id, 'false']])
        assert footer_button(window, '태그 붙이기') == ['태그 붙이기', True]
        # 닫으면 모든 태그 관리로 돌아간다.
        act(dialogs, 'close')
        assert state(dialogs)['kind'] == 'tag-manager'
    opened(dialogs, lambda: TagManager(core, window).exec(), check)


def test_library_chip_opens_suggestions_for_the_one_tag_condition(window_factory, core, library):
    tag, closer = library['tag'], library['closer']
    core.set_auto_subtitle_rule(tag_id=tag.id)
    core.save_library_view_options({**core.library_view_options(), 'tags': [tag.id]})
    window = window_factory()
    dialogs, page = window.web_host.dialogs, window.library_page
    chip = """Array.from(document.querySelectorAll('[aria-label="적용한 검색 조건"] button'))
        .find(b => b.textContent === '비슷한 영상 제안')"""
    wait_for(lambda: js(window, f'!!({chip})'))
    # 칩 줄 높이는 단추가 있어도 그대로다.
    assert js(window, "document.querySelector('[aria-label=\"적용한 검색 조건\"]').getBoundingClientRect().height") == 32
    assert 'error' in json.loads(page.bridge.suggestSimilar(9999))

    def check():
        data = settled(dialogs)
        assert data['kind'] == 'tag-suggestions' and data['suggestions']['rule_note'] == RULE_NOTE
        wait_for(lambda: RULE_NOTE in dialog_text(window))
        act(dialogs, 'attach', members=[str(closer.id)])
        # 일괄 부착은 자동 자막 규칙이 있어도 자막 작업을 넣지 않는다.
        assert [t.name for t in core.video_tags(closer.id)] == ['바다']
        assert core.subtitle_queue(kind=None) == ()
    opened(dialogs, lambda: js(window, f'({chip}.click(), true)'), check)
    # 닫으면 라이브러리를 새로 고쳐 붙인 태그가 카드에 보인다.
    wait_for(lambda: [t['name'] for t in next(c for c in page.cards if c['id'] == closer.id)['tags']] == ['바다'])


def test_chip_is_only_offered_for_exactly_one_tag_condition(window_factory, core, library):
    other = core.create_tag('하늘')
    core.save_library_view_options({**core.library_view_options(), 'tags': [library['tag'].id, other.id]})
    window = window_factory()
    wait_for(lambda: js(window, "document.querySelectorAll('[aria-label=\"적용한 검색 조건\"] button').length") == 3)
    assert not js(window, """Array.from(document.querySelectorAll('[aria-label="적용한 검색 조건"] button'))
        .some(b => b.textContent === '비슷한 영상 제안')""")


def test_too_few_examples_and_no_candidates_explain_why_the_list_is_empty(window_factory, core, library, tmp_path):
    window = window_factory()
    dialogs = window.web_host.dialogs
    lonely = core.create_tag('혼자')
    core.add_video_tag(library['far'].id, lonely.name)
    core.add_video_tag(library['unindexed'].id, lonely.name)
    apart = core.create_tag('따로')
    for video in (library['far'], library['close']):
        core.add_video_tag(video.id, apart.name)

    def check():
        act(dialogs, 'suggest', selected=str(lonely.id))
        data = settled(dialogs)
        # 색인하지 않은 예시는 세지 않는다.
        assert data['suggestions']['empty'] == (
            '장면 색인이 끝난 ‘혼자’ 영상이 2편 이상 있어야 제안할 수 있습니다. 지금은 1편입니다. '
            '라이브러리에서 영상을 우클릭해 ‘장면 색인 만들기’를 고르세요.')
        wait_for(lambda: '지금은 1편입니다' in dialog_text(window))
        assert js(window, "document.querySelectorAll('[data-suggestion]').length") == 0
        act(dialogs, 'close')
        act(dialogs, 'suggest', selected=str(apart.id))
        data = settled(dialogs)
        assert data['suggestions']['videos'] == [] and data['suggestions']['empty'] == NOT_FOUND
        wait_for(lambda: NOT_FOUND in dialog_text(window))
    opened(dialogs, lambda: TagManager(core, window).exec(), check)


class Held:
    """장면 요약을 만드는 중인 계산. 취소될 때까지(또는 놓을 때까지) 돌며 진행을 알린다."""

    def __init__(self):
        self.release, self.cancelled_seen, self.finished = threading.Event(), threading.Event(), threading.Event()

    def __call__(self, tag_id, *, progress, cancelled):
        try:
            progress(1, 3)
            deadline = time.monotonic() + 30
            while not self.release.is_set() and time.monotonic() < deadline:
                if cancelled():
                    self.cancelled_seen.set()
                    return None
                time.sleep(0.01)
            return None
        finally:
            self.finished.set()


def test_closing_while_searching_cancels_and_a_late_result_changes_nothing(window_factory, core, library, monkeypatch):
    window = window_factory()
    dialogs, held = window.web_host.dialogs, Held()
    monkeypatch.setattr(core, 'similar_videos', held)

    def check():
        act(dialogs, 'suggest', selected=str(library['tag'].id))
        progress = '처음 한 번 장면 요약을 만드는 중… 1/3편'
        wait_for(lambda: state(dialogs)['suggestions']['progress'] == progress)
        assert state(dialogs)['suggestions']['pending']
        wait_for(lambda: progress in dialog_text(window))
        assert footer_button(window, '태그 붙이기') == ['태그 붙이기', True]
        before = act(dialogs, 'close')
        assert before['kind'] == 'tag-manager'
        wait_for(held.cancelled_seen.is_set)
        wait_for(held.finished.is_set)
        QTest.qWait(100)
        assert state(dialogs) == before
    opened(dialogs, lambda: TagManager(core, window).exec(), check)


def test_quitting_while_searching_cancels_before_waiting_for_workers(window_factory, core, library, monkeypatch):
    window = window_factory()
    dialogs, held = window.web_host.dialogs, Held()
    monkeypatch.setattr(core, 'similar_videos', held)

    def check():
        act(dialogs, 'suggest', selected=str(library['tag'].id))
        wait_for(lambda: state(dialogs)['suggestions']['progress'].endswith('1/3편'))
        started = time.monotonic()
        window.wait_for_database_workers()
        # 놓아 주지 않았으니 취소되지 않았다면 30초를 기다렸다.
        assert held.cancelled_seen.is_set() and time.monotonic() - started < 10
    opened(dialogs, lambda: TagManager(core, window).exec(), check)


def test_search_failure_is_shown_as_a_warning(window_factory, core, library, monkeypatch):
    window = window_factory()
    dialogs = window.web_host.dialogs

    def broken(tag_id, *, progress, cancelled):
        raise OSError('장면 색인 파일을 읽지 못했습니다')
    monkeypatch.setattr(core, 'similar_videos', broken)

    def check():
        act(dialogs, 'suggest', selected=str(library['tag'].id))
        data = settled(dialogs)
        assert data['warning'] == '비슷한 영상을 찾지 못했습니다: 장면 색인 파일을 읽지 못했습니다'
        wait_for(lambda: '장면 색인 파일을 읽지 못했습니다' in dialog_text(window))
    opened(dialogs, lambda: TagManager(core, window).exec(), check)

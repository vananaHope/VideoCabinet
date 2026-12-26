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

from my_video_manager import web_dialogs_undo
from my_video_manager.web_dialogs_entries import TagManager, TagSuggestions
from qt_wait import wait_for
from test_library import video_file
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


def undo_offer(dialogs):
    return json.loads(dialogs.bridge.snapshot())['tag_undo']


def undo(dialogs, identifier):
    return json.loads(dialogs.bridge.undoTags(identifier))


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
        assert data['description'] == '‘바다’ 태그가 붙은 영상과 화면이 비슷한 영상입니다. 장면 색인 완료된 5편 기준'
        assert shown_ids(data) == [closer.id, close.id]
        assert data['values']['members'] == [] and data['suggestions']['rule_note'] == ''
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
        wait_for(lambda: shown_ids(state(dialogs)) == [closer.id])
        assert undo_offer(dialogs)['message'] == '1편에 태그를 붙였습니다.'
        assert [t.name for t in core.video_tags(close.id)] == ['바다']
        assert core.video_tags(closer.id) == ()
        data = settled(dialogs)
        assert shown_ids(data) == [closer.id] and '장면 색인 완료된 5편 기준' in data['description']
        wait_for(lambda: js(window, CARDS) == [[closer.id, 'false']])
        assert footer_button(window, '태그 붙이기') == ['태그 붙이기', True]
        act(dialogs, 'close')
        assert state(dialogs)['kind'] == 'tag-manager'
    opened(dialogs, lambda: TagManager(core, window).exec(), check)


IN_DIALOG, IN_SHELL = '[data-dialog-frame]', '[aria-label="앱 안내"]'


def undo_notice(window, place):
    """그 자리의 되돌리기 안내 문구. 없으면 None."""
    return js(window, f"""(document.querySelector('{place} [aria-label="태그 붙이기 되돌리기"]')?.innerText ?? null)""")


def click_undo(window, place):
    js(window, f"""(b => {{ b.focus(); b.click(); return true }})(document.querySelector('{place} [aria-label="태그 붙이기 되돌리기"] button'))""")


def tagged(core, tag):
    return {video.id for video in core.videos_for_tag(tag.id)}


def test_undo_in_the_window_takes_back_only_that_batch(window_factory, core, library):
    window = window_factory()
    dialogs, tag, close, closer = window.web_host.dialogs, library['tag'], library['close'], library['closer']
    before = tagged(core, tag)
    core.add_video_tag(close.id, '여름')

    def check():
        settled(dialogs)
        wait_for(lambda: len(js(window, CARDS)) == 2)
        assert undo_notice(window, IN_DIALOG) is None
        for count, video in enumerate((close, closer), 1):
            js(window, f"(document.querySelector('[data-suggestion=\"{video.id}\"] [role=\"checkbox\"]').click(), true)")
            wait_for(lambda: footer_button(window, '고른') == [f'고른 {count}편에 태그 붙이기', False])
        click_footer(window, '고른')
        wait_for(lambda: undo_notice(window, IN_DIALOG) is not None)
        assert '2편에 태그를 붙였습니다.' in undo_notice(window, IN_DIALOG)
        assert undo_notice(window, IN_SHELL) is None
        assert tagged(core, tag) == before | {close.id, closer.id}
        settled(dialogs)
        click_undo(window, IN_DIALOG)
        wait_for(lambda: undo_notice(window, IN_DIALOG) is None)
        assert tagged(core, tag) == before
        assert [t.name for t in core.video_tags(close.id)] == ['여름']
        assert state(dialogs)['information'] == '2편에서 태그를 다시 뗐습니다.'
        # 뗀 영상은 다시 후보로 나오고, 잘못 고른 것일 수 있어 꺼진 채 보인다.
        assert shown_ids(settled(dialogs)) == [closer.id, close.id]
        wait_for(lambda: js(window, CARDS) == [[closer.id, 'false'], [close.id, 'false']])
    opened(dialogs, lambda: TagSuggestions(core, tag.id, window).exec(), check)


def test_undo_stays_after_closing_the_window_and_refreshes_the_library(window_factory, core, library):
    tag, closer = library['tag'], library['closer']
    before = tagged(core, tag)
    core.save_library_view_options({**core.library_view_options(), 'tags': [tag.id]})
    window = window_factory()
    dialogs, page = window.web_host.dialogs, window.library_page

    def check():
        settled(dialogs)
        act(dialogs, 'attach', members=[str(closer.id)])
    opened(dialogs, lambda: page.suggest_similar(tag.id), check)
    assert set(page.visible_ids) == before | {closer.id}
    wait_for(lambda: undo_notice(window, IN_SHELL) is not None)
    assert '1편에 태그를 붙였습니다.' in undo_notice(window, IN_SHELL)
    click_undo(window, IN_SHELL)
    wait_for(lambda: undo_notice(window, IN_SHELL) is None)
    assert tagged(core, tag) == before and set(page.visible_ids) == before
    # 초점이 사라진 단추에서 body로 빠지지 않고 페이지로 돌아온다.
    wait_for(lambda: js(window, "!!document.activeElement.closest('[data-page=\"library\"]')"))
    wait_for(lambda: js(window, "document.querySelectorAll('#library-grid [role=gridcell]').length") == len(before))
    wait_for(lambda: '1편에서 태그를 다시 뗐습니다.' in js(window, f"document.querySelector('{IN_SHELL}').innerText"))


def test_undo_expires_with_time_or_the_next_batch(window_factory, core, library):
    assert web_dialogs_undo.TAG_UNDO_MS == 8000
    window = window_factory()
    dialogs, tag, close, closer = window.web_host.dialogs, library['tag'], library['close'], library['closer']
    before = tagged(core, tag)

    def check():
        settled(dialogs)
        act(dialogs, 'attach', members=[str(close.id)])
        first = undo_offer(dialogs)['id']
        settled(dialogs)
        # 다음 일괄 부착이 시작되면 앞의 것은 되돌릴 수 없고, 되돌리기는 마지막 것만 뗀다.
        act(dialogs, 'attach', members=[str(closer.id)])
        assert undo(dialogs, first) == {'error': '되돌릴 수 있는 시간이 지났습니다.'}
        assert tagged(core, tag) == before | {close.id, closer.id}
        second = undo_offer(dialogs)['id']
        assert undo(dialogs, second)['tag_undo'] is None
        assert tagged(core, tag) == before | {close.id}
        settled(dialogs)
        act(dialogs, 'attach', members=[str(closer.id)])
        third = undo_offer(dialogs)['id']
        wait_for(lambda: undo_notice(window, IN_DIALOG) is not None)
        # 보인 뒤에 남은 시간을 줄인다. 처음부터 짧으면 느린 실행기에서 화면에 그려지기 전에 사라진다.
        dialogs.tag_undo.timer.setInterval(50)
        wait_for(lambda: undo_notice(window, IN_DIALOG) is None)
        assert undo_offer(dialogs) is None and 'error' in undo(dialogs, third)
        assert tagged(core, tag) == before | {close.id, closer.id}
    opened(dialogs, lambda: TagSuggestions(core, tag.id, window).exec(), check)


def test_undo_goes_away_when_the_tag_is_deleted_or_nothing_was_new(window_factory, core, library):
    window = window_factory()
    dialogs, tag, close, closer = window.web_host.dialogs, library['tag'], library['close'], library['closer']

    def check():
        act(dialogs, 'suggest', selected=str(tag.id))
        settled(dialogs)
        # 창이 보인 뒤 다른 길로 이미 붙은 영상은 이번에 붙인 것이 아니다.
        core.add_video_tag(closer.id, tag.name)
        act(dialogs, 'attach', members=[str(closer.id)])
        assert undo_offer(dialogs) is None
        assert state(dialogs)['information'] == '고른 영상에 이미 태그가 붙어 있습니다.'
        settled(dialogs)
        act(dialogs, 'attach', members=[str(close.id)])
        assert undo_offer(dialogs) is not None
        act(dialogs, 'close')
        wait_for(lambda: undo_notice(window, IN_DIALOG) is not None)
        # 태그와 상관없는 창(이름 변경)에는 끼어들지 않는다.
        act(dialogs, 'rename', selected=str(tag.id))
        wait_for(lambda: js(window, "!!document.querySelector('[data-dialog-body=\"tag-rename\"]')"))
        assert undo_offer(dialogs) is not None and undo_notice(window, IN_DIALOG) is None
        act(dialogs, 'close')
        act(dialogs, 'delete', selected=str(tag.id))
        act(dialogs, 'confirm')
        assert undo_offer(dialogs) is None
    opened(dialogs, lambda: TagManager(core, window).exec(), check)


def dismiss_button(video):
    return f"""document.querySelector('button[aria-label={json.dumps(video.title + ' 제안 거절', ensure_ascii=False)}]')"""


def test_dismissing_a_card_removes_it_at_once_and_it_does_not_come_back(window_factory, core, library):
    window = window_factory()
    dialogs, tag, close, closer = window.web_host.dialogs, library['tag'], library['close'], library['closer']
    # 켤 때 한 번 라이브러리 격자로 가는 초점이 창을 연 뒤에 늦게 오면 아래 초점 확인을 덮는다.
    wait_for(lambda: js(window, "document.activeElement.id") == 'library-grid')

    def check():
        act(dialogs, 'suggest', selected=str(tag.id))
        settled(dialogs)
        wait_for(lambda: len(js(window, CARDS)) == 2)
        # 브리지 경계: 보이지 않은 영상과 문자열이 아닌 ID는 거절하지 못한다.
        assert refused(dialogs, 'dismiss', member=str(library['far'].id))
        assert refused(dialogs, 'dismiss', member=close.id)
        assert refused(dialogs, 'dismiss')
        # 두 번 누름의 뒤쪽 누름은 그 자리로 밀려온 다음 카드를 거절하지 않는다.
        js(window, f"""({dismiss_button(closer)}.dispatchEvent(new MouseEvent('click', {{ bubbles: true, detail: 2 }})), true)""")
        js(window, f"(b => {{ b.focus(); b.click(); return true }})({dismiss_button(closer)})")
        wait_for(lambda: js(window, CARDS) == [[close.id, 'false']])
        # 초점은 다음 카드의 체크박스로 간다.
        wait_for(lambda: js(window, "document.activeElement.getAttribute('aria-label')") == close.title)
        assert core.video_tags(closer.id) == () and not core.video(closer.id).excluded
        assert shown_ids(settled(dialogs)) == [close.id]
        # 거절한 영상은 고른 수에도 들지 않고, 붙이지도 못한다.
        assert refused(dialogs, 'attach', members=[str(closer.id)])
        act(dialogs, 'close')
        wait_for(lambda: js(window, CARDS) == [])
        act(dialogs, 'suggest', selected=str(tag.id))
        assert shown_ids(settled(dialogs)) == [close.id]
        wait_for(lambda: js(window, CARDS) == [[close.id, 'false']])
        js(window, f"({dismiss_button(close)}.click(), true)")
        wait_for(lambda: NOT_FOUND in dialog_text(window))
        assert settled(dialogs)['suggestions']['empty'] == NOT_FOUND
    opened(dialogs, lambda: TagManager(core, window).exec(), check)


def test_undoing_a_batch_does_not_bring_back_a_dismissed_card(window_factory, core, library):
    window = window_factory()
    dialogs, tag, close, closer = window.web_host.dialogs, library['tag'], library['close'], library['closer']

    def check():
        settled(dialogs)
        act(dialogs, 'attach', members=[str(close.id)])
        offer = undo_offer(dialogs)['id']
        # 다시 찾기가 끝나기 전에 거절해도, 늦게 온 결과가 그 영상을 되살리지 않는다.
        assert [v['id'] for v in act(dialogs, 'dismiss', member=str(closer.id))['suggestions']['videos']] == []
        assert undo_offer(dialogs)['id'] == offer
        assert shown_ids(settled(dialogs)) == []
        assert 'error' not in undo(dialogs, offer)
        assert shown_ids(settled(dialogs)) == [close.id]
    opened(dialogs, lambda: TagSuggestions(core, tag.id, window).exec(), check)


def test_library_chip_opens_suggestions_for_the_one_tag_condition(window_factory, core, library):
    tag, closer = library['tag'], library['closer']
    core.set_auto_subtitle_rule(tag_id=tag.id)
    core.save_library_view_options({**core.library_view_options(), 'tags': [tag.id]})
    window = window_factory()
    dialogs, page = window.web_host.dialogs, window.library_page
    chip = """Array.from(document.querySelectorAll('[aria-label="적용한 검색 조건"] button'))
        .find(b => b.textContent === '비슷한 영상 제안')"""
    wait_for(lambda: js(window, f'!!({chip})'))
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


BANNER = '[data-page="library"] [aria-label="비슷한 영상 제안 알림"]'


def banner(window):
    """라이브러리에 보이는 배너 문구. 없으면 None."""
    return js(window, f"(document.querySelector('{BANNER} p')?.textContent ?? null)")


def click_banner(window, label):
    js(window, f"""(b => {{ b.focus(); b.click(); return true }})([...document.querySelectorAll('{BANNER} button')]
        .find(b => (b.getAttribute('aria-label') ?? b.textContent) === {json.dumps(label, ensure_ascii=False)}))""")


CLOSE_BANNER = '비슷한 영상 제안 알림 닫기'


def edit_tags(window, video, *steps):
    """라이브러리에서 영상을 골라 태그 편집을 열고 steps((작업, 입력) 쌍)를 한 뒤 닫는다."""
    dialogs, page = window.web_host.dialogs, window.library_page
    page.selected_id = video.id

    def run():
        for action, payload in steps:
            act(dialogs, action, **payload)
    opened(dialogs, page.edit_video_tags, run)
    wait_for(lambda: page.suggestion_banner.search is None)


@pytest.fixture
def half_tagged(core, tmp_path):
    """장면 색인이 끝난 닮은 영상 넷과 닮지 않은 하나. 첫 영상에만 바다가 붙어 있다."""
    *alike, far = add_videos(core, tmp_path, 5)
    for video, score in zip(alike, (1.0, 0.99, 0.98, 0.97)):
        index(core, video, [toward(score)] * 3)
    index(core, far, [axis(3)] * 3)
    return core.add_video_tag(alike[0].id, '바다'), alike, far


def test_the_second_example_brings_a_quiet_banner_that_opens_the_window(window_factory, core, half_tagged):
    tag, (_, second, *left), far = half_tagged
    window = window_factory()
    dialogs, page = window.web_host.dialogs, window.library_page
    wait_for(lambda: js(window, "document.querySelectorAll('#library-grid [role=gridcell]').length") == 5)
    place = "(r => [r.top, r.height])(document.getElementById('library-grid').getBoundingClientRect())"
    before = js(window, place)
    edit_tags(window, far, ('add', dict(name='하늘')))
    assert banner(window) is None and json.loads(page.bridge.snapshot())['suggestion'] is None
    edit_tags(window, second, ('add', dict(name='바다')))
    wait_for(lambda: banner(window) == '#바다 태그와 비슷한 영상 2편 제안')
    # 생겨도 격자는 밀리지 않고, 웹이 다시 읽어도 남는다.
    assert js(window, place) == before
    assert json.loads(page.bridge.snapshot())['suggestion'] == dict(tag=tag.id, name='바다', count=2)
    seen = []

    def check():
        seen.append((state(dialogs)['kind'], shown_ids(settled(dialogs))))
    opened(dialogs, lambda: click_banner(window, '보기'), check)
    assert seen == [('tag-suggestions', [video.id for video in left])]
    # 열어 봤으니 거둔다. 닫은 것은 아니라 태그를 또 붙이면 다시 알린다.
    wait_for(lambda: banner(window) is None)
    edit_tags(window, left[0], ('add', dict(name='바다')))
    wait_for(lambda: banner(window) == '#바다 태그와 비슷한 영상 1편 제안')


def test_no_banner_without_candidates_or_a_new_attachment(window_factory, core, half_tagged):
    tag, (first, second, *_), far = half_tagged
    window = window_factory()
    page = window.library_page
    # 떼어 낸 태그와 이미 붙은 태그는 붙인 것이 아니다.
    core.add_video_tag(second.id, tag.name)
    page.refresh()
    edit_tags(window, second, ('add', dict(name='바다')))
    assert page.suggestion_banner.offer is None
    edit_tags(window, far, ('add', dict(name='바다')), ('remove', dict(selected=str(tag.id))))
    assert page.suggestion_banner.offer is None
    # 남은 영상과 닮지 않은 예시 둘이라 후보가 없다.
    core.add_video_tag(far.id, '따로')
    edit_tags(window, first, ('add', dict(name='따로')))
    assert page.suggestion_banner.offer is None and banner(window) is None


def test_a_closed_banner_stays_away_until_a_new_example(window_factory, core, half_tagged):
    tag, (first, second, third, fourth), _ = half_tagged
    window = window_factory()
    dialogs, page = window.web_host.dialogs, window.library_page
    edit_tags(window, second, ('add', dict(name='바다')))
    wait_for(lambda: banner(window) is not None)
    click_banner(window, CLOSE_BANNER)
    wait_for(lambda: banner(window) is None)
    # 초점이 사라진 단추에서 body로 빠지지 않고 페이지로 돌아온다.
    wait_for(lambda: js(window, "!!document.activeElement.closest('[data-page=\"library\"]')"))
    edit_tags(window, second, ('remove', dict(selected=str(tag.id))))
    edit_tags(window, second, ('add', dict(name='바다')))
    assert page.suggestion_banner.offer is None
    # 직접 여는 길은 그대로다.
    seen = []
    opened(dialogs, lambda: page.suggest_similar(tag.id), lambda: seen.extend(shown_ids(settled(dialogs))))
    assert seen == [third.id, fourth.id]
    edit_tags(window, third, ('add', dict(name='바다')))
    wait_for(lambda: banner(window) == '#바다 태그와 비슷한 영상 1편 제안')
    # 늦게 온 닫기나 다른 태그의 닫기는 지금 배너를 닫지 않는다.
    assert json.loads(page.bridge.closeSuggestion(tag.id + 1)) == {'ok': True}
    assert page.suggestion_banner.offer is not None


def test_a_shown_banner_follows_later_changes(window_factory, core, half_tagged):
    tag, (_, second, third, fourth), _ = half_tagged
    window = window_factory()
    page = window.library_page
    edit_tags(window, second, ('add', dict(name='바다')))
    wait_for(lambda: banner(window) == '#바다 태그와 비슷한 영상 2편 제안')
    core.exclude_video(third.id)
    core.rename_tag(tag.id, '동해')
    page.refresh()
    wait_for(lambda: banner(window) == '#동해 태그와 비슷한 영상 1편 제안')
    core.delete_tag(tag.id)
    page.refresh()
    wait_for(lambda: banner(window) is None)


def test_the_last_attached_tag_is_offered_first(window_factory, core, half_tagged):
    _, (first, second, *_), _ = half_tagged
    core.add_video_tag(first.id, '여름')
    window = window_factory()
    edit_tags(window, second, ('add', dict(name='바다')), ('add', dict(name='여름')), ('add', dict(name='처음')))
    wait_for(lambda: banner(window) == '#여름 태그와 비슷한 영상 2편 제안')


def test_quitting_while_the_banner_is_searching_cancels_it(window_factory, core, half_tagged, monkeypatch):
    _, (_, second, *_), _ = half_tagged
    window = window_factory()
    dialogs, page, held = window.web_host.dialogs, window.library_page, Held()
    monkeypatch.setattr(core, 'suggestion_offer', lambda tags, *, cancelled: held(tags, progress=lambda *_: None, cancelled=cancelled))
    page.selected_id = second.id
    opened(dialogs, page.edit_video_tags, lambda: act(dialogs, 'add', name='바다'))
    started = time.monotonic()
    window.wait_for_database_workers()
    assert held.cancelled_seen.is_set() and time.monotonic() - started < 10


FOLDER_ONLY = 'document.querySelector(\'[data-dialog-frame] [role="checkbox"][aria-label="현재 폴더만"]\')'


def test_current_folder_only_narrows_the_candidates_and_back(window_factory, core, tmp_path):
    root = tmp_path / '영상'
    places = {'예시1': '', '예시2': '', '바깥': '', '안': '여행', '깊은 곳': '여행/제주', '빈 곳': '기타'}
    for name, folder in places.items():
        video_file(root / folder, f'{name}.mkv', name.encode())
    core.add_watched_folder(root)
    core.scan()
    videos = {video.title: video for video in core.videos()}
    assert set(videos) == set(places)
    for name, scene in (('예시1', axis(0)), ('예시2', axis(0)), ('바깥', toward(0.99)), ('안', toward(0.97)),
                        ('깊은 곳', toward(0.98)), ('빈 곳', axis(3))):
        index(core, videos[name], [scene] * 3)
    tag = core.create_tag('바다')
    core.attach_tag_to_videos(tag.id, [videos['예시1'].id, videos['예시2'].id])
    everywhere = [videos[name].id for name in ('바깥', '깊은 곳', '안')]
    inside = everywhere[1:]
    window = window_factory()
    dialogs, page = window.web_host.dialogs, window.library_page
    folders = {node['name']: node['id'] for node in page.index.folders}

    def whole_library():
        assert shown_ids(settled(dialogs)) == everywhere
        wait_for(lambda: len(js(window, CARDS)) == 3)
        assert js(window, f'{FOLDER_ONLY} === null')
    opened(dialogs, lambda: page.suggest_similar(tag.id), whole_library)

    page.set_view({**page.options, 'folder': folders['여행']})

    def travel():
        data = settled(dialogs)
        assert shown_ids(data) == everywhere
        assert (data['suggestions']['folder'], data['suggestions']['folder_only']) == ('여행', False)
        wait_for(lambda: len(js(window, CARDS)) == 3)
        js(window, f"(document.querySelector('[data-suggestion=\"{videos['바깥'].id}\"] [role=\"checkbox\"]').click(), true)")
        js(window, f'({FOLDER_ONLY}.click(), true)')
        wait_for(lambda: js(window, CARDS) == [[vid, 'false'] for vid in inside])
        assert '후보 2편 · 0편 고름' in dialog_text(window)
        # 좁힌 동안 가려진 영상은 붙이지 못하고, 붙인 뒤 다시 찾아도 좁힌 채다.
        assert refused(dialogs, 'attach', members=[str(videos['바깥'].id)])
        act(dialogs, 'attach', members=[str(videos['안'].id)])
        assert shown_ids(settled(dialogs)) == [videos['깊은 곳'].id]
        wait_for(lambda: len(js(window, CARDS)) == 1)
        js(window, f'({FOLDER_ONLY}.click(), true)')
        wait_for(lambda: js(window, CARDS) == [[videos['바깥'].id, 'true'], [videos['깊은 곳'].id, 'false']])
        assert refused(dialogs, 'scope', folder_only='true')
    opened(dialogs, lambda: page.suggest_similar(tag.id), travel)

    page.set_view({**page.options, 'folder': folders['기타']})

    def other():
        settled(dialogs)
        data = act(dialogs, 'scope', folder_only=True)
        assert data['suggestions']['videos'] == []
        assert data['suggestions']['empty'] == '‘기타’ 폴더에는 없습니다. ‘현재 폴더만’을 끄면 라이브러리 전체에서 찾은 2편이 보입니다.'
        wait_for(lambda: '‘기타’ 폴더에는 없습니다.' in dialog_text(window))
        js(window, f'({FOLDER_ONLY}.click(), true)')
        wait_for(lambda: len(js(window, CARDS)) == 2)
    opened(dialogs, lambda: page.suggest_similar(tag.id), other)

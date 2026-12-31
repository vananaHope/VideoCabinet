"""웹 공개 브리지로 재생·복습과 검색 상태 보존을 검증한다."""
from datetime import datetime
import json
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from test_web_library_data import core  # noqa: F401
from test_web_library_page import window_factory  # noqa: F401
from test_library_return_ui import Player
from test_reel import mark
from my_video_manager.core import Command, CommandType
from my_video_manager.search import SceneSearch, SearchResponse, SearchResult
from my_video_manager.web_search_data import matched_parts
from my_video_manager.search_matching import match_spans
from qt_wait import wait_for


class ReelPlayer(Player):
    def seek_to(self, position, *, resume=False):
        self.seek = position

    def playback_options(self):
        return None


def state(value):
    """보낸 페이지 상태. 세대(#265)는 전송 순서 정보라 비교에서 뺀다."""
    data = json.loads(value)
    data.pop('generation')
    return data


def snapshot(page):
    return state(page.bridge.snapshot())


def scenes_answered(page):
    wait_for(lambda: not snapshot(page)['scenes']['preparing'])
    return snapshot(page)


def choose(page, action, index):
    data = snapshot(page)
    key = data['results'][index]['key'] if 0 <= index < len(data['results']) else ''
    return json.loads(getattr(page.bridge, action)(key))


def test_reel_play_uses_web_filter_without_populating_hidden_qt_list(window_factory, core):
    video = core.videos()[0]
    mark(core, video, 10, 15)
    selected = mark(core, video, 30, 35)
    tag = core.add_highlight_tag(selected.id, '선택 태그')
    window = window_factory()
    window.player_factory = ReelPlayer
    window.navigate_web_tab('reel')
    page = window.web_host.controllers['reel']
    page.bridge.filter(tag.id)
    page.bridge.play(0)
    QApplication.processEvents()
    assert core.reel_playback.entry.highlight.id == selected.id
    assert window.pages.count() == 2


def test_reel_navigation_and_playback_return_read_entries_once(window_factory, core, monkeypatch):
    mark(core, core.videos()[0], 10, 15)
    window = window_factory()
    window.player_factory = ReelPlayer
    calls = []
    original = core.reel_entries
    monkeypatch.setattr(core, 'reel_entries', lambda *args: (calls.append(args), original(*args))[1])
    window.navigate_web_tab('reel')
    assert len(calls) == 1
    window.web_host.controllers['reel'].bridge.play(0)
    QApplication.processEvents()
    calls.clear()
    window.back_to_list()
    assert len(calls) == 1
    window.play_video(core.videos()[0].id)
    calls.clear()
    window.back_to_list()
    assert len(calls) == 1


@pytest.mark.parametrize('tab,action,args', [('reel', 'refresh', ()), ('reel', 'filter', (0,)), ('search', 'find', ('Python',))])
def test_result_changes_have_one_data_message_and_small_ack(window_factory, core, tab, action, args):
    core.prepare_search()
    window = window_factory()
    window.navigate_web_tab(tab)
    page = window.web_host.controllers[tab]
    changes = []
    page.bridge.changed.connect(changes.append)
    assert json.loads(getattr(page.bridge, action)(*args)) == {'ok': True}
    assert len(changes) == 1
    assert state(changes[0]) == snapshot(page)


def test_reel_filter_selection_missing_and_current_keys(window_factory, core):
    window = window_factory()
    window.navigate_web_tab('reel')
    page = window.web_host.controllers['reel']
    assert 'Insert' in snapshot(page)['emptyDescription']
    bindings = {row.command: row.keys for row in core.key_bindings()}
    bindings[Command(CommandType.POINT_HIGHLIGHT)] = ('F7',)
    core.save_key_bindings(bindings)
    window.reel.refresh_guidance()
    assert 'F7' in snapshot(page)['emptyDescription']
    bindings[Command(CommandType.POINT_HIGHLIGHT)] = ('Insert',)
    core.save_key_bindings(bindings)
    first, second = core.videos()[:2]
    h1, h2 = mark(core, first, 10, 20), mark(core, second, 30)
    tag = core.add_highlight_tag(h2.id, '복습')
    page.bridge.refresh()
    assert len(snapshot(page)['entries']) == 2
    page.bridge.select(h2.id)
    page.bridge.refresh()
    assert snapshot(page)['selectedId'] == h2.id
    page.bridge.filter(tag.id)
    assert [e['id'] for e in snapshot(page)['entries']] == [h2.id]
    assert 'error' in json.loads(page.bridge.play(h1.id))
    for location in second.locations:
        location.path.unlink()
    core.scan()
    page.bridge.refresh()
    assert snapshot(page)['entries'][0]['missing']
    assert 'error' in json.loads(page.bridge.play(h2.id))
    core.delete_tag(tag.id)
    page.bridge.refresh()
    assert snapshot(page)['tagId'] == 0


@pytest.mark.parametrize('page_ready', [False, True])
def test_reel_reuses_playback_auto_advance_repeat_and_records_only_revisit(window_factory, core, page_ready):
    video = core.videos()[0]
    first, second = mark(core, video, 10, 15), mark(core, video, 30, 35)
    window = window_factory()
    window.player_factory = ReelPlayer
    window.navigate_web_tab('reel')
    page = window.web_host.controllers['reel']
    if page_ready:
        # 웹 시작 중에는 첫 조회가 복귀와 겹쳐 오래된 복습 시각을 가려 준다.
        wait_for(lambda: 'reel' in window.web_host._ready_pages)
        page.bridge.refresh()
        assert not page.outdated and all(e['lastRevisitedAt'] is None for e in snapshot(page)['entries'])
    assert json.loads(page.bridge.play(0)) == {'ok': True}
    assert 'error' in json.loads(page.bridge.play(0))
    QApplication.processEvents()
    assert core.reel_playback.entry.highlight.id == first.id
    assert window.pages.currentWidget() is window.playback_page
    core.execute_highlight_command(Command(CommandType.TOGGLE_REEL_REPEAT))
    core.playback.report(15)
    core.advance_reel_if_due()
    window.reel.sync()
    assert core.reel_playback.entry.highlight.id == first.id
    core.execute_highlight_command(Command(CommandType.TOGGLE_REEL_REPEAT))
    core.playback.report(15)
    core.advance_reel_if_due()
    window.reel.sync()
    assert core.reel_playback.entry.highlight.id == second.id
    core.playback.report(35)
    core.advance_reel_if_due()
    window.reel.sync()
    wait_for(lambda: not window.web_host.return_pending)
    assert window.pages.currentWidget() is window.web_host
    assert window.web_host.active_tab == 'reel'
    # #232: 마지막 복습은 시간대가 붙은 ISO 시각으로 넘기고 모양은 화면이 만든다.
    assert all(entry.last_revisited_at for entry in core.reel_entries())
    assert all(datetime.fromisoformat(e['lastRevisitedAt']).tzinfo for e in snapshot(page)['entries'])
    assert snapshot(page)['status'] == '모아보기를 마쳤습니다. 다시 재생할 하이라이트를 고르세요.'
    assert core.viewings(video.id) == ()
    page.bridge.play(second.id)
    QApplication.processEvents()
    assert snapshot(page)['status'] == ''
    assert core.reel_playback.entry.highlight.id == second.id
    window.back_to_list()
    assert snapshot(page)['selectedId'] == second.id
    assert window.web_host.active_tab == 'reel'


@pytest.mark.parametrize('action', ['refresh', 'filter', 'tab-return'])
def test_reel_completion_status_clears_on_list_update(window_factory, core, action):
    highlight = mark(core, core.videos()[0], 10, 15)
    tag = core.add_highlight_tag(highlight.id, '복습')
    window = window_factory()
    window.player_factory = ReelPlayer
    window.navigate_web_tab('reel')
    page = window.web_host.controllers['reel']
    page.bridge.play(0)
    QApplication.processEvents()
    changes = []
    page.bridge.changed.connect(lambda value: changes.append(json.loads(value)))
    core.playback.report(15)
    core.advance_reel_if_due()
    window.reel.sync()
    completed = '모아보기를 마쳤습니다. 다시 재생할 하이라이트를 고르세요.'
    assert snapshot(page)['status'] == completed
    assert changes[-1]['status'] == completed
    assert sum(change['status'] == completed for change in changes) == 1
    window.reel.sync()
    assert sum(change['status'] == completed for change in changes) == 1

    if action == 'tab-return':
        window.navigate_web_tab('library')
        window.navigate_web_tab('reel')
    elif action == 'filter':
        page.bridge.filter(tag.id)
    else:
        page.bridge.refresh()
    assert snapshot(page)['status'] == ''
    assert changes[-1]['status'] == ''
    assert len(snapshot(page)['entries']) == 1


def test_search_scene_return_keeps_query_results_selection_and_playlist(window_factory, core):
    video = core.videos()[0]
    h = mark(core, video, 12.125)
    core.update_highlight(h.id, start=h.start, end=None, note='Python 장면')
    core.prepare_search()
    window = window_factory()
    window.player_factory = Player
    window.show_search()
    page = window.web_host.controllers['search']
    page.bridge.find('Python')
    data = scenes_answered(page)
    index = next(i for i, r in enumerate(data['results']) if r['start'] == 12.125)
    choose(page, 'select', index)
    expected = snapshot(page)
    assert choose(page, 'play', index) == {'ok': True}
    QApplication.processEvents()
    assert core.playback.position == 12.125
    assert window.playback_list == tuple(dict.fromkeys(r['videoId'] for r in data['results']))
    assert core.playback_source_name == '검색 결과'
    window.back_to_list()
    wait_for(lambda: not window.web_host.return_pending)
    assert window.pages.currentWidget() is window.web_host and window.web_host.active_tab == 'search'
    assert snapshot(page) == expected
    window.navigate_web_tab('library')
    window.navigate_web_tab('search')
    assert snapshot(page) == expected


@pytest.mark.parametrize('suffix,language,label', [('.ko.srt', 'ko', '한국어'), ('.srt', None, '언어 모름')])
def test_external_search_scene_language_and_return(window_factory, core, suffix, language, label):
    video = core.videos()[0]
    video.locations[0].path.with_suffix(suffix).write_text(
        '1\n00:00:12,125 --> 00:00:15,000\n외부 장면', encoding='utf-8')
    core.scan()
    core.prepare_search()
    window = window_factory()
    window.player_factory = Player
    window.show_search()
    page = window.web_host.controllers['search']
    page.bridge.find('외부장면')
    expected = scenes_answered(page)
    result, = expected['results']
    assert (result['source'], result['language'], result['languageLabel']) == ('외부 자막', language, label)
    assert [p['text'] for p in result['text'] if p['matched']] == ['외부 장면']
    assert choose(page, 'play', 0) == {'ok': True}
    QApplication.processEvents()
    assert core.playback.position == 12.125
    window.back_to_list()
    assert window.web_host.active_tab == 'search'
    assert snapshot(page) == expected


def text_rows(page):
    return [(result['source'], ''.join(part['text'] for part in result['text']))
            for result in snapshot(page)['results'] if result['group'] == 'text']


def reopen_search(window):
    window.navigate_web_tab('library')
    window.web_host.content_changed()
    window.navigate_web_tab('search')


def test_searching_the_same_query_again_keeps_the_shown_order_adds_new_and_drops_gone_text_results(
        window_factory, core):
    first, second, third = core.videos()
    notes = [mark(core, first, start) for start in (10, 20, 30)]
    for highlight, text in zip(notes, ('찾기 하나', '찾기 둘', '찾기 셋')):
        core.update_highlight(highlight.id, start=highlight.start, end=None, note=text)
    core.prepare_search()
    window = window_factory()
    window.show_search()
    page = window.web_host.controllers['search']
    page.bridge.find('찾기')
    scenes_answered(page)
    assert text_rows(page) == [('메모', '찾기 하나'), ('메모', '찾기 둘'), ('메모', '찾기 셋')]
    choose(page, 'select', 2)

    core.update_highlight(notes[0].id, start=notes[0].start, end=None, note='다른 글')
    core.update_highlight(notes[1].id, start=25, end=None, note='고친 찾기 둘')
    core.add_video_tag(second.id, '찾기 태그')
    reopen_search(window)
    assert text_rows(page) == [('메모', '고친 찾기 둘'), ('메모', '찾기 셋'), ('태그', '찾기 태그')]
    assert snapshot(page)['selectedIndex'] == 1

    core.exclude_video(first.id)
    reopen_search(window)
    assert text_rows(page) == [('태그', '찾기 태그')] and snapshot(page)['selectedIndex'] == 0


def test_text_results_pushed_out_of_the_limit_stay_listed_when_the_same_query_is_searched_again(window_factory, core):
    from my_video_manager.search import SEARCH_LIMIT

    first = core.videos()[0]
    first.locations[0].path.with_suffix('.ko.srt').write_text('\n\n'.join(
        f'{n + 1}\n00:{n // 60:02}:{n % 60:02},000 --> 00:{n // 60:02}:{n % 60:02},900\n찾기 줄 {n}'
        for n in range(SEARCH_LIMIT)), encoding='utf-8')
    core.scan()
    core.prepare_search()
    window = window_factory()
    window.show_search()
    page = window.web_host.controllers['search']
    page.bridge.find('찾기')
    scenes_answered(page)
    before = text_rows(page)
    assert len(before) == SEARCH_LIMIT and not snapshot(page)['truncated']

    core.add_video_tag(first.id, '찾기 태그')
    assert core.search('찾기').truncated
    reopen_search(window)
    assert text_rows(page) == before and snapshot(page)['truncated']


def test_scenes_of_a_video_that_left_the_library_leave_the_list_while_older_scenes_keep_their_order(
        window_factory, core, monkeypatch):
    first, second, third = core.videos()
    core.prepare_search()
    scenes = [SearchResult(video.id, video.title, 'scene', '', 30.0) for video in (first, second)]
    answer_scene_searches_at_once(core, monkeypatch, scenes)
    window = window_factory()
    window.show_search()
    page = window.web_host.controllers['search']
    page.bridge.find('바다')
    listed = lambda: [r['videoId'] for r in snapshot(page)['results'] if r['group'] == 'scene']
    assert listed() == [first.id, second.id]
    choose(page, 'select', 1)

    core.exclude_video(first.id)
    reopen_search(window)
    page.poll_scenes()
    assert listed() == [second.id] and snapshot(page)['selectedIndex'] == 0

    core.restore_video(first.id)
    scenes[:] = [SearchResult(third.id, third.title, 'scene', '', 5.0), *scenes]
    reopen_search(window)
    assert listed() == [second.id, third.id, first.id] and snapshot(page)['selectedIndex'] == 0


@pytest.mark.parametrize('source', ['transcript', 'translation'])
def test_original_and_translation_results_do_not_gain_language_chip(source):
    from my_video_manager.web_search_data import result_data

    result = result_data(SearchResult(1, '영상', source, '자막', 1, False), '자막')
    assert result['languageLabel'] is None


def test_search_preparing_empty_no_results_limit_and_missing(window_factory, core, monkeypatch):
    core.prepare_search()
    window = window_factory()
    window.show_search()
    page = window.web_host.controllers['search']
    page.bridge.find('')
    assert snapshot(page)['state'] == 'empty'
    page.bridge.find('없는낱말')
    assert snapshot(page)['state'] == 'no-results'
    page.preparation = SimpleNamespace(ready=lambda: False)
    page.bridge.find('장면')
    assert snapshot(page)['state'] == 'preparing'
    assert page.timer.isActive()
    window.navigate_web_tab('library')
    assert not page.timer.isActive()
    page.preparation = SimpleNamespace(ready=lambda: True)
    monkeypatch.setattr(core, 'search', lambda query: SearchResponse(tuple(
        SearchResult(1, '영상', 'note', '장면', number, True) for number in range(500)), True))
    window.show_search()
    data = snapshot(page)
    assert len(data['results']) == 500 and data['truncated']
    assert data['limit'] == 500
    assert 'error' in choose(page, 'play', 0)
    assert core.playback.session is None
    assert 'error' in choose(page, 'select', 500)


@pytest.mark.parametrize('text,query,match', [
    ('앞 Hello World 뒤', 'helloworld', 'Hello World'),
    ('앞 ＡＢＣ 뒤', 'abc', 'ＡＢＣ'), ('앞 Straße 뒤', 'strasse', 'Straße'),
    ('앞 가 뒤', '가', '가'), ('😀 <장면>', '장면', '장면'),
])
def test_web_search_highlight_preserves_normalized_match_and_literal_markup(text, query, match):
    parts = matched_parts(text, query)
    assert ''.join(p['text'] for p in parts) == text
    assert [p['text'] for p in parts if p['matched']] == [match]


@pytest.mark.parametrize('text,query,expected', [
    ('😀 <장면>', '장면', [(3, 5)]),
    ('Straße', 's', [(0, 1), (4, 5)]),
    ('가나', '가나', [(0, 4)]),
    ('e\u0301 & <Ｅ>', 'é', [(0, 2)]),
    ('👩\u200d💻 장면 장 면', '장면', [(4, 6), (7, 10)]),
    ('한글', ' ', []),
])
def test_shared_match_spans_are_original_slices_and_web_parts_stay_equivalent(text, query, expected):
    assert match_spans(text, query) == expected
    parts = matched_parts(text, query)
    assert ''.join(part['text'] for part in parts) == text
    assert [part['text'] for part in parts if part['matched']] == [text[start:end] for start, end in expected]


def test_dismissed_reel_completion_reappears_after_next_web_play(window_factory, core):
    # 완료 안내를 닫은 뒤 같은 하이라이트를 다시 끝까지 보면, 같은 완료 문구라도 새 완료로 다시 보인다(#134 R2).
    from test_web_statistics import wait_for

    class OptionsPlayer(ReelPlayer):
        def playback_options(self):
            return (1, True)

    mark(core, core.videos()[0], 10, 15)
    window = window_factory()
    window.player_factory = OptionsPlayer
    window.navigate_web_tab('reel')
    host = window.web_host

    def js(source):
        result = []
        host.engine_page.runJavaScript(source, result.append)
        wait_for(lambda: bool(result))
        return result[0]

    success = "document.querySelectorAll('main[aria-label=\"하이라이트 모아보기\"] [data-slot=notice][data-tone=success]').length"

    def complete_from_web():
        wait_for(lambda: js("[...document.querySelectorAll('button')].some(b => b.textContent === '처음부터 차례 재생' && !b.disabled)"))
        js("[...document.querySelectorAll('button')].find(b => b.textContent === '처음부터 차례 재생').click()")
        wait_for(lambda: core.reel_playback is not None and window.pages.currentWidget() is window.playback_page)
        core.playback.report(15)
        core.advance_reel_if_due()
        window.reel.sync()
        wait_for(lambda: not host.return_pending)
        assert window.pages.currentWidget() is host

    complete_from_web()
    wait_for(lambda: js(success) == 1)
    js("document.querySelector('main[aria-label=\"하이라이트 모아보기\"] [data-tone=success] [aria-label=\"안내 닫기\"]').click()")
    wait_for(lambda: js(success) == 0)
    # 완료 복귀는 빈 상태와 완료 상태를 연달아 보낸다. 두 메시지가 한 번에 도착하면 화면은 빈 상태를 보지 못한다.
    # 그 경합을 고정하려고 두 번째 완료에서는 빈 상태 전송을 막고, 같은 완료 문구만 다시 보낸다.
    page = host.controllers['reel']
    original = page.refresh_guidance
    page.refresh_guidance = lambda: original() if page.status else None
    complete_from_web()
    wait_for(lambda: js(success) == 1)


def answer_scene_searches_at_once(core, monkeypatch, scenes):
    indexed, found = {'value': 1}, {'value': SceneSearch()}

    def request(query, *, refresh=False):
        found['value'] = SceneSearch(query, tuple(scenes) if query.strip() and indexed['value'] else (),
                                     indexed=indexed['value'], model_ready=True)

    monkeypatch.setattr(core, 'request_scene_search', request)
    monkeypatch.setattr(core, 'scene_search_state', lambda: found['value'])
    return indexed


def scene_starts_and_indexed_count(page):
    data = snapshot(page)
    return [result['start'] for result in data['results'] if result['group'] == 'scene'], data['scenes']['indexed']


@pytest.mark.parametrize('next_step', ['find', 'poll'])
def test_scene_results_appear_right_after_the_first_index_on_a_new_find_or_on_the_poll(
        window_factory, core, monkeypatch, next_step):
    core.prepare_search()
    video = core.videos()[0]
    indexed = answer_scene_searches_at_once(
        core, monkeypatch, [SearchResult(video.id, video.title, 'scene', '', 30.0, False, score=0.2)])
    indexed['value'] = 0
    window = window_factory()
    window.show_search()
    page = window.web_host.controllers['search']
    page.bridge.find(video.title + ' ')
    assert scene_starts_and_indexed_count(page) == ([], 0)

    indexed['value'] = 1
    if next_step == 'find':
        page.bridge.find(video.title)
    else:
        page.poll_scenes()
    assert scene_starts_and_indexed_count(page) == ([30.0], 1)


def test_scene_results_follow_text_results_play_early_and_update_while_indexing(window_factory, core, monkeypatch):
    from dataclasses import replace
    from my_video_manager.scene_index import SCENE_RESULT_LIMIT, SceneIndexStatus

    core.prepare_search()
    video = core.videos()[0]
    scenes = [SearchResult(video.id, video.title, 'scene', '', 30.0, False, score=0.2)]
    indexed = answer_scene_searches_at_once(core, monkeypatch, scenes)
    status = {'value': SceneIndexStatus('indexing', video.title, 0.5, 1, device='gpu')}
    stopped = []
    monkeypatch.setattr(core, 'scene_index_status', lambda: status['value'])
    monkeypatch.setattr(core, 'stop_scene_index', lambda: stopped.append(True))
    window = window_factory()
    window.player_factory = Player
    window.show_search()
    page = window.web_host.controllers['search']
    assert page.scene_timer.isActive()
    page.bridge.find(video.title)
    data = snapshot(page)
    groups = [result['group'] for result in data['results']]
    assert groups[0] == 'text' and groups[-1] == 'scene' and groups.count('scene') == 1
    assert data['results'][-1]['source'] == '장면' and data['results'][-1]['start'] == 30.0
    assert data['scenes']['running'] and '50%' in data['scenes']['line'] and '남은 영상 1개' in data['scenes']['line']
    assert data['scenes']['device'] == 'GPU'
    status['value'] = replace(status['value'], device='cpu')
    page.poll_scenes()
    assert (snapshot(page)['scenes']['device'], snapshot(page)['scenes']['deviceNotice']) == ('CPU', '')
    status['value'] = replace(status['value'], gpu_failed=True)
    page.poll_scenes()
    assert (snapshot(page)['scenes']['device'], snapshot(page)['scenes']['deviceNotice']) == ('CPU', 'GPU를 쓸 수 없어 CPU로 진행 중')
    status['value'] = replace(status['value'], phase='waiting')
    page.poll_scenes()
    assert (snapshot(page)['scenes']['device'], snapshot(page)['scenes']['deviceNotice']) == ('', '')

    choose(page, 'select', 0)
    scenes.append(SearchResult(video.id, video.title, 'scene', '', 90.0, False, score=0.1))
    page.poll_scenes()
    data = snapshot(page)
    assert [r['start'] for r in data['results'] if r['group'] == 'scene'] == [30.0, 90.0]
    assert data['selectedIndex'] == 0 and len(data['results']) == len(groups) + 1

    assert json.loads(page.bridge.stopScenes()) == {'ok': True} and stopped == [True]
    status['value'] = SceneIndexStatus()
    page.poll_scenes()
    assert snapshot(page)['scenes'] == {'line': '장면 색인한 영상 1개', 'device': '', 'deviceNotice': '', 'failure': '', 'running': False, 'indexed': 1,
                                        'preparing': False, 'truncated': False, 'limit': SCENE_RESULT_LIMIT}

    changes = []
    page.bridge.changed.connect(changes.append)
    for fraction in (0.1, 0.2):
        status['value'] = SceneIndexStatus('download', fraction=fraction)
        page.poll_scenes()
    status['value'] = SceneIndexStatus('error', message='모델을 받지 못했습니다.')
    page.poll_scenes()
    page.poll_scenes()
    lines = [state(change)['scenes']['line'] for change in changes]
    assert len(lines) == 3 and '10%' in lines[0] and '20%' in lines[1] and '모델을 받지 못했습니다.' in lines[2]

    indexed['value'] = 0
    page.activated()
    page.bridge.find(video.title + ' ')
    data = snapshot(page)
    assert not [r for r in data['results'] if r['group'] == 'scene'] and data['scenes']['indexed'] == 0
    indexed['value'] = 1
    page.poll_scenes()
    data = snapshot(page)
    assert [r['start'] for r in data['results'] if r['group'] == 'scene'] == [30.0, 90.0]
    assert data['scenes']['indexed'] == 1

    # 장면은 2초마다 한 장이라 조금 앞에서 튼다.
    assert choose(page, 'play', len(data['results']) - 2) == {'ok': True}
    QApplication.processEvents()
    assert core.playback.position == 28.0
    window.back_to_list()
    wait_for(lambda: not window.web_host.return_pending)
    window.navigate_web_tab('library')
    assert not page.scene_timer.isActive()

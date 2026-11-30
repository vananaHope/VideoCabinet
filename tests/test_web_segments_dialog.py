"""오프닝·엔딩 구간 표시 창(웹 대화상자)의 값·저장·거부(#442)."""
import json

from my_video_manager.segments import SegmentKind, SegmentOrigin
from my_video_manager.web_dialogs_entries import SegmentsDialog
from test_playback_page_ui import app, window  # noqa: F401
from test_web_dialogs import act, state, within

OPENING, ENDING = SegmentKind.OPENING, SegmentKind.ENDING


def segments(data):
    return {entry['kind']: (entry['start'], entry['end']) for entry in data['values']['segments']}


def entries(opening=('', ''), ending=('', ''), follow=(False, False)):
    return [dict(kind='opening', start=opening[0], end=opening[1], follow=follow[0]),
            dict(kind='ending', start=ending[0], end=ending[1], follow=follow[1])]


def open_dialog(window, callback):
    core = window.core
    video_id = core.playback.session.video_id
    within(lambda: SegmentsDialog(core, video_id, window).exec(), window.web_host.dialogs, callback)
    return video_id


def raw_act(dialogs, action, **payload):
    return json.loads(dialogs.bridge.act(state(dialogs)['id'], action, json.dumps(payload)))


def test_dialog_shows_current_segments_position_and_saves_both_kinds(window):
    core, dialogs, seen = window.core, window.web_host.dialogs, []
    video_id = core.playback.session.video_id
    core.set_segment(video_id, OPENING, 10, 40.5)
    window.player.positions = [(33.25, False)]
    window.sync_position()

    def check():
        data = state(dialogs)
        seen.append(data)
        act(dialogs, 'save', segments=entries(('12', '41.125'), ('100', '120')))
    open_dialog(window, check)
    data = seen[0]
    assert (data['kind'], data['title']) == ('segments', '오프닝·엔딩 구간')
    assert segments(data) == {'opening': ('10', '40.5'), 'ending': ('', '')}
    assert [(row['label'], row['origin']) for row in data['segments']] == [('오프닝', '직접 정함'), ('엔딩', '')]
    assert (data['position'], data['maximum']) == (33.25, 120)
    assert '지금 위치 00:00:33.250' in data['description']
    assert [(s.kind, s.start, s.end) for s in core.segments(video_id)] == [(OPENING, 12, 41.125), (ENDING, 100, 120)]


def test_emptied_kind_is_cleared_and_half_filled_or_invalid_input_is_rejected(window):
    core, dialogs, errors = window.core, window.web_host.dialogs, []
    video_id = core.playback.session.video_id
    core.set_segment(video_id, OPENING, 10, 40)
    core.set_segment(video_id, ENDING, 100, 120)

    def check():
        for opening, ending in ((('50', '20'), ('', '')), (('10', ''), ('', '')), (('10', '40'), ('100', '130'))):
            errors.append(raw_act(dialogs, 'save', segments=entries(opening, ending))['error'])
        act(dialogs, 'save', segments=entries(('', ''), ('95', '120')))
    open_dialog(window, check)
    assert errors == ['오프닝: 끝은 시작보다 뒤여야 합니다.',
                      '오프닝의 시작과 끝을 모두 입력하거나 둘 다 비우세요.',
                      '엔딩: 구간은 0초부터 영상 길이(120.000초) 안이어야 합니다.']
    assert [(s.kind, s.start, s.end) for s in core.segments(video_id)] == [(ENDING, 95, 120)]


def test_dialog_closes_when_the_playback_ends(window):
    dialogs, seen = window.web_host.dialogs, []

    def check():
        seen.append(state(dialogs)['kind'])
        window.end_playback()
        dialogs.close_expired()
        seen.append(dialogs.active)
    open_dialog(window, check)
    assert seen == ['segments', False]


def applied(core, video_id):
    return [(s.kind, s.start, s.end, s.origin) for s in core.segments(video_id)]


def test_series_scope_applies_to_the_series_and_asks_before_changing_it(window):
    core, dialogs, seen = window.core, window.web_host.dialogs, []
    first, second = (video.id for video in core.videos())
    series = core.series_for_video(first)
    assert series is not None and series.video_ids == (first, second)

    def apply_new():
        data = state(dialogs)
        seen.append((data['series_label'], [entry['follow'] for entry in data['values']['segments']]))
        act(dialogs, 'save', series=True, segments=entries(('10', '40')))
    open_dialog(window, apply_new)
    assert seen == [(f'시리즈 전체 · {series.name}', [True, True])]
    assert applied(core, second) == [(OPENING, 10, 40, SegmentOrigin.SERIES)]

    def change_and_confirm():
        data = state(dialogs)
        seen.append(([row['origin'] for row in data['segments']], data['segments'][0]['series_start']))
        data = act(dialogs, 'save', series=True, segments=entries(('12', '41')))
        seen.append((data['confirm_title'], data['confirmation']))
        act(dialogs, 'confirm')
        seen.append(dialogs.active)
    open_dialog(window, change_and_confirm)
    assert seen[1] == (['시리즈에서 옴', ''], '10')
    assert seen[2][0] == '시리즈 구간 바꾸기' and '오프닝 구간을 바꾸면' in seen[2][1] and '다른 화 1개' in seen[2][1]
    assert seen[3] is False
    assert applied(core, second) == [(OPENING, 12, 41, SegmentOrigin.SERIES)]


def test_this_episode_only_sets_absent_direct_and_follow_per_kind(window):
    core, dialogs = window.core, window.web_host.dialogs
    first, second = (video.id for video in core.videos())
    core.apply_series_segments(first, {OPENING: (10, 40), ENDING: (100, 120)})

    def absent_and_direct():
        act(dialogs, 'save', series=False, segments=entries(('', ''), ('90', '110')))
    open_dialog(window, absent_and_direct)
    assert [(s.kind, s.origin) for s in core.segment_states(first)] == [
        (OPENING, SegmentOrigin.ABSENT), (ENDING, SegmentOrigin.DIRECT)]
    assert applied(core, second) == [(OPENING, 10, 40, SegmentOrigin.SERIES), (ENDING, 100, 120, SegmentOrigin.SERIES)]

    def follow_again():
        assert [row['origin'] for row in state(dialogs)['segments']] == ['이 화에는 없음', '직접 정함']
        act(dialogs, 'save', series=False, segments=entries(('10', '40'), ('100', '120'), follow=(True, True)))
    open_dialog(window, follow_again)
    assert applied(core, first) == [(OPENING, 10, 40, SegmentOrigin.SERIES), (ENDING, 100, 120, SegmentOrigin.SERIES)]


def test_absent_kind_stays_absent_when_saved_unchanged_without_a_series_segment(window):
    core, dialogs = window.core, window.web_host.dialogs
    first, second = (video.id for video in core.videos())
    core.apply_series_segments(first, {OPENING: (10, 40), ENDING: (100, 120)})
    core.mark_segment_absent(first, ENDING)
    core.apply_series_segments(second, {OPENING: (10, 40), ENDING: None})

    def save_unchanged():
        data = state(dialogs)
        act(dialogs, 'save', series=False, segments=data['values']['segments'])
    open_dialog(window, save_unchanged)
    assert [(s.kind, s.origin) for s in core.segment_states(first)][1] == (ENDING, SegmentOrigin.ABSENT)
    core.apply_series_segments(second, {OPENING: (10, 40), ENDING: (100, 120)})
    assert [s.kind for s in core.segments(first)] == [OPENING]


def test_auto_skip_choice_names_its_scope_and_is_saved(window):
    core, dialogs, seen = window.core, window.web_host.dialogs, []
    first, second = (video.id for video in core.videos())
    series = core.series_for_video(first)

    def turn_on():
        data = state(dialogs)
        seen.append((data['auto_skip_label'], data['values']['auto_skip']))
        act(dialogs, 'save', series=False, auto_skip=True, segments=data['values']['segments'])
    open_dialog(window, turn_on)
    assert seen == [(f"자동으로 건너뛰기 · '{series.name}' 시리즈의 모든 화", False)]
    assert core.segment_auto_skip(first) and core.segment_auto_skip(second)


def test_chapter_origin_is_shown_and_editing_makes_it_direct(window):
    import sqlite3
    from contextlib import closing
    from my_video_manager.segments import store_chapters
    core, dialogs, seen = window.core, window.web_host.dialogs, []
    first = core.playback.session.video_id
    with closing(sqlite3.connect(core.database)) as db, db:
        store_chapters(db, first, (("Opening", 0, 20), ("Main", 20, 120)))

    def edit():
        data = state(dialogs)
        seen.append(([(row['origin'], row['follow_label'], row['series_start']) for row in data['segments']],
                     data['values']['segments'][0]['follow']))
        act(dialogs, 'save', series=False, segments=entries(('2', '20'), follow=(False, True)))
    open_dialog(window, edit)
    assert seen == [([('챕터에서 옴', '챕터 구간으로 되돌리기', '0'), ('', '시리즈 따르기로 되돌리기', '')], True)]
    assert applied(core, first)[0] == (OPENING, 2, 20, SegmentOrigin.DIRECT)

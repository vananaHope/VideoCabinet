"""오프닝·엔딩 구간 표시 창(웹 대화상자)의 값·저장·거부(#442)."""
import json

from my_video_manager.segments import SegmentKind
from my_video_manager.web_dialogs_entries import SegmentsDialog
from test_playback_page_ui import app, window  # noqa: F401
from test_web_dialogs import act, state, within

OPENING, ENDING = SegmentKind.OPENING, SegmentKind.ENDING


def segments(data):
    return {entry['kind']: (entry['start'], entry['end']) for entry in data['values']['segments']}


def entries(opening=('', ''), ending=('', '')):
    return [dict(kind='opening', start=opening[0], end=opening[1]), dict(kind='ending', start=ending[0], end=ending[1])]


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

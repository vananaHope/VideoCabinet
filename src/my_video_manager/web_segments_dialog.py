"""오프닝·엔딩 구간 표시 창의 값과 저장. 저장 규칙은 AppCore 공개 API를 따른다.

시리즈에 속한 화는 적용 범위(이 화만 / 시리즈 전체)를 고른다. 이 화만 저장하면 종류마다 시리즈 따르기(follow),
직접 정함(시작·끝), 이 화에는 없음(둘 다 비움) 가운데 하나가 된다. 시리즈 전체로 저장하면 채운 종류는 시리즈 구간이
되고 비운 종류의 시리즈 구간은 지워지며, 지금 화는 두 종류 모두 시리즈를 따른다.
"""
from .segments import ORIGIN_LABELS, SegmentKind, SegmentOrigin, validate
from .time_display import timestamp

SERIES_NOTE = '채운 종류는 시리즈 구간이 되고, 비운 종류의 시리즈 구간은 지웁니다. 직접 정한 화는 그대로입니다.'
VIDEO_NOTE = "이 화에서 고친 종류는 직접 정함이 되어 시리즈 구간을 바꿔도 그대로입니다."
AUTO_SKIP_NOTE = '구간에 들어서면 단추를 누르지 않아도 넘어갑니다. 넘어간 직후 몇 초 동안 건너뛰기 키나 단추로 되돌릴 수 있습니다.'
CHANGE_WORDS = {'add': '정하면', 'update': '바꾸면', 'delete': '지우면'}


def seconds_text(value: float) -> str:
    """입력 칸에 넣을 초. 셋째 자리까지 쓰고 끝의 0은 뺀다."""
    return f'{value:.3f}'.rstrip('0').rstrip('.')


def _times(times):
    return ('', '') if times is None else (seconds_text(times[0]), seconds_text(times[1]))


def initial_values(core, video_id):
    in_series = core.series_for_video(video_id) is not None
    entries = []
    for state in core.segment_states(video_id):
        start, end = _times(None if state.applied is None else (state.applied.start, state.applied.end))
        follow = state.origin is SegmentOrigin.CHAPTER or (in_series and state.origin in (SegmentOrigin.SERIES, None))
        entries.append(dict(kind=state.kind.value, start=start, end=end, follow=follow))
    return entries


def snapshot(core, video_id):
    """창이 열린 동안 0.5초마다 다시 읽는다. 지금 위치는 재생과 함께 바뀐다."""
    video = core.video(video_id)
    series = core.series_for_video(video_id)
    session = core.playback.session
    position = core.playback.position if session is not None and session.video_id == video_id else 0.0
    rows = []
    for state in core.segment_states(video_id):
        series_start, series_end = _times(state.inherited)
        follow_label = ('챕터 구간으로 되돌리기' if state.chapter is not None
                        else '시리즈 따르기로 되돌리기' if series is not None else '')
        rows.append(dict(kind=state.kind.value, label=state.kind.label,
                         origin=ORIGIN_LABELS[state.origin] if state.origin is not None else '',
                         series_start=series_start, series_end=series_end, follow_label=follow_label))
    return dict(segments=rows, position=position, maximum=video.duration,
                series_label=f'시리즈 전체 · {series.name}' if series is not None else '',
                series_note=SERIES_NOTE if series is not None else '',
                auto_skip_label='자동으로 건너뛰기 · ' + (f"'{series.name}' 시리즈의 모든 화" if series is not None
                                                        else '이 영상'),
                auto_skip_note=AUTO_SKIP_NOTE,
                description=f"'{video.title}' · 지금 위치 {timestamp(position)}. 시작과 끝을 '지금' 단추로 찍거나 "
                            '초로 입력하세요. 엔딩은 영상 끝에서 센 시간으로 저장합니다. 비운 종류는 건너뛰지 않습니다.')


def _read(core, video_id, entries):
    """종류마다 (입력 항목, (시작, 끝) 또는 None). 반만 채웠거나 잘못된 시각이면 ValueError다."""
    if not isinstance(entries, list):
        raise ValueError('구간 입력이 올바르지 않습니다.')
    duration = core.video(video_id).duration
    given = {entry.get('kind'): entry for entry in entries if isinstance(entry, dict)}
    read = {}
    for kind in SegmentKind:
        entry = given.get(kind.value, {})
        start, end = (str(entry.get(name, '')).strip() for name in ('start', 'end'))
        if not start and not end:
            read[kind] = (entry, None)
            continue
        if not start or not end:
            raise ValueError(f'{kind.label}의 시작과 끝을 모두 입력하거나 둘 다 비우세요.')
        try:
            read[kind] = (entry, validate(start, end, duration))
        except ValueError as error:
            raise ValueError(f'{kind.label}: {error}') from None
    return read


def save(core, video_id, entries):
    """이 화만 저장한다. 따르는 종류(follow: 챕터 구간이나 시리즈 구간)는 그 화의 기록을 지우고, 채운 종류는 직접 정함으로
    둔다. 비운 종류는 시리즈에 속하거나 챕터 구간이 있는 화면 이 화에는 없음(지금 시리즈 구간이 없어도 나중에 생길 시리즈
    구간을 막는다), 아니면 기록을 지운다. 하나라도 잘못이면 아무것도 바꾸지 않는다."""
    read = _read(core, video_id, entries)
    in_series = core.series_for_video(video_id) is not None
    states = {state.kind: state for state in core.segment_states(video_id)}
    for kind, (entry, times) in read.items():
        state = states[kind]
        if (in_series or state.chapter is not None) and entry.get('follow') is True:
            if state.origin in (SegmentOrigin.DIRECT, SegmentOrigin.ABSENT):
                core.clear_segment(video_id, kind)
        elif times is not None:
            core.set_segment(video_id, kind, *times)
        elif in_series or state.chapter is not None:
            if state.origin is not SegmentOrigin.ABSENT:
                core.mark_segment_absent(video_id, kind)
        elif state.origin is not None:
            core.clear_segment(video_id, kind)


def series_changes(core, video_id, entries):
    """시리즈 전체로 저장할 종류 → (시작, 끝) 또는 None. 잘못된 입력이면 ValueError다."""
    return {kind: times for kind, (_, times) in _read(core, video_id, entries).items()}


def series_message(core, video_id, impact):
    """시리즈 구간을 바꾸거나 지우는 확인 창 문구."""
    series = core.series_for_video(video_id)
    parts = ', '.join(f'{SegmentKind(kind).label} 구간을 {CHANGE_WORDS[change]}' for kind, change in impact.changes)
    return (f"'{series.name}' 시리즈의 {parts} 시리즈 구간을 따르는 다른 화 {impact.other_videos:,}개도 함께 바뀝니다.\n"
            '직접 정했거나 이 화에는 없음으로 둔 화는 그대로입니다.')

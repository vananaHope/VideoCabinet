"""오프닝·엔딩 구간 표시 창의 값과 저장. 저장 규칙은 AppCore 공개 API를 따른다."""
from .segments import SegmentKind, validate
from .time_display import timestamp

ORIGIN_LABELS = {'direct': '직접 정함'}


def seconds_text(value: float) -> str:
    """입력 칸에 넣을 초. 셋째 자리까지 쓰고 끝의 0은 뺀다."""
    return f'{value:.3f}'.rstrip('0').rstrip('.')


def initial_values(core, video_id):
    applied = {segment.kind: segment for segment in core.segments(video_id)}
    return [dict(kind=kind.value, start=seconds_text(applied[kind].start) if kind in applied else '',
                 end=seconds_text(applied[kind].end) if kind in applied else '') for kind in SegmentKind]


def snapshot(core, video_id):
    """창이 열린 동안 0.5초마다 다시 읽는다. 지금 위치는 재생과 함께 바뀐다."""
    video = core.video(video_id)
    applied = {segment.kind: segment for segment in core.segments(video_id)}
    session = core.playback.session
    position = core.playback.position if session is not None and session.video_id == video_id else 0.0
    rows = [dict(kind=kind.value, label=kind.label,
                 origin=ORIGIN_LABELS[applied[kind].origin.value] if kind in applied else '')
            for kind in SegmentKind]
    return dict(segments=rows, position=position, maximum=video.duration,
                description=f"'{video.title}' · 지금 위치 {timestamp(position)}. 시작과 끝을 '지금' 단추로 찍거나 "
                            '초로 입력하세요. 엔딩은 영상 끝에서 센 시간으로 저장합니다. 비운 종류는 건너뛰지 않습니다.')


def save(core, video_id, entries):
    """종류마다 시작·끝을 모두 채웠으면 정하고, 모두 비웠으면 지운다. 하나라도 잘못이면 아무것도 바꾸지 않는다."""
    if not isinstance(entries, list):
        raise ValueError('구간 입력이 올바르지 않습니다.')
    duration = core.video(video_id).duration
    given = {entry.get('kind'): entry for entry in entries if isinstance(entry, dict)}
    changes = []
    for kind in SegmentKind:
        entry = given.get(kind.value, {})
        start, end = (str(entry.get(name, '')).strip() for name in ('start', 'end'))
        if not start and not end:
            changes.append((kind, None))
            continue
        if not start or not end:
            raise ValueError(f'{kind.label}의 시작과 끝을 모두 입력하거나 둘 다 비우세요.')
        try:
            changes.append((kind, validate(start, end, duration)))
        except ValueError as error:
            raise ValueError(f'{kind.label}: {error}') from None
    applied = {segment.kind for segment in core.segments(video_id)}
    for kind, times in changes:
        if times is not None:
            core.set_segment(video_id, kind, *times)
        elif kind in applied:
            core.clear_segment(video_id, kind)

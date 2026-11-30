"""오프닝·엔딩 구간의 저장, 실제 시각으로 풀기와 건너뛰기 판단. 재생 엔진·화면에 의존하지 않는다.

오프닝은 영상 시작에서의 초(시작·끝)로, 엔딩은 영상 끝에서 거꾸로 센 초(시작까지·끝까지)로 저장한다.
화마다 영상 길이로 풀어 쓰므로 길이가 몇 초씩 다른 화에도 같은 자리가 맞는다.
"""

from dataclasses import dataclass
from enum import Enum
from math import isfinite

# 엔딩 끝이 영상 끝에서 이만큼 안이면 영상 끝까지 가는 건너뛰기로 본다(초를 셋째 자리까지 다룬다).
END_TOLERANCE = 0.001


class SegmentKind(str, Enum):
    OPENING = "opening"
    ENDING = "ending"

    @property
    def label(self) -> str:
        return "오프닝" if self is SegmentKind.OPENING else "엔딩"


class SegmentOrigin(str, Enum):
    """화에 적용된 구간이 어디서 왔는가."""
    DIRECT = "direct"  # 직접 정함


@dataclass(frozen=True)
class Segment:
    """한 화에 적용되는 구간. 시각은 영상 시작 기준 초로 풀어 낸 값이다."""
    kind: SegmentKind
    start: float
    end: float
    origin: SegmentOrigin = SegmentOrigin.DIRECT


@dataclass(frozen=True)
class SegmentSkip:
    """지금 위치에서 건너뛸 수 있는 구간. end가 건너뛴 뒤 갈 시각이다."""
    kind: SegmentKind
    start: float
    end: float
    # 엔딩 끝이 영상 끝이라 건너뛰면 영상 끝에 닿는다(영상 끝에 닿은 것과 같은 흐름을 탄다).
    reaches_end: bool = False

    @property
    def button_label(self) -> str:
        return f"{self.kind.label} 건너뛰기"

    @property
    def status(self) -> str:
        return f"{self.kind.label} 건너뜀"


def _anchored(kind: SegmentKind, start: float, end: float, duration: float) -> tuple[float, float]:
    """실제 시각을 저장 기준(오프닝은 시작에서, 엔딩은 끝에서 거꾸로 센 초)으로 바꾼다."""
    if kind is SegmentKind.OPENING:
        return round(start, 3), round(end, 3)
    return round(duration - start, 3), round(max(0.0, duration - end), 3)


def resolve(kind: SegmentKind, first: float, second: float, duration: float) -> tuple[float, float] | None:
    """저장 값을 이 화의 실제 시각으로 푼다. 영상 길이로 자르고, 비거나 뒤집히면 적용하지 않는다(None)."""
    if kind is SegmentKind.OPENING:
        start, end = first, second
    else:
        start, end = duration - first, duration - second
    start, end = max(0.0, start), min(duration, end)
    return (start, end) if start < end else None


def validate(start: float, end: float, duration: float) -> tuple[float, float]:
    """표시 창이 넘긴 시각을 검사한다. 끝이 시작보다 앞서거나 영상 밖이면 저장하지 않는다."""
    try:
        start, end = float(start), float(end)
    except (TypeError, ValueError):
        raise ValueError("시작과 끝 시각을 초로 입력하세요.") from None
    if not isfinite(start) or not isfinite(end):
        raise ValueError("시작과 끝 시각을 초로 입력하세요.")
    if start < 0 or end > duration + END_TOLERANCE:
        raise ValueError(f"구간은 0초부터 영상 길이({duration:.3f}초) 안이어야 합니다.")
    if end <= start:
        raise ValueError("끝은 시작보다 뒤여야 합니다.")
    return start, min(end, duration)


def skip_at(segments, position: float, duration: float) -> SegmentSkip | None:
    """position이 들어 있는 구간의 건너뛰기. 구간 밖이면 None이다."""
    for segment in segments:
        if segment.start <= position < segment.end:
            return SegmentSkip(segment.kind, segment.start, segment.end,
                               reaches_end=segment.end >= duration - END_TOLERANCE)
    return None


def migrate_segments(db) -> None:
    """화별 오프닝·엔딩 구간(v14). 종류마다 하나이고 first·second는 종류의 기준점에서 센 초다."""
    db.execute("""CREATE TABLE episode_segments (
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('opening', 'ending')),
        first REAL NOT NULL, second REAL NOT NULL,
        PRIMARY KEY (video_id, kind))""")


class Segments:
    """구간 저장과 건너뛰기 판단. 재생 수명주기 리스너로 붙어 지금 재생 중인 화의 구간을 기억한다."""

    def __init__(self, connect, playback):
        self._connect, self._playback = connect, playback
        # 지금 재생 중인 화의 (영상 ID, 영상 길이, 구간). 위치 보고마다 DB를 읽지 않는다.
        self._cached: tuple[int, float, tuple[Segment, ...]] | None = None

    def _duration(self, db, video_id) -> float:
        row = db.execute("SELECT duration FROM videos WHERE id=?", (video_id,)).fetchone()
        if row is None:
            raise ValueError("영상이 없습니다.")
        return row[0]

    def list(self, video_id: int) -> tuple[Segment, ...]:
        """이 화에 적용되는 구간을 오프닝·엔딩 순으로. 풀어 낸 구간이 비거나 뒤집힌 종류는 빠진다."""
        with self._connect() as db:
            duration = self._duration(db, video_id)
            rows = db.execute("SELECT kind, first, second FROM episode_segments WHERE video_id=?",
                              (video_id,)).fetchall()
        stored = {SegmentKind(kind): (first, second) for kind, first, second in rows}
        segments = []
        for kind in SegmentKind:
            if kind in stored and (resolved := resolve(kind, *stored[kind], duration)) is not None:
                segments.append(Segment(kind, *resolved))
        return tuple(segments)

    def set(self, video_id: int, kind: SegmentKind, start: float, end: float) -> Segment:
        kind = SegmentKind(kind)
        with self._connect() as db:
            duration = self._duration(db, video_id)
            start, end = validate(start, end, duration)
            first, second = _anchored(kind, start, end, duration)
            db.execute("INSERT INTO episode_segments (video_id, kind, first, second) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT (video_id, kind) DO UPDATE SET first=excluded.first, second=excluded.second",
                       (video_id, kind.value, first, second))
        self._cached = None
        return next(segment for segment in self.list(video_id) if segment.kind is kind)

    def clear(self, video_id: int, kind: SegmentKind) -> None:
        with self._connect() as db:
            self._duration(db, video_id)
            db.execute("DELETE FROM episode_segments WHERE video_id=? AND kind=?", (video_id, SegmentKind(kind).value))
        self._cached = None

    def _playing(self):
        """지금 재생 중이고 건너뛰기를 쓸 수 있는 화의 (영상 ID, 영상 길이, 구간). 모아보기·기록하지 않는 재생은 None이다."""
        session = self._playback.session
        if session is None or not session.record_viewing:
            return None
        if self._cached is None or self._cached[0] != session.video_id:
            with self._connect() as db:
                duration = self._duration(db, session.video_id)
            self._cached = (session.video_id, duration, self.list(session.video_id))
        return self._cached

    def current(self) -> SegmentSkip | None:
        """지금 위치에서 보일 건너뛰기 단추. 구간 밖이거나 건너뛰기를 쓰지 않는 재생이면 None이다."""
        playing = self._playing()
        if playing is None:
            return None
        _, duration, segments = playing
        return skip_at(segments, self._playback.position, duration)

    def skip(self) -> SegmentSkip | None:
        """건너뛰기 명령. 구간 안이면 넘어갈 자리를, 밖이면 None을 돌려준다. 탐색은 화면이 한다."""
        return self.current()

    def playback_started(self, session, position):
        self._cached = None

    def playback_position(self, session, position, seeked):
        pass

    def playback_ended(self, session, position):
        self._cached = None

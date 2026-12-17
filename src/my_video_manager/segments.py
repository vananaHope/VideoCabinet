"""오프닝·엔딩 구간의 저장, 실제 시각으로 풀기와 건너뛰기 판단. 재생 엔진·화면에 의존하지 않는다.

오프닝은 영상 시작에서의 초(시작·끝)로, 엔딩은 영상 끝에서 거꾸로 센 초(시작까지·끝까지)로 저장한다.
화마다 영상 길이로 풀어 쓰므로 길이가 몇 초씩 다른 화에도 같은 자리가 맞는다.

시리즈 구간은 복사하지 않고 상속으로 푼다. 화의 구간은 종류마다 그 화의 기록(직접 정함 또는 "이 화에는 없음")이
있으면 그것을, 없으면 그 화가 속한 시리즈의 시리즈 구간을 쓴다. 화가 시리즈에서 빠지면 그때 받던 시리즈 구간을
그 화의 직접 정함으로 남긴다(follow_membership).
"""

from dataclasses import dataclass, field
from enum import Enum
from math import isfinite

# 엔딩 끝이 영상 끝에서 이만큼 안이면 영상 끝까지 가는 건너뛰기로 본다(초를 셋째 자리까지 다룬다).
END_TOLERANCE = 0.001
# 자동 건너뛰기 뒤 되돌리기를 받는 재생 시간(초). 넘어간 자리에서 이만큼 재생하기 전까지 단추가 되돌리기다.
UNDO_SECONDS = 5.0


class SegmentKind(str, Enum):
    OPENING = "opening"
    ENDING = "ending"

    @property
    def label(self) -> str:
        return "오프닝" if self is SegmentKind.OPENING else "엔딩"


class SegmentOrigin(str, Enum):
    """화에 적용된 구간이 어디서 왔는가."""
    DIRECT = "direct"  # 직접 정함
    CHAPTER = "chapter"  # 챕터에서 옴: 그 화의 기록이 없고 파일의 장에서 알아본 구간이 있다(시리즈 구간보다 앞선다).
    SERIES = "series"  # 시리즈에서 옴: 그 화의 기록도 장도 없어 시리즈 구간을 따른다.
    ABSENT = "absent"  # 이 화에는 없음: 시리즈 구간이 있어도 이 화에서는 쓰지 않는다(구간 목록에는 나오지 않는다).


ORIGIN_LABELS = {SegmentOrigin.DIRECT: "직접 정함", SegmentOrigin.CHAPTER: "챕터에서 옴", SegmentOrigin.SERIES: "시리즈에서 옴",
                 SegmentOrigin.ABSENT: "이 화에는 없음"}


@dataclass(frozen=True)
class Segment:
    """한 화에 적용되는 구간. 시각은 영상 시작 기준 초로 풀어 낸 값이다."""
    kind: SegmentKind
    start: float
    end: float
    origin: SegmentOrigin = SegmentOrigin.DIRECT


@dataclass(frozen=True)
class SegmentSkip:
    """지금 위치에서 건너뛸 수 있는 구간. end가 갈 시각이다.

    action은 skip(단추·키로 건너뛰기), auto(자동 건너뛰기), undo(자동 건너뛰기 직후 되돌리기: end가 구간 시작)다."""
    kind: SegmentKind
    start: float
    end: float
    # 엔딩 끝이 영상 끝이라 건너뛰면 영상 끝에 닿는다(영상 끝에 닿은 것과 같은 흐름을 탄다).
    reaches_end: bool = False
    action: str = "skip"

    @property
    def button_label(self) -> str:
        return f"{self.kind.label} {'되돌리기' if self.action == 'undo' else '건너뛰기'}"

    @property
    def status(self) -> str:
        if self.action == "auto":
            return f"{self.kind.label} 자동으로 건너뜀"
        return f"{self.kind.label} {'되돌림' if self.action == 'undo' else '건너뜀'}"


def _anchored(kind: SegmentKind, start: float, end: float, duration: float) -> tuple[float, float]:
    """실제 시각을 저장 기준(오프닝은 시작에서, 엔딩은 끝에서 거꾸로 센 초)으로 바꾼다."""
    if kind is SegmentKind.OPENING:
        return round(start, 3), round(end, 3)
    return round(duration - start, 3), round(max(0.0, duration - end), 3)


def _clip(start: float, end: float, duration: float) -> tuple[float, float] | None:
    start, end = max(0.0, start), min(duration, end)
    return (start, end) if start < end else None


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


@dataclass(frozen=True)
class SegmentState:
    """표시 창이 보이는 한 종류의 상태. applied는 이 화에 적용되는 구간(없으면 None), origin은 그 출처(이 화에는 없음 포함,
    아무 구간도 없으면 None), series는 이 화가 속한 시리즈의 시리즈 구간을 이 화의 길이로 푼 값(없으면 None)이다.
    출처 우선순위는 그 화의 기록(직접 정함·이 화에는 없음) → 챕터에서 옴 → 시리즈에서 옴이다."""
    kind: SegmentKind
    applied: Segment | None
    origin: SegmentOrigin | None
    series: tuple[float, float] | None
    # 파일의 장에서 알아본 구간(없으면 None). 그 화의 기록이 없으면 시리즈 구간보다 앞선다.
    chapter: tuple[float, float] | None = None

    @property
    def inherited(self) -> tuple[float, float] | None:
        """그 화의 기록이 없을 때 쓰는 구간: 챕터 구간, 없으면 시리즈 구간."""
        return self.chapter if self.chapter is not None else self.series


@dataclass(frozen=True)
class SeriesSegmentImpact:
    """시리즈 구간을 바꾸면 달라지는 범위. other_videos는 지금 화를 뺀, 적용되는 구간이 바뀌는 화 수(제외 영상 빼고)다.
    replaces_existing은 이미 있는 시리즈 구간을 고치거나 지우는지(그래서 확인 창을 거치는지)다.
    changes는 종류마다 바뀌는 방식(add·update·delete)이며 확인 창 문구가 쓴다."""
    other_videos: int
    replaces_existing: bool
    changes: tuple[tuple[SegmentKind, str], ...] = field(default=(), compare=False)


class SeriesSegmentsChanged(ValueError):
    """확인 창이 보인 뒤 시리즈 구간 변경의 범위가 달라졌다. 아무것도 바꾸지 않았다. impact는 지금 상태다."""

    def __init__(self, impact: SeriesSegmentImpact):
        self.impact = impact
        super().__init__("그 사이 시리즈의 오프닝·엔딩 구간이 바뀌었습니다. 바뀐 안내를 다시 확인하세요.")


NOT_IN_SERIES = "시리즈에 속한 영상에서만 시리즈 구간을 쓸 수 있습니다."


# 오프닝·엔딩으로 알아보는 장 이름. 대소문자·공백·구두점(-_.:)을 무시하고 통째로 같아야 한다.
CHAPTER_NAMES = {
    SegmentKind.OPENING: ("opening", "op", "intro", "openingtheme", "オープニング", "오프닝"),
    SegmentKind.ENDING: ("ending", "ed", "credits", "endcredits", "endingtheme", "outro", "エンディング", "엔딩"),
}


def _chapter_key(title: str) -> str:
    return "".join(ch for ch in title.casefold() if not ch.isspace() and ch not in "-_.:·")


def chapter_segments(chapters) -> dict[SegmentKind, tuple[float, float]]:
    """장 목록((제목, 시작, 끝))에서 알아본 오프닝·엔딩. 종류마다 알아본 장이 정확히 하나일 때만 쓴다."""
    names = {name: kind for kind, values in CHAPTER_NAMES.items() for name in values}
    found: dict[SegmentKind, list[tuple[float, float]]] = {}
    for title, start, end in chapters:
        kind = names.get(_chapter_key(title))
        if kind is not None and start < end:
            found.setdefault(kind, []).append((round(start, 3), round(end, 3)))
    return {kind: times[0] for kind, times in found.items() if len(times) == 1}


def store_chapters(db, video_id: int, chapters) -> None:
    """미디어 정보의 장을 그 화의 챕터 구간으로 저장하고 읽음으로 표시한다. chapters가 None이면(장을 읽지 않음) 그대로 둔다."""
    if chapters is None:
        return
    db.execute("DELETE FROM chapter_segments WHERE video_id=?", (video_id,))
    db.executemany("INSERT INTO chapter_segments (video_id, kind, start, end) VALUES (?, ?, ?, ?)",
                   ((video_id, kind.value, *times) for kind, times in chapter_segments(chapters).items()))
    db.execute("INSERT OR IGNORE INTO chapter_checks (video_id) VALUES (?)", (video_id,))


def migrate_chapter_segments(db) -> None:
    """챕터에서 알아본 구간과 장을 읽은 영상(v18). 시각은 영상 시작 기준 초다. 기존 영상은 다음 검사 때 읽는다."""
    db.execute("""CREATE TABLE chapter_segments (
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('opening', 'ending')),
        start REAL NOT NULL, end REAL NOT NULL,
        PRIMARY KEY (video_id, kind))""")
    db.execute("CREATE TABLE chapter_checks (video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE)")


# 그 종류를 시리즈 구간에서 받는 화: 그 화의 기록도 챕터 구간도 없다. sv는 series_videos, ?는 종류다.
_FOLLOWS_SERIES = ("NOT EXISTS (SELECT 1 FROM episode_segments e WHERE e.video_id=sv.video_id AND e.kind=?) AND NOT EXISTS "
                   "(SELECT 1 FROM chapter_segments c WHERE c.video_id=sv.video_id AND c.kind=?)")


def migrate_segment_auto_skip(db) -> None:
    """자동 건너뛰기 설정(v17). 시리즈마다, 시리즈 밖 영상은 영상마다 켠 것만 행으로 둔다(기본 꺼짐)."""
    db.execute("""CREATE TABLE series_segment_auto_skip (
        series_id INTEGER PRIMARY KEY REFERENCES series(id) ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE video_segment_auto_skip (
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE)""")


def migrate_segments(db) -> None:
    """화별 오프닝·엔딩 구간(v14). 종류마다 하나이고 first·second는 종류의 기준점에서 센 초다."""
    db.execute("""CREATE TABLE episode_segments (
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('opening', 'ending')),
        first REAL NOT NULL, second REAL NOT NULL,
        PRIMARY KEY (video_id, kind))""")


def migrate_series_segments(db) -> None:
    """시리즈 구간과 화의 "이 화에는 없음"(v15). 시리즈 표는 SeriesStore가 이전 단계 밖에서 만든다(외래 키는 쓸 때 검사).
    시리즈가 지워지면 시리즈 구간도 지워진다. 그 전에 화에 남길 구간은 follow_membership이 남긴다."""
    db.execute("""CREATE TABLE series_segments (
        series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('opening', 'ending')),
        first REAL NOT NULL, second REAL NOT NULL,
        PRIMARY KEY (series_id, kind))""")
    db.execute("ALTER TABLE episode_segments ADD COLUMN absent INTEGER NOT NULL DEFAULT 0")


class Segments:
    """구간 저장과 건너뛰기 판단. 재생 수명주기 리스너로 붙어 지금 재생 중인 화의 구간을 기억한다."""

    def __init__(self, connect, playback):
        self._connect, self._playback = connect, playback
        # 지금 재생 중인 화의 (영상 ID, 영상 길이, 구간, 자동 건너뛰기). 위치 보고마다 DB를 읽지 않는다.
        self._cached: tuple[int, float, tuple[Segment, ...], bool] | None = None
        self._reset_run()

    def _reset_run(self) -> None:
        """한 번의 재생 동안의 자동 건너뛰기 상태."""
        self._done: set[SegmentKind] = set()  # 이번 재생에서 넘겼거나 되돌린 종류(다시 자동으로 넘기지 않는다)
        self._due: SegmentKind | None = None  # 재생으로 들어서 자동으로 넘길 구간
        self._seeked_into: SegmentKind | None = None  # 사용자가 탐색으로 들어온 구간(나갈 때까지 넘기지 않는다)
        self._undo: tuple[Segment, float] | None = None  # 자동으로 넘긴 구간과 넘어간 자리(되돌리기를 받는 동안)
        # 재생 시작 위치. 엔진이 처음 불러올 때 시작 위치를 탐색 보고로 한 번 더 보내므로 그 보고는 탐색으로 치지 않는다.
        self._start: float | None = None

    def _duration(self, db, video_id) -> float:
        row = db.execute("SELECT duration FROM videos WHERE id=?", (video_id,)).fetchone()
        if row is None:
            raise ValueError("영상이 없습니다.")
        return row[0]

    @staticmethod
    def _series_id(db, video_id) -> int | None:
        row = db.execute("SELECT series_id FROM series_videos WHERE video_id=?", (video_id,)).fetchone()
        return None if row is None else row[0]

    @staticmethod
    def _series_values(db, series_id) -> dict:
        if series_id is None:
            return {}
        return {SegmentKind(kind): (first, second) for kind, first, second in db.execute(
            "SELECT kind, first, second FROM series_segments WHERE series_id=?", (series_id,))}

    @staticmethod
    def _chapter_values(db, video_id) -> dict:
        return {SegmentKind(kind): (start, end) for kind, start, end in db.execute(
            "SELECT kind, start, end FROM chapter_segments WHERE video_id=?", (video_id,))}

    @staticmethod
    def _episode_values(db, video_id) -> dict:
        """그 화의 기록: 종류 → (first, second) 또는 None(이 화에는 없음)."""
        return {SegmentKind(kind): None if absent else (first, second) for kind, first, second, absent in db.execute(
            "SELECT kind, first, second, absent FROM episode_segments WHERE video_id=?", (video_id,))}

    def states(self, video_id: int) -> tuple[SegmentState, ...]:
        """종류마다 이 화에 적용되는 구간·출처와 시리즈 구간. 오프닝·엔딩 순이다."""
        with self._connect() as db:
            duration = self._duration(db, video_id)
            series_id = self._series_id(db, video_id)
            series = self._series_values(db, series_id)
            episode = self._episode_values(db, video_id)
            chapters = self._chapter_values(db, video_id)
        states = []
        for kind in SegmentKind:
            from_series = resolve(kind, *series[kind], duration) if kind in series else None
            from_chapter = _clip(*chapters[kind], duration) if kind in chapters else None
            if kind in episode and (episode[kind] is not None or series_id is not None or kind in chapters):
                stored, origin = episode[kind], SegmentOrigin.DIRECT if episode[kind] is not None else SegmentOrigin.ABSENT
                resolved = resolve(kind, *stored, duration) if stored is not None else None
            elif from_chapter is not None:
                resolved, origin = from_chapter, SegmentOrigin.CHAPTER
            else:
                resolved, origin = from_series, SegmentOrigin.SERIES if from_series is not None else None
            applied = Segment(kind, *resolved, origin) if resolved is not None else None
            if applied is None and origin is not SegmentOrigin.ABSENT:
                origin = None
            states.append(SegmentState(kind, applied, origin, from_series, from_chapter))
        return tuple(states)

    def list(self, video_id: int) -> tuple[Segment, ...]:
        """이 화에 적용되는 구간을 오프닝·엔딩 순으로. 풀어 낸 구간이 비거나 뒤집힌 종류는 빠진다."""
        return tuple(state.applied for state in self.states(video_id) if state.applied is not None)

    def set(self, video_id: int, kind: SegmentKind, start: float, end: float) -> Segment:
        """이 화에서만 정한다(직접 정함). 시리즈 구간을 바꿔도 그대로다."""
        kind = SegmentKind(kind)
        with self._connect() as db:
            duration = self._duration(db, video_id)
            start, end = validate(start, end, duration)
            self._write_episode(db, video_id, kind, _anchored(kind, start, end, duration))
        self._cached = None
        return next(segment for segment in self.list(video_id) if segment.kind is kind)

    @staticmethod
    def _write_episode(db, video_id, kind, values) -> None:
        """그 화의 기록을 쓴다. values가 None이면 이 화에는 없음이다."""
        first, second = values if values is not None else (0.0, 0.0)
        db.execute("INSERT INTO episode_segments (video_id, kind, first, second, absent) VALUES (?, ?, ?, ?, ?) "
                   "ON CONFLICT (video_id, kind) DO UPDATE SET first=excluded.first, second=excluded.second, "
                   "absent=excluded.absent", (video_id, kind.value, first, second, int(values is None)))

    def clear(self, video_id: int, kind: SegmentKind) -> None:
        """그 화의 기록을 지운다. 시리즈에 속한 화면 시리즈 따르기로 되돌아가고, 아니면 구간이 없어진다."""
        with self._connect() as db:
            self._duration(db, video_id)
            db.execute("DELETE FROM episode_segments WHERE video_id=? AND kind=?", (video_id, SegmentKind(kind).value))
        self._cached = None

    def mark_absent(self, video_id: int, kind: SegmentKind) -> None:
        """이 화에는 없음: 시리즈 구간이나 챕터 구간이 있어도 이 화에서는 그 종류를 건너뛰지 않는다. 시리즈에 속한 화나
        그 종류의 챕터 구간이 있는 화만 쓴다."""
        kind = SegmentKind(kind)
        with self._connect() as db:
            self._duration(db, video_id)
            if self._series_id(db, video_id) is None and kind not in self._chapter_values(db, video_id):
                raise ValueError(NOT_IN_SERIES)
            self._write_episode(db, video_id, kind, None)
        self._cached = None

    # 시리즈 구간

    def _series_plan(self, db, video_id, changes):
        """(시리즈 ID, 종류마다 새 저장 값 또는 None, 영향 범위). 영향 범위와 적용이 이 판정 하나를 쓴다.

        changes는 종류 → (시작, 끝) 또는 None(시리즈 구간을 지움)이다. 시각은 지금 화의 시작 기준 초다.
        바뀌는 화는 그 종류의 기록이 없어 시리즈 구간을 따르는 다른 화(제외 영상 빼고)다."""
        duration = self._duration(db, video_id)
        series_id = self._series_id(db, video_id)
        if series_id is None:
            raise ValueError(NOT_IN_SERIES)
        existing = self._series_values(db, series_id)
        stored, changed = {}, []
        for kind, times in changes.items():
            kind = SegmentKind(kind)
            if times is None:
                stored[kind] = None
            else:
                start, end = validate(*times, duration)
                stored[kind] = _anchored(kind, start, end, duration)
            if stored[kind] != existing.get(kind):
                changed.append((kind, "add" if kind not in existing else "delete" if stored[kind] is None else "update"))
        others = set()
        for kind, _ in changed:
            others.update(row[0] for row in db.execute(
                "SELECT sv.video_id FROM series_videos sv JOIN videos v ON v.id = sv.video_id "
                "WHERE sv.series_id=? AND sv.video_id<>? AND v.excluded=0 AND " + _FOLLOWS_SERIES,
                (series_id, video_id, kind.value, kind.value)))
        replaces = any(change != "add" for _, change in changed)
        return series_id, stored, existing, SeriesSegmentImpact(len(others), replaces, tuple(changed))

    def series_impact(self, video_id: int, changes) -> SeriesSegmentImpact:
        """지금 화(video_id)에서 시리즈 구간을 changes대로 바꾸면 달라지는 범위. 잘못된 시각이면 ValueError다."""
        with self._connect() as db:
            db.execute("BEGIN")
            return self._series_plan(db, video_id, changes)[3]

    def apply_series(self, video_id: int, changes, *, expected: SeriesSegmentImpact | None = None) -> None:
        """시리즈 구간을 changes대로 바꾸고, 지금 화의 그 종류 기록을 지워 시리즈를 따르게 한다.

        확인 창이 본 범위(expected)와 지금 범위가 다르면 아무것도 바꾸지 않고 SeriesSegmentsChanged를 던진다.
        시리즈 구간을 따르던 제외 영상은 바뀌기 전 상태를 남긴다(제외 영상은 시리즈 변경에서 빠진다): 그 종류의 시리즈
        구간이 있었으면 그 구간을 직접 정함으로, 없었으면(처음 정함) 이 화에는 없음으로 남긴다."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            series_id, stored, existing, impact = self._series_plan(db, video_id, changes)
            if expected is not None and impact != expected:
                raise SeriesSegmentsChanged(impact)
            for kind, change in impact.changes:
                for (excluded,) in db.execute(
                        "SELECT sv.video_id FROM series_videos sv JOIN videos v ON v.id = sv.video_id "
                        "WHERE sv.series_id=? AND sv.video_id<>? AND v.excluded=1 AND " + _FOLLOWS_SERIES,
                        (series_id, video_id, kind.value, kind.value)).fetchall():
                    self._write_episode(db, excluded, kind, existing.get(kind))
                if stored[kind] is None:
                    db.execute("DELETE FROM series_segments WHERE series_id=? AND kind=?", (series_id, kind.value))
                else:
                    db.execute("INSERT INTO series_segments (series_id, kind, first, second) VALUES (?, ?, ?, ?) "
                               "ON CONFLICT (series_id, kind) DO UPDATE SET first=excluded.first, "
                               "second=excluded.second", (series_id, kind.value, *stored[kind]))
            db.executemany("DELETE FROM episode_segments WHERE video_id=? AND kind=?",
                           ((video_id, kind.value) for kind in stored))
        self._cached = None

    # 시리즈 소속이 바뀐 뒤

    def memberships(self) -> dict[int, tuple[int, dict]]:
        """지금 시리즈 소속과 화마다 따르는 시리즈 구간: 영상 ID → (시리즈 ID, 종류 → 저장 값).
        소속을 바꿀 수 있는 동작 전에 읽어 follow_membership에 넘긴다(시리즈가 지워져도 받던 구간을 남길 수 있게)."""
        with self._connect() as db:
            members = {}
            for video_id, series_id in db.execute("SELECT video_id, series_id FROM series_videos"):
                members[video_id] = (series_id, {})
            for video_id, series_id, kind, first, second in db.execute(
                    "SELECT sv.video_id, sv.series_id, s.kind, s.first, s.second FROM series_videos sv "
                    "JOIN series_segments s ON s.series_id = sv.series_id WHERE NOT EXISTS "
                    "(SELECT 1 FROM episode_segments e WHERE e.video_id=sv.video_id AND e.kind=s.kind) AND NOT EXISTS "
                    "(SELECT 1 FROM chapter_segments c WHERE c.video_id=sv.video_id AND c.kind=s.kind)"):
                members[video_id][1][SegmentKind(kind)] = (first, second)
            return members

    def follow_membership(self, before: dict[int, tuple[int, dict]]) -> None:
        """시리즈 소속이 바뀐 뒤 구간을 맞춘다. 전에 속한 시리즈와 지금 시리즈가 다른 화는 그때 받던 시리즈 구간을
        직접 정함으로 남기고, 이전 시리즈에서 정한 "이 화에는 없음"을 지운다. 새로 들어온 화는 상속으로 바로 따른다."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = dict(db.execute("SELECT video_id, series_id FROM series_videos").fetchall())
            for video_id, (series_id, inherited) in before.items():
                if now.get(video_id) == series_id:
                    continue
                # 챕터 구간을 막던 이 화에는 없음은 시리즈와 상관없으므로 남긴다.
                db.execute("DELETE FROM episode_segments WHERE video_id=? AND absent=1 AND kind NOT IN "
                           "(SELECT kind FROM chapter_segments WHERE video_id=?)", (video_id, video_id))
                for kind, values in inherited.items():
                    db.execute("INSERT OR IGNORE INTO episode_segments (video_id, kind, first, second) "
                               "SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM videos WHERE id=?)",
                               (video_id, kind.value, *values, video_id))
        self._cached = None

    # 자동 건너뛰기 설정

    def auto_skip(self, video_id: int) -> bool:
        """이 화에 자동 건너뛰기가 켜져 있는지. 시리즈에 속한 화는 시리즈 설정, 시리즈 밖 영상은 영상 설정을 따른다."""
        with self._connect() as db:
            return self._auto_skip(db, video_id)

    def _auto_skip(self, db, video_id) -> bool:
        series_id = self._series_id(db, video_id)
        if series_id is not None:
            return db.execute("SELECT 1 FROM series_segment_auto_skip WHERE series_id=?", (series_id,)).fetchone() is not None
        return db.execute("SELECT 1 FROM video_segment_auto_skip WHERE video_id=?", (video_id,)).fetchone() is not None

    def set_auto_skip(self, video_id: int, enabled: bool) -> None:
        """이 화가 따르는 자동 건너뛰기 설정(시리즈 또는 영상)을 켜거나 끈다."""
        with self._connect() as db:
            self._duration(db, video_id)
            series_id = self._series_id(db, video_id)
            table, column, key = (("series_segment_auto_skip", "series_id", series_id) if series_id is not None
                                  else ("video_segment_auto_skip", "video_id", video_id))
            if enabled:
                db.execute(f"INSERT OR IGNORE INTO {table} ({column}) VALUES (?)", (key,))
            else:
                db.execute(f"DELETE FROM {table} WHERE {column}=?", (key,))
        self._cached = None

    # 재생 중 판단

    def _playing(self):
        """지금 재생 중이고 건너뛰기를 쓸 수 있는 화의 (영상 ID, 영상 길이, 구간, 자동 건너뛰기).
        모아보기·기록하지 않는 재생은 None이다."""
        session = self._playback.session
        if session is None or not session.record_viewing:
            return None
        if self._cached is None or self._cached[0] != session.video_id:
            with self._connect() as db:
                duration = self._duration(db, session.video_id)
                auto = self._auto_skip(db, session.video_id)
            self._cached = (session.video_id, duration, self.list(session.video_id), auto)
        return self._cached

    def _undo_skip(self, position) -> SegmentSkip | None:
        if self._undo is None:
            return None
        segment, landed = self._undo
        if segment.start <= position < landed - END_TOLERANCE:
            return None  # 아직 넘어간 자리의 보고가 오지 않았다.
        if position >= landed + UNDO_SECONDS or position < segment.start:
            self._undo = None
            return None
        return SegmentSkip(segment.kind, segment.start, segment.start, action="undo")

    def current(self) -> SegmentSkip | None:
        """지금 위치에서 보일 단추. 자동 건너뛰기 직후면 되돌리기, 구간 안이면 건너뛰기다. 구간 밖이거나 건너뛰기를 쓰지
        않는 재생이면 None이다."""
        playing = self._playing()
        if playing is None:
            return None
        _, duration, segments, _ = playing
        position = self._playback.position
        return self._undo_skip(position) or skip_at(segments, position, duration)

    def skip(self) -> SegmentSkip | None:
        """건너뛰기 명령. 구간 안이면 넘어갈 자리를, 되돌리기 동안이면 구간 시작을, 밖이면 None을 돌려준다. 탐색은 화면이 한다."""
        skip = self.current()
        if skip is not None and skip.action == "undo":
            self._undo, self._due = None, None
        elif skip is not None:
            # 손으로 넘긴 구간도 이번 재생에서는 다시 자동으로 넘기지 않는다.
            self._done.add(skip.kind)
            self._due = None
        return skip

    def auto_due(self) -> SegmentSkip | None:
        """자동으로 넘길 구간. 자동 건너뛰기가 켜진 화에서 재생으로 구간에 들어섰고(시작 위치가 오프닝 안인 경우 포함) 이번
        재생에서 아직 (자동이든 손으로든) 넘기거나 되돌리지 않은 구간이면 돌려주고 넘긴 것으로 친다. 탐색은 화면이 한다."""
        playing = self._playing()
        due, self._due = self._due, None
        if playing is None or due is None or not playing[3] or due in self._done:
            return None
        skip = skip_at(playing[2], self._playback.position, playing[1])
        if skip is None or skip.kind is not due:
            return None
        self._done.add(due)
        segment = next(segment for segment in playing[2] if segment.kind is due)
        self._undo = (segment, skip.end)
        return SegmentSkip(skip.kind, skip.start, skip.end, skip.reaches_end, action="auto")

    def hold_auto_skip(self) -> None:
        """구간 반복 중이라 자동으로 넘기지 않는다. 지금 들어선 구간은 탐색으로 들어온 것처럼 두어, 반복을 끈 자리에서
        바로 넘기지 않고 구간을 나갔다가 다시 들어설 때부터 넘긴다."""
        if self._due is not None:
            self._seeked_into, self._due = self._due, None

    def _follow(self, position, *, seeked, started=False) -> None:
        playing = self._playing()
        if playing is None:
            return
        skip = skip_at(playing[2], position, playing[1])
        kind = skip.kind if skip is not None else None
        if kind is None:
            self._seeked_into = self._due = None
        elif seeked or (started and kind is not SegmentKind.OPENING):
            self._seeked_into, self._due = kind, None
        elif kind is not self._seeked_into and kind not in self._done:
            self._due = kind

    def playback_started(self, session, position):
        self._cached = None
        self._reset_run()
        self._follow(position, seeked=False, started=True)
        self._start = position

    def playback_position(self, session, position, seeked):
        start, self._start = self._start, None
        if seeked and start is not None and abs(position - start) <= END_TOLERANCE:
            return  # 처음 불러온 자리의 기준 보고다(사용자 탐색이 아니다).
        self._follow(position, seeked=seeked)

    def playback_ended(self, session, position):
        self._cached = None
        self._reset_run()

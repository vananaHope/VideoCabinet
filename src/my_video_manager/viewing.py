"""시청 구간의 순수 계산과 저장. 재생 엔진/화면에 의존하지 않는다.

시청은 재생된 구간(intervals)과 오프닝·엔딩 건너뛰기 명령으로 넘긴 건너뛴 구간(skipped)을 따로 기록한다.
다 봄·보다 만·틀어보기 판정의 비율은 둘의 합집합(counted_seconds)으로 계산하고, 시청 시간과 통계는 재생된 구간만 센다.
"""

from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
import json
from math import isfinite
from typing import Iterable, Iterator, NamedTuple


@dataclass(frozen=True)
class ViewingSettings:
    """`favorite_count`는 틀어보기를 뺀 시청(다 본 시청·보다 만 시청)의 횟수 기준이다."""

    finished_ratio: float = 0.9
    abandoned_ratio: float = 0.05
    favorite_count: int = 3
    resume_rewind: float = 3
    save_interval: float = 5

    def __post_init__(self):
        if not 0 < self.abandoned_ratio < self.finished_ratio <= 1:
            raise ValueError("시청 분류 비율은 0 < 보다 만 < 다 봄 <= 1이어야 합니다.")
        if not isinstance(self.favorite_count, int) or self.favorite_count < 1:
            raise ValueError("즐겨 보는 영상의 시청 횟수는 양의 정수여야 합니다.")
        if not isfinite(self.resume_rewind) or self.resume_rewind < 0:
            raise ValueError("이어보기 되감기는 유한한 음이 아닌 값이어야 합니다.")
        if not isfinite(self.save_interval) or self.save_interval <= 0:
            raise ValueError("저장 간격은 유한한 양수여야 합니다.")


class ViewingKind(str, Enum):
    FINISHED = "finished"
    ABANDONED = "abandoned"
    GLANCE = "glance"


def classify_viewing(counted_seconds: float, duration: float, settings: ViewingSettings) -> ViewingKind:
    """구간을 이미 센 호출자는 비율과 분류를 한 번만 계산한다. counted_seconds는 재생된 구간과 건너뛴 구간의 합집합 길이다."""
    ratio = counted_seconds / duration
    if ratio >= settings.finished_ratio:
        return ViewingKind.FINISHED
    if ratio >= settings.abandoned_ratio:
        return ViewingKind.ABANDONED
    return ViewingKind.GLANCE


def merge_intervals(intervals, duration: float) -> tuple[tuple[float, float], ...]:
    """영상 범위로 자른 구간의 합집합. 역방향/빈 구간은 재생으로 세지 않는다."""
    if not isfinite(duration) or duration <= 0:
        raise ValueError("영상 길이는 유한한 양수여야 합니다.")
    bounded = []
    for start, end in intervals:
        if not isfinite(start) or not isfinite(end):
            raise ValueError("재생 위치는 유한한 값이어야 합니다.")
        start, end = max(0, start), min(duration, end)
        if start < end:
            bounded.append((start, end))
    result = []
    for start, end in sorted(bounded):
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return tuple(result)


@dataclass(frozen=True)
class Viewing:
    id: int
    video_id: int
    duration: float
    started_at: datetime
    updated_at: datetime
    ended_at: datetime | None = None
    intervals: tuple[tuple[float, float], ...] = ()
    last_position: float | None = None
    # 오프닝·엔딩 건너뛰기 명령으로 넘긴 구간. 판정 비율에만 들어가고 시청 시간에는 들어가지 않는다.
    skipped: tuple[tuple[float, float], ...] = ()

    @property
    def played_seconds(self) -> float:
        return sum(end - start for start, end in self.intervals)

    @property
    def counted_seconds(self) -> float:
        """판정에 쓰는 길이: 재생된 구간과 건너뛴 구간의 합집합. 겹쳐도 영상 길이를 넘지 않는다."""
        return counted_seconds(self.intervals, self.skipped, self.duration)

    @property
    def played_ratio(self) -> float:
        return self.counted_seconds / self.duration

    def classify(self, settings: ViewingSettings) -> ViewingKind:
        return classify_viewing(self.counted_seconds, self.duration, settings)


def counted_seconds(intervals, skipped, duration: float) -> float:
    """재생된 구간과 건너뛴 구간의 합집합 길이."""
    if not skipped:
        return sum(end - start for start, end in intervals)
    return sum(end - start for start, end in merge_intervals((*intervals, *skipped), duration))


def unskip_interval(viewing: Viewing, start: float, end: float) -> Viewing:
    """건너뛴 구간에서 start부터 end까지를 뺀다(자동 건너뛰기를 되돌렸다)."""
    if viewing.ended_at is not None:
        raise ValueError("이미 닫힌 시청입니다.")
    kept = []
    for first, second in viewing.skipped:
        kept.extend(part for part in ((first, min(second, start)), (max(first, end), second)) if part[0] < part[1])
    return replace(viewing, skipped=tuple(kept))


def skip_interval(viewing: Viewing, start: float, end: float) -> Viewing:
    """건너뛰기 명령으로 넘긴 구간(start부터 end까지)을 더한다. 일반 탐색은 부르지 않는다."""
    if viewing.ended_at is not None:
        raise ValueError("이미 닫힌 시청입니다.")
    return replace(viewing, skipped=merge_intervals((*viewing.skipped, (start, end)), viewing.duration))


def report_position(viewing: Viewing, position: float, *, seeked: bool = False) -> Viewing:
    """연속된 엔진 보고 사이만 누적한다. 탐색/재개 첫 보고는 새 기준점이다.

    호출자는 탐색을 위치 차이나 벽시계로 추측하지 않고 엔진의 불연속 이벤트로
    전달한다. 따라서 작은 탐색도 제외하며 배속은 계산에 개입하지 않는다.
    """
    if viewing.ended_at is not None:
        raise ValueError("이미 닫힌 시청입니다.")
    if not isfinite(position):
        raise ValueError("재생 위치는 유한한 값이어야 합니다.")
    position = max(0, min(viewing.duration, position))
    intervals = viewing.intervals
    if not seeked and viewing.last_position is not None:
        intervals = merge_intervals((*intervals, (viewing.last_position, position)), viewing.duration)
    return replace(viewing, intervals=intervals, last_position=position)


@dataclass(frozen=True)
class ViewingStatus:
    finished: bool = False
    abandoned: bool = False
    favorite: bool = False
    finished_count: int = 0
    # 틀어보기를 뺀 시청(다 본 시청 + 보다 만 시청) 수. 즐겨 보는 영상의 기준이다.
    viewing_count: int = 0
    resume_point: float | None = None
    stopped_percent: float | None = None
    last_viewed_at: datetime | None = None


def viewing_status(viewings: tuple[Viewing, ...], settings: ViewingSettings) -> ViewingStatus:
    state = _ViewingState()
    for viewing in viewings:
        state.add(viewing, settings)
    return state.status(settings)


@dataclass(frozen=True)
class VideoViewingStatistics:
    video_id: int
    viewing_count: int = 0
    watched_seconds: float = 0.0
    # ViewingStatus.last_viewed_at과 같은 updated_at 최댓값. 틀어보기도 포함한다.
    last_viewed_at: str | None = None


class ViewingRecord(NamedTuple):
    """구간 합을 한 번 구한 시청 입력. 날짜 파싱은 필요한 집계에서만 한다."""
    id: int
    video_id: int
    duration: float
    played_seconds: float
    started_at: str | datetime
    updated_at: str | datetime
    last_position: float | None
    # 판정에 쓰는 재생된 구간 ∪ 건너뛴 구간의 길이. 없으면 played_seconds와 같다.
    covered_seconds: float | None = None

    @property
    def counted_seconds(self) -> float:
        return self.played_seconds if self.covered_seconds is None else self.covered_seconds


@dataclass(frozen=True)
class ViewingSummary:
    statuses: dict[int, ViewingStatus]
    statistics: dict[int, VideoViewingStatistics]
    records: tuple[ViewingRecord, ...] = ()


@dataclass(slots=True)
class _ViewingState:
    """단일·일괄 조회가 공유하는 상태 계산. 통계 합계는 만들지 않는다."""
    finished_count: int = 0
    viewing_count: int = 0
    has_abandoned: bool = False
    last_viewed_at: datetime | None = None
    last_position_id: int | None = None
    last_position: float | None = None
    last_duration: float = 1.0

    def add(self, viewing: Viewing | ViewingRecord, settings: ViewingSettings) -> ViewingKind:
        kind = classify_viewing(viewing.counted_seconds, viewing.duration, settings)
        self.finished_count += kind == ViewingKind.FINISHED
        self.viewing_count += kind != ViewingKind.GLANCE
        self.has_abandoned = self.has_abandoned or kind == ViewingKind.ABANDONED
        updated = (datetime.fromisoformat(viewing.updated_at)
                   if isinstance(viewing.updated_at, str) else viewing.updated_at)
        if self.last_viewed_at is None or updated > self.last_viewed_at:
            self.last_viewed_at = updated
        # 틀어보기도 위치를 갱신하며, 시작/갱신 시각과 무관하게 ID 순서를 따른다.
        if viewing.last_position is not None and (
                self.last_position_id is None or viewing.id > self.last_position_id):
            self.last_position_id = viewing.id
            self.last_position = viewing.last_position
            self.last_duration = viewing.duration
        return kind

    def status(self, settings: ViewingSettings) -> ViewingStatus:
        finished = self.finished_count > 0
        abandoned = not finished and self.has_abandoned
        point = self.last_position if abandoned else None
        return ViewingStatus(
            finished, abandoned, self.viewing_count >= settings.favorite_count, self.finished_count,
            self.viewing_count, point,
            point / self.last_duration * 100 if point is not None else None, self.last_viewed_at)


@dataclass(slots=True)
class _ViewingTotals(_ViewingState):
    seconds: float = 0.0


def summarize_viewings(records: Iterable[ViewingRecord], video_ids: Iterable[int],
                       settings: ViewingSettings) -> ViewingSummary:
    """전체 기간의 상태와 수치를 같은 순회에서 계산한다. DB·Qt와 무관하다."""
    records = tuple(records)
    totals = {vid: _ViewingTotals() for vid in video_ids}
    for record in records:
        total = totals.get(record.video_id)
        if total is None:
            continue
        kind = total.add(record, settings)
        if kind != ViewingKind.GLANCE:
            total.seconds += record.played_seconds
    statuses, statistics = {}, {}
    for vid, total in totals.items():
        statuses[vid] = total.status(settings)
        statistics[vid] = VideoViewingStatistics(
            vid, total.viewing_count, total.seconds,
            total.last_viewed_at.isoformat() if total.last_viewed_at is not None else None)
    return ViewingSummary(statuses, statistics, records)


@dataclass(frozen=True)
class ViewingRows:
    """읽기 트랜잭션 안에서 확보한 DB 행과 불변 진행분의 스냅샷."""
    rows: list
    active: dict[int, Viewing]

    def records(self) -> Iterator[ViewingRecord]:
        """잠금을 해제한 뒤 파싱한다. 저장 구간은 report_position에서 이미 병합했다."""
        for row in self.rows:
            active = self.active.get(row["id"])
            if active is not None:
                yield ViewingRecord(active.id, active.video_id, active.duration, active.played_seconds,
                                    active.started_at, active.updated_at, active.last_position,
                                    active.counted_seconds)
            else:
                intervals, skipped = json.loads(row["intervals"]), json.loads(row["skipped"])
                seconds = sum(end - start for start, end in intervals)
                covered = counted_seconds(intervals, skipped, row["duration"]) if skipped else seconds
                yield ViewingRecord(row["id"], row["video_id"], row["duration"], seconds,
                                    row["started_at"], row["updated_at"], row["last_position"], covered)


class ViewingRecorder:
    """공용 재생 수명주기와 시청 저장을 연결한다."""

    def __init__(self, start, report, end, skip=None, unskip=None):
        self._start, self._report, self._end, self._skip, self._unskip = start, report, end, skip, unskip
        self._viewing_id = None

    def unskipped(self, start: float, end: float) -> None:
        """지금 시청의 건너뛴 구간에서 start부터 end까지를 뺀다."""
        if self._viewing_id is not None and self._unskip is not None:
            self._unskip(self._viewing_id, start, end)

    def skipped(self, start: float, end: float) -> None:
        """지금 시청에 건너뛴 구간을 남긴다. 기록하지 않는 재생이면 아무것도 하지 않는다."""
        if self._viewing_id is not None and self._skip is not None:
            self._skip(self._viewing_id, start, end)

    def playback_started(self, session, position):
        if session.record_viewing:
            self._viewing_id = self._start(session.video_id, position).id

    def playback_position(self, session, position, seeked):
        if self._viewing_id is not None:
            self._report(self._viewing_id, position, seeked=seeked)

    def playback_ended(self, session, position):
        if self._viewing_id is not None:
            self._end(self._viewing_id)
            self._viewing_id = None


class ViewingStore:
    """AppCore가 소유하는 시청 저장소. connect/clock은 코어에서 주입한다."""

    def __init__(self, connect, clock, settings: ViewingSettings):
        self._connect, self._clock, self.settings = connect, clock, settings
        self._active: dict[int, Viewing] = {}
        self._saved_at: dict[int, datetime] = {}
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS viewings (
                    id INTEGER PRIMARY KEY,
                    video_id INTEGER NOT NULL REFERENCES videos(id),
                    duration REAL NOT NULL,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    ended_at TEXT,
                    intervals TEXT NOT NULL,
                    last_position REAL,
                    skipped TEXT NOT NULL DEFAULT '[]'
                );
                CREATE INDEX IF NOT EXISTS viewings_video ON viewings(video_id);
                UPDATE viewings SET ended_at = updated_at WHERE ended_at IS NULL;
            """)

    def start(self, video_id: int, duration: float, position: float) -> Viewing:
        merge_intervals((), duration)
        now = self._clock()
        viewing = report_position(Viewing(0, video_id, duration, now, now), position, seeked=True)
        with self._connect() as db:
            cursor = db.execute(
                "INSERT INTO viewings (video_id, duration, started_at, updated_at, intervals, last_position) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (video_id, duration, now.isoformat(), now.isoformat(), "[]", viewing.last_position),
            )
        viewing = replace(viewing, id=cursor.lastrowid)
        self._active[viewing.id] = viewing
        self._saved_at[viewing.id] = now
        return viewing

    def report(self, viewing_id: int, position: float, *, seeked: bool = False) -> None:
        viewing = report_position(self._require_active(viewing_id), position, seeked=seeked)
        self._active[viewing_id] = replace(viewing, updated_at=self._clock())
        self.save_due()

    def skip(self, viewing_id: int, start: float, end: float) -> None:
        """진행 중인 시청에 건너뛴 구간을 더한다. 다음 저장 때 함께 저장한다."""
        self._active[viewing_id] = skip_interval(self._require_active(viewing_id), start, end)

    def unskip(self, viewing_id: int, start: float, end: float) -> None:
        self._active[viewing_id] = unskip_interval(self._require_active(viewing_id), start, end)

    def _require_active(self, viewing_id):
        if viewing_id not in self._active:
            raise ValueError("진행 중인 시청이 아닙니다.")
        return self._active[viewing_id]

    def save_due(self) -> None:
        now = self._clock()
        for viewing in self._active.values():
            if (now - self._saved_at[viewing.id]).total_seconds() >= self.settings.save_interval:
                self._save(viewing)
                self._saved_at[viewing.id] = now

    def end(self, viewing_id: int) -> Viewing:
        now = self._clock()
        viewing = replace(self._require_active(viewing_id), updated_at=now, ended_at=now)
        self._save(viewing)
        del self._active[viewing_id]
        del self._saved_at[viewing_id]
        return viewing

    def _save(self, viewing):
        with self._connect() as db:
            db.execute("UPDATE viewings SET updated_at=?, ended_at=?, intervals=?, last_position=?, skipped=? "
                       "WHERE id=?",
                       (viewing.updated_at.isoformat(), viewing.ended_at.isoformat() if viewing.ended_at else None,
                        json.dumps(viewing.intervals), viewing.last_position, json.dumps(viewing.skipped),
                        viewing.id))

    def list(self, video_id: int) -> tuple[Viewing, ...]:
        with self._connect() as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT * FROM viewings WHERE video_id=? ORDER BY id", (video_id,)).fetchall()
            active = dict(self._active)
        return tuple(self._from_row(row, active) for row in rows)

    def list_all(self, *, connection=None) -> tuple[Viewing, ...]:
        """전체 시청을 한 번에 읽으며 저장 전 진행분도 기존 조회와 같이 반영한다."""
        with (nullcontext(connection) if connection is not None else self._connect()) as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            rows = db.execute("SELECT * FROM viewings ORDER BY id").fetchall()
            active = dict(self._active)
        return tuple(self._from_row(row, active) for row in rows)

    def read_rows(self, *, connection=None) -> ViewingRows:
        """외부 접속을 넘긴 호출자도 records() 파싱 전에 읽기 트랜잭션을 닫는다."""
        with (nullcontext(connection) if connection is not None else self._connect()) as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            rows = db.execute(
                "SELECT id, video_id, duration, intervals, started_at, updated_at, last_position, skipped "
                "FROM viewings ORDER BY id").fetchall()
            active = dict(self._active)
        return ViewingRows(rows, active)

    def summary(self) -> ViewingSummary:
        """시청 없는 영상과 저장 전 진행분을 포함한 상태·수치 일괄 조회."""
        with self._connect() as db:
            db.execute("BEGIN")
            ids = [row[0] for row in db.execute("SELECT id FROM videos").fetchall()]
            snapshot = self.read_rows(connection=db)
        return summarize_viewings(snapshot.records(), ids, self.settings)

    def status_map(self) -> dict[int, ViewingStatus]:
        """시청 없는 영상도 포함하며 저장 전의 진행 중 시청을 즉시 반영한다."""
        return self.summary().statuses

    @staticmethod
    def _from_row(row, active) -> Viewing:
        viewing = active.get(row["id"])
        if viewing is not None:
            return viewing
        return Viewing(
            row["id"], row["video_id"], row["duration"], datetime.fromisoformat(row["started_at"]),
            datetime.fromisoformat(row["updated_at"]),
            datetime.fromisoformat(row["ended_at"]) if row["ended_at"] else None,
            tuple(tuple(pair) for pair in json.loads(row["intervals"])), row["last_position"],
            tuple(tuple(pair) for pair in json.loads(row["skipped"])),
        )

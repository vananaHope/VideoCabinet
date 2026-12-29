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
from threading import Lock
from operator import attrgetter
from typing import Collection, Iterable, Iterator, NamedTuple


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
    last_counted_at: datetime | None = None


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
    intervals: str | None = None
    skipped: str | None = None

    @property
    def counted_seconds(self) -> float:
        return self.played_seconds if self.covered_seconds is None else self.covered_seconds


SAME_VIEWING = ("started_at", "updated_at", "duration", "intervals", "skipped")
_same_viewing_key = attrgetter(*SAME_VIEWING)


class ViewingSnapshot:
    """한 시점의 시청 기록을 영상별로 묶은 것. 추천과 통계가 이 위에서 계산한다(#496).

    `per_video`는 영상마다 그 영상의 기록만으로 구하는 값을 돌려준다. 저장소가 만든 스냅샷은 그 값을 남겨 두고,
    기록이 바뀐 영상만 다시 계산한다. 그래서 갱신 비용이 시청 기록 수가 아니라 바뀐 영상 수를 따른다.
    """
    __slots__ = ("by_video", "_records", "_stored", "_computed", "_shared")

    def __init__(self, by_video, records, *, stored=None, computed=None, shared=None):
        # 영상 ID → 그 영상의 기록. 기록이 없는 영상은 들어 있지 않다.
        self.by_video: dict[int, tuple[ViewingRecord, ...]] = by_video
        # 전체 기록(ID 순), 또는 처음 물을 때 그것을 만드는 함수.
        self._records = records
        # 저장된 그대로인 영상별 기록. 이 튜플로 계산한 값만 남겨 둔다(진행분을 겹친 기록은 남기지 않는다).
        self._stored = stored if stored is not None else {}
        self._computed: "_Computed | None" = computed
        self._shared: "_SharedViewings | None" = shared

    @classmethod
    def of(cls, records: Iterable[ViewingRecord]) -> "ViewingSnapshot":
        """저장소 없이 기록만으로 만든다. 계산한 값을 남겨 두지 않는다."""
        records = tuple(records)
        by_video: dict[int, list[ViewingRecord]] = {}
        for record in records:
            by_video.setdefault(record.video_id, []).append(record)
        return cls({video_id: tuple(own) for video_id, own in by_video.items()}, records)

    def records(self) -> tuple[ViewingRecord, ...]:
        if callable(self._records):
            self._records = self._records()
        return self._records

    def without_repeats(self, visible: Collection[int]) -> "ViewingSnapshot":
        """여러 영상에 있는 같은 시청을 한 영상의 것으로만 담는다. visible에 있는 영상이 먼저다."""
        if self._shared is None:
            self._shared = _SharedViewings(self.by_video, _Repeats(self.records()).groups(), {})
        left = self._shared.left(visible)
        if not left:
            return self
        by_video, stored, whole = dict(self.by_video), dict(self._stored), self._shared.by_video
        for video_id, own in left.items():
            if by_video[video_id] is not whole[video_id]:
                dropped = {record.id for record in whole[video_id]} - {record.id for record in own}
                by_video[video_id] = tuple(record for record in by_video[video_id] if record.id not in dropped)
            else:
                by_video[video_id] = own
            if not own:
                del by_video[video_id]
                stored.pop(video_id, None)
            elif video_id in stored:
                stored[video_id] = own
        return ViewingSnapshot(by_video, lambda: tuple(sorted(record for own in by_video.values() for record in own)),
                               stored=stored, computed=self._computed)

    def __eq__(self, other):
        """담긴 기록이 같으면 같은 스냅샷이다."""
        return self.by_video == other.by_video if isinstance(other, ViewingSnapshot) else NotImplemented

    __hash__ = None

    def per_video(self, key, compute) -> dict:
        """기록이 있는 영상마다 compute(영상의 기록)의 값. key는 계산의 종류와 그 설정을 구별한다."""
        table = self._computed.table(key) if self._computed is not None else None
        if table is not None and len(table) > len(self._stored):
            # 기록이 모두 사라진 영상의 값을 버린다. 다른 스레드가 같은 표에 값을 더하는 중일 수 있어 복사본을 돈다.
            for video_id in list(table):
                if video_id not in self._stored:
                    table.pop(video_id, None)
        values = {}
        for video_id, records in self.by_video.items():
            known = table.get(video_id) if table is not None else None
            if known is None or known[0] is not records:
                known = (records, compute(records))
                if table is not None and self._stored.get(video_id) is records:
                    table[video_id] = known
            values[video_id] = known[1]
        return values


class _Computed:
    """영상별 기록에서 계산해 둔 값. 그 영상의 기록 튜플이 바뀌면(새로 읽으면) 맞지 않는 값이 된다."""
    _KINDS = 6  # 통계는 시간대마다 따로 계산한다. 시간대를 계속 바꿔 불러도 표가 쌓이지 않게 한다.

    def __init__(self):
        self._lock = Lock()
        self._tables: dict[object, dict[int, tuple]] = {}

    def table(self, key) -> dict[int, tuple]:
        with self._lock:
            table = self._tables.pop(key, None)
            if table is None:
                # 가장 오래 안 쓴 종류부터 버린다.
                while len(self._tables) >= self._KINDS:
                    del self._tables[next(iter(self._tables))]
                table = {}
            self._tables[key] = table
            return table


@dataclass(frozen=True)
class ViewingSummary:
    statuses: dict[int, ViewingStatus]
    statistics: dict[int, VideoViewingStatistics]
    viewings: ViewingSnapshot

    @property
    def records(self) -> tuple[ViewingRecord, ...]:
        return self.viewings.records()


@dataclass(slots=True)
class _ViewingState:
    """단일·일괄 조회가 공유하는 상태 계산. 통계 합계는 만들지 않는다."""
    finished_count: int = 0
    viewing_count: int = 0
    has_abandoned: bool = False
    last_viewed_at: datetime | None = None
    last_counted_at: datetime | None = None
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
        if kind != ViewingKind.GLANCE and (self.last_counted_at is None or updated > self.last_counted_at):
            self.last_counted_at = updated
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
            point / self.last_duration * 100 if point is not None else None, self.last_viewed_at,
            self.last_counted_at)


@dataclass(slots=True)
class _ViewingTotals(_ViewingState):
    seconds: float = 0.0


def summarize_viewings(records: Iterable[ViewingRecord], video_ids: Iterable[int],
                       settings: ViewingSettings) -> ViewingSummary:
    """전체 기간의 상태와 수치를 영상별로 계산한다. DB·Qt와 무관하다."""
    return _summary(ViewingSnapshot.of(records), video_ids, settings)


def _summary(viewings: ViewingSnapshot, video_ids: Iterable[int], settings: ViewingSettings) -> ViewingSummary:
    summaries = video_summaries(viewings, settings)
    no_viewings = _ViewingState().status(settings)
    statuses, statistics = {}, {}
    for video_id in video_ids:
        summary = summaries.get(video_id)
        if summary is None:
            statuses[video_id], statistics[video_id] = no_viewings, VideoViewingStatistics(video_id)
        else:
            statuses[video_id], statistics[video_id] = summary
    return ViewingSummary(statuses, statistics, viewings)


def video_summaries(viewings: ViewingSnapshot,
                    settings: ViewingSettings) -> dict[int, tuple[ViewingStatus, VideoViewingStatistics]]:
    """기록이 있는 영상마다 전체 기간의 상태와 수치."""
    return viewings.per_video(("summary", settings), lambda records: _video_summary(records, settings))


def counted_viewings(viewings: ViewingSnapshot,
                     settings: ViewingSettings) -> dict[int, tuple[tuple[datetime, float], ...]]:
    """기록이 있는 영상마다 틀어보기가 아닌 시청의 (시작 시각, 재생 시간). 기록 순서(ID 순)를 지킨다.

    추천의 취향 점수와 기간 통계가 같은 값을 쓴다. 분류와 시각 해석은 영상의 기록이 바뀔 때만 다시 한다.
    """
    return viewings.per_video(("counted", settings), lambda records: _counted(records, settings))


def _counted(records: tuple[ViewingRecord, ...], settings: ViewingSettings) -> tuple[tuple[datetime, float], ...]:
    counted, parse, glance = [], datetime.fromisoformat, ViewingKind.GLANCE
    # 기록 수만큼 도는 곳이라 필드를 한 번에 푼다. 판정 길이는 ViewingRecord.counted_seconds와 같다.
    for _, _, duration, played, started, _, _, covered, _, _ in records:
        if classify_viewing(played if covered is None else covered, duration, settings) is glance:
            continue
        counted.append((parse(started) if type(started) is str else started, played))
    return tuple(counted)


def _video_summary(records: tuple[ViewingRecord, ...],
                   settings: ViewingSettings) -> tuple[ViewingStatus, VideoViewingStatistics]:
    """영상 하나의 시청 기록(하나 이상)으로 상태와 수치를 계산한다."""
    total = _ViewingTotals()
    for record in records:
        if total.add(record, settings) != ViewingKind.GLANCE:
            total.seconds += record.played_seconds
    return total.status(settings), VideoViewingStatistics(
        records[0].video_id, total.viewing_count, total.seconds,
        total.last_viewed_at.isoformat() if total.last_viewed_at is not None else None)


@dataclass(frozen=True)
class ViewingRows:
    """읽기 트랜잭션 안에서 확보한 저장된 시청 기록과 불변 진행분의 스냅샷."""
    rows: tuple[ViewingRecord, ...]
    active: dict[int, Viewing]

    def records(self) -> Iterator[ViewingRecord]:
        """저장된 기록을 ID 순으로 돌려주되 진행 중인 시청은 저장 전 진행분으로 바꾼다."""
        if not self.active:
            yield from self.rows
            return
        for record in self.rows:
            active = self.active.get(record.id)
            yield record if active is None else _active_record(active)


def _active_record(viewing: Viewing) -> ViewingRecord:
    return ViewingRecord(viewing.id, viewing.video_id, viewing.duration, viewing.played_seconds,
                         viewing.started_at, viewing.updated_at, viewing.last_position, viewing.counted_seconds,
                         json.dumps(viewing.intervals), json.dumps(viewing.skipped))


def _stored_record(row) -> ViewingRecord:
    """저장 구간은 report_position에서 이미 병합했다."""
    intervals, skipped = json.loads(row["intervals"]), json.loads(row["skipped"])
    seconds = sum(end - start for start, end in intervals)
    covered = counted_seconds(intervals, skipped, row["duration"]) if skipped else seconds
    return ViewingRecord(row["id"], row["video_id"], row["duration"], seconds,
                         row["started_at"], row["updated_at"], row["last_position"], covered, row["intervals"], row["skipped"])


class _StoredViewings:
    """DB에 저장된 시청 기록을 읽어 둔 것. 시청이 바뀐 영상만 다시 읽는다.

    `viewing_changes`는 시청 행이 더해지거나 바뀌거나 지워질 때마다 트리거가 그 영상의 표식을 새로 쓴 표다.
    읽어 둔 표식과 다른 영상만 다시 읽으므로 비용이 시청 기록 수가 아니라 바뀐 영상 수를 따른다.
    """
    _COLUMNS = "id, video_id, duration, intervals, started_at, updated_at, last_position, skipped"

    def __init__(self):
        self._lock = Lock()
        self._marks: dict[int, int] | None = None
        self._records: dict[int, ViewingRecord] = {}
        self._by_video: dict[int, tuple[ViewingRecord, ...]] = {}
        # 바뀐 것이 없으면 같은 스냅샷을 돌려준다. 전체 기록 튜플도 바뀔 때만 다시 만든다.
        self._repeats = _Repeats()
        self._own: dict[int, tuple[ViewingRecord, ...]] = {}
        self._snapshot = _StoredSnapshot(self._records, _SharedViewings(self._by_video, (), self._own))
        self.computed = _Computed()

    def read(self, db) -> "_StoredSnapshot":
        """db의 읽기 트랜잭션이 보는 시점의 기록. 호출자가 트랜잭션을 연 채로 부른다."""
        with self._lock:
            marks = dict(db.execute("SELECT video_id, mark FROM viewing_changes").fetchall())
            if self._marks is None:
                rows = db.execute(f"SELECT {self._COLUMNS} FROM viewings ORDER BY id").fetchall()
                self._replace({row["video_id"] for row in rows}, rows)
            else:
                changed = [video_id for video_id, mark in marks.items() if self._marks.get(video_id) != mark]
                changed.extend(video_id for video_id in self._marks if video_id not in marks)
                rows = []
                for start in range(0, len(changed), 500):
                    part = changed[start:start + 500]
                    rows.extend(db.execute(f"SELECT {self._COLUMNS} FROM viewings WHERE video_id IN "
                                           f"({','.join('?' * len(part))}) ORDER BY id", part).fetchall())
                if changed:
                    self._replace(changed, rows)
            self._marks = marks
            return self._snapshot

    def _replace(self, video_ids, rows) -> None:
        """video_ids의 기록을 rows(ID 순)로 바꾼다."""
        # 스냅샷을 받아 간 호출자가 읽는 동안 바뀌지 않게 새 사전으로 바꿔 끼운다.
        records, by_video = dict(self._records), dict(self._by_video)
        for video_id in video_ids:
            for record in by_video.pop(video_id, ()):
                del records[record.id]
                self._repeats.remove(record)
        last = next(reversed(records), 0)
        in_order = True
        fresh: dict[int, list[ViewingRecord]] = {}
        for row in rows:
            record = _stored_record(row)
            fresh.setdefault(record.video_id, []).append(record)
            in_order = in_order and record.id > last
            last = record.id
            records[record.id] = record
            self._repeats.add(record)
        if not in_order:
            # 바뀐 영상의 기록이 다른 영상의 기록 사이에 끼어야 한다(영상을 옮긴 시청, 여러 영상이 함께 바뀜).
            records = dict(sorted(records.items()))
        for video_id, stored in fresh.items():
            by_video[video_id] = tuple(stored)
        self._records, self._by_video = records, by_video
        self._snapshot = _StoredSnapshot(records, _SharedViewings(by_video, self._repeats.groups(), self._own))


class _Repeats:
    def __init__(self, records: Iterable[ViewingRecord] = ()):
        self._by_start: dict[str | datetime, tuple[ViewingRecord, ...]] = {}
        self._groups: dict[str | datetime, tuple[tuple[ViewingRecord, ...], ...]] = {}
        for record in records:
            self.add(record)

    def add(self, record: ViewingRecord) -> None:
        self._set(record.started_at, (*self._by_start.get(record.started_at, ()), record))

    def remove(self, record: ViewingRecord) -> None:
        self._set(record.started_at, tuple(other for other in self._by_start[record.started_at] if other.id != record.id))

    def groups(self) -> tuple[tuple[ViewingRecord, ...], ...]:
        return tuple(group for groups in self._groups.values() for group in groups)

    def _set(self, started_at: str | datetime, records: tuple[ViewingRecord, ...]) -> None:
        self._groups.pop(started_at, None)
        if not records:
            del self._by_start[started_at]
            return
        self._by_start[started_at] = records
        if len(records) == 1:
            return
        same: dict[tuple, list[ViewingRecord]] = {}
        for record in records:
            if record.intervals is not None:
                same.setdefault(_same_viewing_key(record), []).append(record)
        groups = tuple(tuple(group) for group in same.values() if len({record.video_id for record in group}) > 1)
        if groups:
            self._groups[started_at] = groups


class _SharedViewings:
    __slots__ = ("by_video", "_groups", "_videos", "_own", "_last")

    def __init__(self, by_video: dict[int, tuple[ViewingRecord, ...]], groups: tuple[tuple[ViewingRecord, ...], ...],
                 own: dict[int, tuple[ViewingRecord, ...]]):
        self.by_video, self._groups = by_video, groups
        self._videos = frozenset(record.video_id for group in groups for record in group)
        self._own, self._last = own, None

    def left(self, visible: Collection[int]) -> dict[int, tuple[ViewingRecord, ...]]:
        if not self._groups:
            return {}
        visible = self._videos.intersection(visible)
        last = self._last
        if last is None or last[0] != visible:
            self._last = last = visible, self._left(visible)
        return last[1]

    def _left(self, visible: frozenset[int]) -> dict[int, tuple[ViewingRecord, ...]]:
        dropped: dict[int, set[int]] = {}
        for group in self._groups:
            owner = max(group, key=lambda record: (record.video_id in visible, record.id)).video_id
            for record in group:
                if record.video_id != owner:
                    dropped.setdefault(record.video_id, set()).add(record.id)
        left = {}
        for video_id, ids in dropped.items():
            own = tuple(record for record in self.by_video[video_id] if record.id not in ids)
            known = self._own.get(video_id)
            left[video_id] = self._own[video_id] = known if known == own else own
        return left


class _StoredSnapshot:
    """읽어 둔 기록의 한 시점. 사전은 만든 뒤 바뀌지 않는다."""
    __slots__ = ("by_video", "shared", "_by_id", "_records")

    def __init__(self, by_id: dict[int, ViewingRecord], shared: _SharedViewings):
        self.by_video, self.shared, self._by_id, self._records = shared.by_video, shared, by_id, None

    def records(self) -> tuple[ViewingRecord, ...]:
        """전체 기록(ID 순). 처음 물을 때 한 번 만든다."""
        if self._records is None:
            self._records = tuple(self._by_id.values())
        return self._records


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
                -- 시청이 바뀐 영상의 표식. 어떤 연결이 쓰든 트리거가 남기므로 읽어 둔 기록을 믿을 수 있다.
                CREATE TABLE IF NOT EXISTS viewing_changes (
                    video_id INTEGER PRIMARY KEY,
                    mark INTEGER NOT NULL
                );
                -- 지우고 다시 넣는다. OR REPLACE는 바깥 문장이 OR IGNORE면 무시되어 표식이 남지 않는다.
                -- REPLACE의 암시적 삭제는 외부 연결의 recursive_triggers 설정에 따라 통지되지 않는다.
                CREATE TRIGGER IF NOT EXISTS viewings_replacing BEFORE INSERT ON viewings
                WHEN EXISTS (SELECT 1 FROM viewings WHERE id = NEW.id AND video_id != NEW.video_id) BEGIN
                    DELETE FROM viewing_changes WHERE video_id = (SELECT video_id FROM viewings WHERE id = NEW.id);
                    INSERT INTO viewing_changes SELECT video_id, random() FROM viewings WHERE id = NEW.id;
                END;
                CREATE TRIGGER IF NOT EXISTS viewings_inserted AFTER INSERT ON viewings BEGIN
                    DELETE FROM viewing_changes WHERE video_id = NEW.video_id;
                    INSERT INTO viewing_changes VALUES (NEW.video_id, random());
                END;
                CREATE TRIGGER IF NOT EXISTS viewings_updated AFTER UPDATE ON viewings BEGIN
                    DELETE FROM viewing_changes WHERE video_id IN (OLD.video_id, NEW.video_id);
                    INSERT INTO viewing_changes VALUES (OLD.video_id, random());
                    INSERT INTO viewing_changes SELECT NEW.video_id, random() WHERE NEW.video_id != OLD.video_id;
                END;
                CREATE TRIGGER IF NOT EXISTS viewings_deleted AFTER DELETE ON viewings BEGIN
                    DELETE FROM viewing_changes WHERE video_id = OLD.video_id;
                    INSERT INTO viewing_changes VALUES (OLD.video_id, random());
                END;
                UPDATE viewings SET ended_at = updated_at WHERE ended_at IS NULL;
            """)
        self._stored = _StoredViewings()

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

    def snapshot(self, *, connection=None) -> ViewingSnapshot:
        """저장된 시청 기록과 저장 전 진행분을 같은 순간에 확보한다."""
        return self._snapshot(*self._read(connection))

    def _snapshot(self, stored: _StoredSnapshot, active: dict[int, Viewing]) -> ViewingSnapshot:
        if not active:
            return ViewingSnapshot(stored.by_video, stored.records, stored=stored.by_video,
                                   computed=self._stored.computed, shared=stored.shared)
        # 보고 있는 영상만 진행분을 겹친 새 기록으로 바꾼다. 그 영상의 값은 물을 때마다 다시 계산된다.
        by_video = dict(stored.by_video)
        for video_id in {viewing.video_id for viewing in active.values()}:
            own = stored.by_video.get(video_id)
            if own is not None:
                by_video[video_id] = tuple(ViewingRows(own, active).records())
        return ViewingSnapshot(by_video, lambda: tuple(ViewingRows(stored.records(), active).records()),
                               stored=stored.by_video, computed=self._stored.computed, shared=stored.shared)

    def _read(self, connection=None, *, with_video_ids=False):
        with (nullcontext(connection) if connection is not None else self._connect()) as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            # 진행분을 먼저 복사한다. 그 뒤에 끝난 시청은 저장된 행과 진행분 양쪽에 있어도 진행분이 이긴다.
            active = dict(self._active)
            ids = [row[0] for row in db.execute("SELECT id FROM videos").fetchall()] if with_video_ids else None
            stored = self._stored.read(db)
        return (stored, active, ids) if with_video_ids else (stored, active)

    def summary(self) -> ViewingSummary:
        """시청 없는 영상과 저장 전 진행분을 포함한 상태·수치 일괄 조회."""
        stored, active, ids = self._read(with_video_ids=True)
        return _summary(self._snapshot(stored, active), ids, self.settings)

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

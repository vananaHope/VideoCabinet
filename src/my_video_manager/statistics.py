"""시청 통계의 순수 계산과 일괄 조회 어댑터. 결과는 asdict 후 JSON으로 보낼 수 있다."""

from .translation_source import ONSCREEN, TRANSCRIPT

from dataclasses import dataclass
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta, tzinfo
import json
from typing import Iterable

from .viewing import (VideoViewingStatistics, Viewing, ViewingRecord, ViewingSettings,
                      ViewingSnapshot, _ViewingState, counted_seconds, counted_viewings, merge_intervals,
                      summarize_viewings, video_summaries)


@dataclass(frozen=True)
class StatisticsVideo:
    """통계에 필요한 영상 정보만 담는 입력. 자막 유무는 기존 has_transcript와 같다."""
    id: int
    title: str
    registered_at: datetime
    excluded: bool = False
    missing: bool = False
    has_subtitles: bool = False
    highlight_count: int = 0


@dataclass(frozen=True)
class DailyViewingStatistics:
    date: str
    watched_seconds: float
    viewing_count: int


@dataclass(frozen=True)
class TopViewedVideo:
    video_id: int
    title: str
    watched_seconds: float
    viewing_count: int
    excluded: bool
    missing: bool


@dataclass(frozen=True)
class LibraryStatistics:
    finished_count: int
    abandoned_count: int
    unwatched_count: int
    subtitled_video_count: int
    highlight_count: int


@dataclass(frozen=True)
class ViewingStatistics:
    days: int
    start_date: str
    end_date: str
    watched_seconds: float
    viewing_count: int
    previous_watched_seconds: float
    previous_viewing_count: int
    # None은 화면의 "이전 기록 없음"에 해당한다. 0%와 구별한다.
    watched_seconds_change_percent: float | None
    viewing_count_change_percent: float | None
    watched_video_count: int
    watched_day_count: int
    longest_streak_days: int
    added_video_count: int
    average_seconds: float
    daily: tuple[DailyViewingStatistics, ...]
    top_videos: tuple[TopViewedVideo, ...]
    library: LibraryStatistics


@dataclass(frozen=True)
class DistributionBucket:
    label: str
    video_count: int


@dataclass(frozen=True)
class LibraryInventory:
    video_count: int
    duration_seconds: float
    known_size_bytes: int
    unknown_size_count: int
    all_watched_seconds: float
    korean_subtitled_count: int
    never_played_count: int
    highlighted_video_count: int
    tagged_video_count: int
    duplicate_video_count: int
    duration_distribution: tuple[DistributionBucket, ...]
    format_distribution: tuple[DistributionBucket, ...]
    resolution_distribution: tuple[DistributionBucket, ...]
    resolution_pending_count: int
    resolution_pending_description: str


@dataclass(frozen=True)
class StatisticsDashboard:
    period: ViewingStatistics
    weekday_seconds: tuple[float, ...]
    hourly_seconds: tuple[float, ...]
    inventory: LibraryInventory


def _records(viewings: Iterable[Viewing]) -> Iterable[ViewingRecord]:
    """임의 구간도 받는 순수 API의 입력 어댑터. 저장소 조회 경로에서는 쓰지 않는다."""
    for viewing in viewings:
        seconds = sum(end - start for start, end in merge_intervals(viewing.intervals, viewing.duration))
        yield ViewingRecord(viewing.id, viewing.video_id, viewing.duration, seconds,
                            viewing.started_at, viewing.updated_at, viewing.last_position,
                            counted_seconds(merge_intervals(viewing.intervals, viewing.duration), viewing.skipped,
                                            viewing.duration), json.dumps(viewing.intervals), json.dumps(viewing.skipped))


class _LocalDates:
    """기간의 로컬 자정을 한 번만 변환하고 시작 시각을 이진 검색한다."""

    def __init__(self, tz: tzinfo | None, *, system_local: bool = False):
        self.tz, self.system_local = tz, system_local

    def prepare(self, first: date, last: date):
        self.dates = [first + timedelta(days=i) for i in range((last - first).days + 2)]
        self.boundaries = [datetime.combine(day, datetime.min.time(), self.tz).timestamp()
                           for day in self.dates]
        # 유효한 UTC offset은 하루 미만이다. 두 offset의 날짜 차이까지 여유를 둔다.
        self.earliest = (first - timedelta(days=2)).isoformat()
        self.latest = (last + timedelta(days=2)).isoformat()

    def __call__(self, value: str | datetime) -> date:
        if isinstance(value, str) and len(value) >= 10 and value[4] == '-' and value[7] == '-':
            if value[:10] < self.earliest or value[:10] > self.latest:
                return self.dates[0] - timedelta(days=1)
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        # 같은 행의 요일·시간대 집계에서도 이미 파싱한 시작 시각을 사용한다.
        self.parsed = value
        if self.tz is None and not self.system_local:
            return value.date()
        if self.tz is not None and (value.tzinfo is None or value.tzinfo is self.tz):
            # 기존 순수 API는 이미 로컬인 시각(존재하지 않는 시각 포함)을 그대로 받는다.
            return value.date()
        index = bisect_right(self.boundaries, value.timestamp()) - 1
        return self.dates[index] if index >= 0 else self.dates[0] - timedelta(days=1)


class _LocalStarts:
    """시청 시작 시각의 로컬 날짜와 시(時). 날짜 규칙은 _LocalDates와 같고 기간에 매이지 않는다.

    로컬 자정을 날짜마다 한 번만 구해 이어 붙여 두고 시작 시각을 이진 검색한다. 하루가 꼭 24시간인 날은
    자정부터 흐른 시간으로 시를 구하고, 시간대가 바뀌는 날만 시각을 직접 변환한다.
    """
    _SPAN = 20000  # 이어 붙여 두는 자정의 최대 일수. 이보다 동떨어진 시각은 하나씩 변환한다.

    def __init__(self, tz: tzinfo | None, *, system_local: bool = False, hours: bool = False):
        self.tz, self.system_local, self.hours = tz, system_local, hours
        self._first = 0  # _bounds[0]의 날짜(toordinal)
        self._bounds: list[float] = []
        self._midnights: dict[int, float] = {}

    def _midnight(self, ordinal: int) -> float:
        return datetime.combine(date.fromordinal(ordinal), datetime.min.time(), self.tz).timestamp()

    def _cover(self, ordinal: int) -> bool:
        """그 날짜 앞뒤의 자정까지 이어 붙인다. 너무 동떨어진 날짜면 그대로 두고 False."""
        low, high = ordinal - 1, ordinal + 2
        if not self._bounds:
            self._first, self._bounds = low, [self._midnight(day) for day in range(low, high + 1)]
            return True
        last = self._first + len(self._bounds) - 1
        if max(last, high) - min(self._first, low) > self._SPAN:
            return False
        if low < self._first:
            self._bounds[:0] = [self._midnight(day) for day in range(low, self._first)]
            self._first = low
        if high > last:
            self._bounds.extend(self._midnight(day) for day in range(last + 1, high + 1))
        return True

    def _apart(self, moment: float, local: datetime) -> tuple[int, int | None]:
        ordinal = local.toordinal()
        midnights = self._midnights
        for day in (ordinal - 1, ordinal, ordinal + 1, ordinal + 2):
            if day not in midnights:
                midnights[day] = self._midnight(day)
        while moment < midnights[ordinal]:
            ordinal -= 1
            if ordinal not in midnights:
                midnights[ordinal] = self._midnight(ordinal)
        while moment >= midnights[ordinal + 1]:
            ordinal += 1
            if ordinal + 1 not in midnights:
                midnights[ordinal + 1] = self._midnight(ordinal + 1)
        return ordinal, local.hour

    def __call__(self, started: datetime) -> tuple[int, int | None]:
        """(날짜의 toordinal, 시). 시는 hours일 때만 구한다."""
        tz = self.tz
        if tz is not None and (started.tzinfo is None or started.tzinfo is tz):
            # 이미 그 시간대의 로컬 시각(존재하지 않는 시각 포함)은 그대로 받는다.
            return started.toordinal(), started.hour
        if tz is None and not self.system_local:
            return started.toordinal(), started.astimezone().hour if self.hours else None
        # 로컬 자정이 그 시각 이하인 마지막 날짜. 자정이 없거나 겹치는 날에도 _LocalDates의 경계 검색과 같다.
        moment, bounds = started.timestamp(), self._bounds
        if not bounds or not bounds[0] <= moment < bounds[-1]:
            local = started.astimezone(tz)
            if not self._cover(local.toordinal()) or not self._bounds[0] <= moment < self._bounds[-1]:
                return self._apart(moment, local)
            bounds = self._bounds
        index = bisect_right(bounds, moment) - 1
        if not self.hours:
            return self._first + index, None
        midnight = bounds[index]
        if bounds[index + 1] - midnight == 86400:
            return self._first + index, int((moment - midnight) // 3600)
        return self._first + index, started.astimezone(tz).hour


def _system_zone(today: date) -> tuple:
    """지금의 시스템 시간대를 구별하는 값: 올해 네 시점의 UTC 오프셋."""
    return tuple(datetime(today.year, month, 1, 12).astimezone().utcoffset() for month in (1, 4, 7, 10))


@dataclass(frozen=True)
class _VideoDays:
    """영상 하나의 틀어보기 아닌 시청을 시작한 로컬 날짜별로 미리 합친 것(#496).

    기간 통계는 영상마다 기간에 드는 날짜만 훑는다. 그 비용은 시청 기록 수가 아니라
    기간 안에 본 날 수를 따른다.
    """
    ordinals: tuple[int, ...]  # 날짜(date.toordinal), 오름차순
    seconds: tuple[float, ...]
    counts: tuple[int, ...]
    # 요일·시간대 활동용. 날짜 * 24 + 시, 오름차순. 시를 구하지 않았으면 비어 있다.
    slots: tuple[int, ...] = ()
    slot_seconds: tuple[float, ...] = ()


def _video_days(viewings: tuple[tuple[datetime, float], ...], starts: _LocalStarts) -> _VideoDays | None:
    """viewings는 틀어보기가 아닌 시청의 (시작 시각, 재생 시간)이다."""
    seconds: dict[int, float] = {}
    counts: dict[int, int] = {}
    slots: dict[int, float] = {}
    for started, played in viewings:
        try:
            ordinal, hour = starts(started)
        except (OverflowError, OSError, ValueError):
            # 로컬 시각으로 바꿀 수 없을 만큼 먼 시각은 어느 통계 기간에도 들지 않는다.
            continue
        seconds[ordinal] = seconds.get(ordinal, 0.0) + played
        counts[ordinal] = counts.get(ordinal, 0) + 1
        if hour is not None:
            slot = ordinal * 24 + hour
            slots[slot] = slots.get(slot, 0.0) + played
    if not seconds:
        return None
    ordinals, ordered = tuple(sorted(seconds)), tuple(sorted(slots))
    return _VideoDays(ordinals, tuple(seconds[day] for day in ordinals), tuple(counts[day] for day in ordinals),
                      ordered, tuple(slots[slot] for slot in ordered))


def video_viewing_statistics(
    viewings: Iterable[Viewing], video_ids: Iterable[int],
    settings: ViewingSettings = ViewingSettings(),
) -> dict[int, VideoViewingStatistics]:
    """기간 제한 없는 수치. 시청 없는 영상도 0/None으로 반환한다."""
    return summarize_viewings(_records(viewings), video_ids, settings).statistics


def viewing_statistics(
    viewings: Iterable[Viewing], videos: Iterable[StatisticsVideo],
    days: int, today: date, tz: tzinfo | None,
    settings: ViewingSettings = ViewingSettings(),
) -> ViewingStatistics:
    """오늘 포함 최근 days일과 바로 앞의 같은 일수 기간을 비교한다.

    tz를 지정하면 시작/등록 시각을 그 시간대로 변환한다. naive 시각은 해당
    시간대의 로컬 시각으로 해석한다. tz=None이면 입력이 이미 로컬 시각이어야
    한다. 출력 날짜/시각은 ISO 문자열이고 시간은 영상 기준 초다.
    라이브러리 현황은 전체 기간이며 제외 영상만 뺀다.
    """
    return _period_statistics(ViewingSnapshot.of(_records(viewings)), videos, days, today, _LocalDates(tz), settings)


def _period_statistics(viewings: ViewingSnapshot, videos, days, today, local_date, settings,
                       activity=None) -> ViewingStatistics:
    if type(days) is not int or days not in (7, 30, 90, 365):
        raise ValueError("통계 기간은 7·30·90·365일 중 하나여야 합니다.")
    start = today - timedelta(days=days - 1)
    previous_start = start - timedelta(days=days)
    local_date.prepare(previous_start, today)
    videos = {video.id: video for video in videos}
    daily_seconds = [0.0] * days
    daily_counts = [0] * days
    video_seconds: dict[int, float] = {}
    video_counts: dict[int, int] = {}
    previous_seconds, previous_count = 0.0, 0
    summaries = video_summaries(viewings, settings)
    once = viewings.without_repeats({video.id for video in videos.values() if not video.excluded})
    # 요일·시간대 활동을 볼 때만 시(時)를 구한다. 시를 구한 값은 기간 통계에도 그대로 쓴다.
    hours = activity is not None
    starts = _LocalStarts(local_date.tz, system_local=local_date.system_local, hours=hours)
    counted = counted_viewings(once, settings)
    # 시스템 시간대로 셀 때는 그 시간대의 표식을 키에 넣는다. 실행 중에 시스템 시간대가 바뀌면 다시 계산한다.
    zone = local_date.tz if local_date.tz is not None else _system_zone(today)
    video_days = once.per_video(("days", settings, zone, local_date.system_local, hours),
                                    lambda records: _video_days(counted[records[0].video_id], starts))
    if activity is not None:
        activity.all_time(video_id for video_id in summaries if video_id in videos)
        for video_id, viewed in counted.items():
            if video_id in videos:
                activity.watched_seconds += (summaries[video_id][1].watched_seconds
                                             if once.by_video[video_id] is viewings.by_video[video_id]
                                             else sum(played for _, played in viewed))
    first, begin, end = previous_start.toordinal(), start.toordinal(), today.toordinal()
    for vid, viewed in video_days.items():
        if viewed is None or vid not in videos:
            continue
        ordinals = viewed.ordinals
        for index in range(bisect_left(ordinals, first), len(ordinals)):
            ordinal = ordinals[index]
            if ordinal > end:
                break
            seconds, viewing_count = viewed.seconds[index], viewed.counts[index]
            if ordinal < begin:
                previous_seconds += seconds
                previous_count += viewing_count
                continue
            offset = ordinal - begin
            daily_seconds[offset] += seconds
            daily_counts[offset] += viewing_count
            video_seconds[vid] = video_seconds.get(vid, 0.0) + seconds
            video_counts[vid] = video_counts.get(vid, 0) + viewing_count
        if activity is not None:
            slots = viewed.slots
            for index in range(bisect_left(slots, begin * 24), len(slots)):
                slot = slots[index]
                if slot >= (end + 1) * 24:
                    break
                activity.in_period(slot // 24, slot % 24, viewed.slot_seconds[index])

    watched_seconds, count = sum(daily_seconds), sum(daily_counts)
    longest = streak = 0
    for daily_count in daily_counts:
        streak = streak + 1 if daily_count else 0
        longest = max(longest, streak)
    visible = [video for video in videos.values() if not video.excluded]
    no_viewings = _ViewingState().status(settings)
    statuses = [summaries[video.id][0] if video.id in summaries else no_viewings for video in visible]
    finished_count = sum(status.finished for status in statuses)
    abandoned_count = sum(status.abandoned for status in statuses)
    ranked = sorted(video_counts, key=lambda vid: (
        -video_seconds[vid], -video_counts[vid], videos[vid].title, vid))[:5]
    return ViewingStatistics(
        days, start.isoformat(), today.isoformat(), watched_seconds, count,
        previous_seconds, previous_count,
        (watched_seconds - previous_seconds) / previous_seconds * 100 if previous_seconds else None,
        (count - previous_count) / previous_count * 100 if previous_count else None,
        len(video_counts), sum(value > 0 for value in daily_counts), longest,
        sum(start <= local_date(video.registered_at) <= today for video in visible),
        watched_seconds / count if count else 0.0,
        tuple(DailyViewingStatistics((start + timedelta(days=i)).isoformat(), seconds, daily_counts[i])
              for i, seconds in enumerate(daily_seconds)),
        tuple(TopViewedVideo(vid, videos[vid].title, video_seconds[vid], video_counts[vid],
                             videos[vid].excluded, videos[vid].missing) for vid in ranked),
        LibraryStatistics(finished_count, abandoned_count, len(visible) - finished_count - abandoned_count,
                          sum(video.has_subtitles for video in visible),
                          sum(video.highlight_count for video in visible)),
    )


class _Activity:
    """기간 집계와 함께 전체 이력과 선택 기간의 요일·시간대 활동을 모은다."""
    def __init__(self):
        self.weekdays, self.hours = [0.0] * 7, [0.0] * 24
        self.played = set()
        self.watched_seconds = 0.0

    def all_time(self, played_video_ids):
        """틀어보기만 한 영상도 재생한 영상이다."""
        self.played.update(played_video_ids)

    def in_period(self, ordinal, hour, seconds):
        # date.toordinal을 7로 나눈 나머지가 일요일부터 센 요일이다(1년 1월 1일은 월요일).
        self.weekdays[ordinal % 7] += seconds
        self.hours[hour] += seconds


_FORMAT_NAMES = {'matroska,webm': 'Matroska / WebM', 'matroska': 'Matroska',
                 'webm': 'WebM', 'mov,mp4,m4a,3gp,3g2,mj2': 'MP4 / QuickTime',
                 'mp4': 'MP4', 'mov': 'QuickTime', 'avi': 'AVI', 'mpegts': 'MPEG-TS',
                 'mpeg': 'MPEG', 'flv': 'Flash Video', 'asf': 'ASF / WMV', 'ogg': 'Ogg'}


def format_label(name: str) -> str:
    return _FORMAT_NAMES.get(name, name.upper() or '알 수 없음')


def _inventory(video_rows, sizes, duplicated, korean, highlighted, tagged, revisited, activity):
    visible = [row for row in video_rows if not row['excluded']]
    bands = [0] * 5
    resolutions = [0] * 6
    pending = sum(row['resolution_checked'] == 0 for row in visible)
    formats = {}
    for row in visible:
        # 구간의 최소값 이상으로 묶는다. PAL 576p도 SD, 1600p는 1440p다.
        short_side = min(row['width'] or 0, row['height'] or 0)
        resolutions[bisect_right((720, 1080, 1440, 2160), short_side) if short_side > 0 else 5] += 1
        bands[bisect_right((600, 1800, 3600, 7200), row['duration'])] += 1
        name = format_label(row['format'])
        formats[name] = formats.get(name, 0) + 1
    return LibraryInventory(
        len(visible), sum(row['duration'] for row in visible),
        sum(sizes[row['id']] for row in visible if sizes.get(row['id']) is not None),
        sum(sizes.get(row['id']) is None for row in visible), activity.watched_seconds,
        sum(row['id'] in korean for row in visible),
        sum(row['id'] not in activity.played and row['id'] not in revisited for row in visible),
        sum(row['id'] in highlighted for row in visible), sum(row['id'] in tagged for row in visible),
        sum(row['id'] in duplicated for row in visible),
        tuple(DistributionBucket(label, count) for label, count in zip(
            ('10분 미만', '10~30분', '30~60분', '1~2시간', '2시간 이상'), bands)),
        tuple(DistributionBucket(label, count) for label, count in sorted(formats.items(), key=lambda x: (-x[1], x[0]))),
        tuple(DistributionBucket(label, count) for label, count in zip(
            ('SD', '720p', '1080p', '1440p', '4K 이상', '알 수 없음'), resolutions)),
        pending, f'확인 중 {pending:,}개 포함' if pending else '',
    )


class StatisticsReader:
    """접속·시계·시청 저장소를 주입하는 얇은 일괄 조회 어댑터. DB는 변경하지 않는다."""

    def __init__(self, connect, clock, viewings):
        self._connect, self._clock, self._viewings = connect, clock, viewings

    def video_map(self) -> dict[int, VideoViewingStatistics]:
        return self._viewings.summary().statistics

    def period(self, days: int, *, tz: tzinfo | None = None) -> ViewingStatistics:
        now = self._clock()
        if now.tzinfo is None and tz is not None:
            now = now.replace(tzinfo=tz)
        now = now.astimezone(tz)
        with self._connect() as db:
            db.execute("BEGIN")
            snapshot = self._viewings.snapshot(connection=db)
            locations = db.execute("SELECT DISTINCT video_id FROM locations").fetchall()
            transcripts = db.execute("SELECT video_id FROM transcripts").fetchall()
            highlight_rows = db.execute("SELECT video_id, COUNT(*) FROM highlights GROUP BY video_id").fetchall()
            video_rows = db.execute("SELECT id, title, registered_at, excluded FROM videos").fetchall()
        located = {row[0] for row in locations}
        subtitled = {row[0] for row in transcripts}
        highlights = dict(highlight_rows)
        videos = tuple(StatisticsVideo(
            row["id"], row["title"], datetime.fromisoformat(row["registered_at"]),
            bool(row["excluded"]), row["id"] not in located, row["id"] in subtitled,
            highlights.get(row["id"], 0),
        ) for row in video_rows)
        return _period_statistics(snapshot, videos, days, now.date(),
                                  _LocalDates(tz, system_local=tz is None), self._viewings.settings)

    def dashboard(self, days: int, *, tz: tzinfo | None = None) -> StatisticsDashboard:
        now = self._clock()
        if now.tzinfo is None and tz is not None:
            now = now.replace(tzinfo=tz)
        now = now.astimezone(tz)
        with self._connect() as db:
            db.execute('BEGIN')
            snapshot = self._viewings.snapshot(connection=db)
            video_rows = db.execute('SELECT id, title, registered_at, excluded, duration, format, width, height, resolution_checked FROM videos').fetchall()
        # 현황은 시청 스냅샷과 별개다. 명시적 BEGIN 없이 각 fetch 직후 읽기 잠금을
        # 풀어 시청·자막 작업자의 커밋이 여러 현황 쿼리 전체를 기다리지 않게 한다.
        with self._connect() as db:
            locations = db.execute('SELECT video_id, MAX(CASE WHEN size >= 0 THEN size END), COUNT(*) FROM locations GROUP BY video_id').fetchall()
            transcripts = db.execute('SELECT video_id FROM transcripts').fetchall()
            highlights = db.execute('SELECT video_id, COUNT(*) FROM highlights GROUP BY video_id').fetchall()
            korean = self._korean_subtitled(db)
            tagged_rows = db.execute('SELECT DISTINCT video_id FROM video_tags').fetchall()
            revisited_rows = db.execute('SELECT DISTINCT h.video_id FROM revisits r JOIN highlights h ON h.id = r.highlight_id').fetchall()
        # 확보한 스냅샷으로 트랜잭션 밖에서 기간별 통계를 집계한다.
        sizes, highlight_counts = {row[0]: row[1] for row in locations}, dict(highlights)
        duplicated = {row[0] for row in locations if row[2] > 1}
        subtitled = {row[0] for row in transcripts}
        videos = tuple(StatisticsVideo(
            row['id'], row['title'], datetime.fromisoformat(row['registered_at']),
            bool(row['excluded']), row['id'] not in sizes, row['id'] in subtitled,
            highlight_counts.get(row['id'], 0),
        ) for row in video_rows)
        activity = _Activity()
        period = _period_statistics(snapshot, videos, days, now.date(),
                                    _LocalDates(tz, system_local=tz is None), self._viewings.settings, activity)
        inventory = _inventory(video_rows, sizes, duplicated, korean, highlight_counts,
                               {r[0] for r in tagged_rows}, {r[0] for r in revisited_rows}, activity)
        return StatisticsDashboard(period, tuple(activity.weekdays), tuple(activity.hours), inventory)

    @staticmethod
    def _korean_subtitled(db):
        # LibraryDetails의 TranslationSummary와 같은 확정/현재 요청의 부분 번역 규칙.
        # 번역 행에서 출발하되 큰 번역 테이블도 한 번에 잠그지 않는다. 각 fetch 후
        # autocommit 읽기가 끝나므로 기다리는 시청·자막 쓰기가 다음 묶음 전에 진행된다.
        korean = {row[0] for row in db.execute(
            "SELECT video_id FROM transcripts WHERE spoken_language = 'ko'").fetchall()}
        # 완료 시 targets → lines로 이동한 행도 뒤쪽 스캔에 들어오도록 대상을 먼저 읽는다.
        # 화면 번역 자막도 한국어 번역 줄이다. 원어 자막이 없는 영상도 현재 화면 자막 줄의 번역이면 센다.
        # 표마다 범위는 한 번만 잡고, 두 출처는 같은 묶음 조회 안에서 합친다.
        onscreen_lines = """JOIN onscreen_subtitle_lines l ON l.id = g.line_id
                JOIN onscreen_subtitles s ON s.id = l.generation_id
                JOIN onscreen_subtitle_regions r ON r.id = s.region_id"""
        queries = (
            ('translation_targets', f"""SELECT q.video_id FROM translation_targets g
                JOIN translation_queue q ON q.id = g.queue_id
                JOIN transcripts t ON t.video_id = q.video_id
                JOIN transcript_lines l ON l.id = g.line_id AND l.transcript_id = t.id
                WHERE g.rowid > :lower AND g.rowid <= :upper AND g.text IS NOT NULL AND q.source = :transcript
                UNION SELECT q.video_id FROM translation_targets g
                JOIN translation_queue q ON q.id = g.queue_id
                {onscreen_lines} AND r.video_id = q.video_id
                WHERE g.rowid > :lower AND g.rowid <= :upper AND g.text IS NOT NULL AND q.source = :onscreen"""),
            ('translation_lines', f"""SELECT t.video_id FROM translation_lines g
                JOIN transcript_lines l ON l.id = g.line_id
                JOIN transcripts t ON t.id = l.transcript_id
                WHERE g.rowid > :lower AND g.rowid <= :upper AND g.source = :transcript
                UNION SELECT r.video_id FROM translation_lines g
                {onscreen_lines}
                WHERE g.rowid > :lower AND g.rowid <= :upper AND g.source = :onscreen"""),
        )
        for table, query in queries:
            last_rowid = db.execute(f'SELECT COALESCE(MAX(rowid), 0) FROM {table}').fetchone()[0]
            for lower in range(0, last_rowid, 10000):
                rows = db.execute(query, dict(lower=lower, upper=lower + 10000,
                                              transcript=TRANSCRIPT, onscreen=ONSCREEN)).fetchall()
                korean.update(row[0] for row in rows)
        return korean

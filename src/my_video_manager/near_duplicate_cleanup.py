from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
from typing import Protocol

from .duplicates import (CleanupResult, Duplicates, FileLocation, KeptVideo, UncheckedFolders, forget_locations,
                         subtitles_left_without)
from .highlights import Highlights
from .record_inputs import (RecordKind, SeriesMembership, SourceRecords, TargetRecords, merge_inputs, series_membership,
                            source_records, target_records)
from .record_merge import MergedRecords, combined, merge_records

LENGTHS_DIFFER_SECONDS = 2.0
_READS_BEFORE_LOCKING = 3
_READS_BEFORE_STOPPING = 3
_PLAYED = "정리하는 동안 이 그룹의 영상을 재생해 옮기지 않았습니다. 재생을 끝낸 뒤 다시 정리하세요."
_CHANGED_MIDWAY = "정리하는 동안 합칠 기록이 바뀌어 옮기지 않았습니다. 목록에서 다시 확인한 뒤 정리하세요."
_UNSETTLED = "다른 작업이 기록을 계속 저장하고 있어 옮기지 않았습니다. 잠시 뒤 목록에서 다시 정리하세요."
_UNREADABLE = "합칠 기록을 확인하지 못했습니다."
_CHANGED = "확인한 뒤로 그룹이나 합칠 기록이 바뀌어 정리하지 않았습니다. 새로 고친 목록에서 다시 확인한 뒤 정리하세요."


@dataclass(frozen=True)
class NearCleanupChoice:
    video_ids: tuple[int, ...]
    keep: int

    def __post_init__(self):
        if len(set(self.video_ids)) != len(self.video_ids):
            raise ValueError("같은 영상을 두 번 골랐습니다.")
        if len(self.video_ids) < 2:
            raise ValueError("정리하려면 영상이 둘 이상 있어야 합니다.")
        if self.keep not in self.video_ids:
            raise ValueError("이 그룹에 없는 영상입니다.")

    @property
    def discard(self) -> tuple[int, ...]:
        return tuple(video_id for video_id in self.video_ids if video_id != self.keep)


@dataclass(frozen=True)
class NearCleanupPreview:
    choice: NearCleanupChoice
    files: tuple[FileLocation, ...]
    records: MergedRecords
    disconnects: tuple[Path, ...]
    lengths_differ: bool
    token: str


@dataclass(frozen=True)
class NearCleanupRequest:
    choice: NearCleanupChoice
    token: str


class DiscardState(Enum):
    MERGED = "merged"
    FILES_LEFT = "files_left"
    NOT_MERGED = "not_merged"
    STOPPED = "stopped"


@dataclass(frozen=True)
class DiscardResult:
    video_id: int
    title: str
    state: DiscardState
    files: CleanupResult
    records: MergedRecords = MergedRecords()
    error: str = ""
    changes: tuple[RecordKind, ...] = ()


@dataclass(frozen=True)
class NearCleanupResult:
    keep: int
    discards: tuple[DiscardResult, ...]


@dataclass(frozen=True)
class _Video:
    video_id: int
    title: str
    fingerprint: str
    duration: float
    locations: tuple[FileLocation, ...]

    @property
    def paths(self) -> tuple[Path, ...]:
        return tuple(location.path for location in self.locations)


@dataclass(frozen=True)
class _Group:
    choice: NearCleanupChoice
    videos: dict[int, _Video]
    disconnects: tuple[Path, ...]
    target: TargetRecords
    sources: dict[int, SourceRecords]

    @property
    def token(self) -> str:
        confirmed = (self.choice.keep, self.choice.discard, [list(map(str, self.videos[video_id].paths)) for video_id in self.choice.video_ids],
                     list(map(str, self.disconnects)), [tuple(merge_inputs(source, self.target).values()) for source in self.sources.values()])
        return hashlib.sha256(repr(confirmed).encode()).hexdigest()


@dataclass
class _Run:
    choice: NearCleanupChoice
    kept: KeptVideo
    unchecked: UncheckedFolders
    sources: dict[int, SourceRecords]
    target: TargetRecords | None
    after_commit: Callable[[int, MergedRecords], None]
    changed: dict[int, set[RecordKind]] = field(default_factory=dict)

    def changes(self, source: SourceRecords, target: TargetRecords) -> tuple[RecordKind, ...]:
        expected, now = merge_inputs(self.sources[source.video_id], self.target), merge_inputs(source, target)
        known = self.changed.get(source.video_id, ())
        return tuple(kind for kind in RecordKind if kind in known or now[kind] != expected[kind])

    def merged(self, video_id: int, before: TargetRecords, after: TargetRecords | None,
               later_series: tuple[dict[int, SeriesMembership | None], dict[int, SeriesMembership | None]] = ({}, {})) -> None:
        before_series, after_series = later_series
        for later in self.choice.discard[self.choice.discard.index(video_id) + 1:]:
            source = self.sources[later]
            checked = replace(source, series=before_series[later]) if later in before_series else source
            self.changed[later] = set(self.changes(checked, before))
            if (before_one := before_series.get(later)) is not None and (after_one := after_series.get(later)) is not None:
                if after_one != before_one and source.series == before_one:
                    self.sources[later] = replace(source, series=after_one)
        self.target = after


class _Stopped(Exception):
    def __init__(self, problem: str, changes: tuple[RecordKind, ...] = ()):
        super().__init__(problem)
        self.changes = changes


class SettleQueues(Protocol):
    def __call__(self, db, source: int, target: int, records: MergedRecords) -> None: ...


class NearDuplicateCleaner:
    def __init__(self, connect, duplicates: Duplicates, highlights: Highlights,
                 is_group: Callable[[tuple[int, ...]], bool], settle_queues: SettleQueues):
        self._connect, self._duplicates, self._highlights = connect, duplicates, highlights
        self._is_group, self._settle_queues = is_group, settle_queues
        self._played: set[int] = set()

    def playback_started(self, session, position) -> None:
        self._played.add(session.video_id)

    def playback_position(self, session, position, seeked) -> None:
        pass

    def playback_ended(self, session, position) -> None:
        pass

    def preview(self, choice: NearCleanupChoice) -> NearCleanupPreview:
        with self._connect() as db:
            for _ in range(_READS_BEFORE_LOCKING):
                with _undone(db, "BEGIN"):
                    version, group = _data_version(db), _group(db, choice)
                token = group.token
                with _undone(db, "BEGIN IMMEDIATE"):
                    if version == _data_version(db):
                        return self._preview(db, group, token)
            with _undone(db, "BEGIN IMMEDIATE"):
                group = _group(db, choice)
                return self._preview(db, group, group.token)

    def _preview(self, db, group: _Group, token: str) -> NearCleanupPreview:
        choice, videos = group.choice, group.videos
        return NearCleanupPreview(
            choice, tuple(location for video_id in choice.discard for location in videos[video_id].locations),
            combined(merge_records(db, source, target_records(db, choice.keep), self._highlights,
                                   defer_auto=_defer_auto(source.video_id, choice.discard, group.sources))
                     for source in group.sources.values()),
            group.disconnects,
            any(abs(videos[video_id].duration - videos[choice.keep].duration) > LENGTHS_DIFFER_SECONDS for video_id in choice.discard),
            token)

    def _confirmed(self, request: NearCleanupRequest) -> _Group:
        with self._connect() as db, _undone(db, "BEGIN"):
            group = _group(db, request.choice)
        if group.token != request.token:
            raise ValueError(_CHANGED)
        return group

    def clean(self, request: NearCleanupRequest,
              after_commit: Callable[[int, MergedRecords], None]) -> NearCleanupResult:
        choice = request.choice
        self._duplicates.refuse_without_trash()
        self._played.clear()
        self._duplicates.refuse_playing(choice.video_ids)
        if not self._is_group(choice.video_ids):
            raise ValueError(_CHANGED)
        with self._duplicates.file_use:
            kept = self._confirmed(request).videos[choice.keep]
            kept = KeptVideo(kept.video_id, kept.paths, kept.fingerprint)
            if problem := self._duplicates.kept_problem(kept):
                raise ValueError(problem)
            unchecked: UncheckedFolders = {}
            for video_id in choice.video_ids:
                unchecked |= self._duplicates.refresh_subtitles(video_id)
            group = self._confirmed(request)
            run = _Run(choice, kept, unchecked, group.sources, group.target, after_commit)
            return NearCleanupResult(choice.keep, tuple(self._discard(group.videos[video_id], run) for video_id in choice.discard))

    def _discard(self, video: _Video, run: _Run) -> DiscardResult:
        try:
            self._refuse_changed(video.video_id, run)
            if problem := self._duplicates.kept_problem(run.kept):
                raise _Stopped(problem)
            files = self._duplicates.move_all(video.video_id, video.paths, video.fingerprint, run.kept, run.unchecked,
                                              run.choice.video_ids, lambda: self._refuse_changed(video.video_id, run))
        except _Stopped as stopped:
            return DiscardResult(video.video_id, video.title, DiscardState.STOPPED,
                                 CleanupResult(video.video_id, (), (), (), 0), error=str(stopped), changes=stopped.changes)
        if files.failures:
            return DiscardResult(video.video_id, video.title, DiscardState.FILES_LEFT, files)
        try:
            records, changes = self._merge(video.video_id, files.moved, run)
        except Exception as error:
            logging.getLogger(__name__).exception("유사 중복의 기록을 합치지 못했습니다")
            return DiscardResult(video.video_id, video.title, DiscardState.NOT_MERGED, files, error=str(error))
        run.after_commit(video.video_id, records)
        return DiscardResult(video.video_id, video.title, DiscardState.MERGED,
                             CleanupResult(video.video_id, files.moved, (), (), files.moved_bytes), records, changes=changes)

    def _refuse_changed(self, video_id: int, run: _Run) -> None:
        settled, changes = False, ()
        try:
            with self._connect() as db:
                for _ in range(_READS_BEFORE_STOPPING):
                    version = _data_version(db)
                    with _undone(db, "BEGIN"):
                        target = target_records(db, run.choice.keep)
                        source = source_records(db, video_id, target.subtitles)
                    changes = run.changes(source, target) if run.target else ()
                    if settled := version == _data_version(db):
                        break
        except sqlite3.Error as error:
            raise _Stopped(f"{_UNREADABLE} ({error})") from error
        if not self._played.isdisjoint(run.choice.video_ids) or self._duplicates.any_playing(run.choice.video_ids):
            raise _Stopped(_PLAYED)
        if run.target is None:
            raise _Stopped(_UNREADABLE)
        if changes:
            raise _Stopped(_CHANGED_MIDWAY, changes)
        if not settled:
            raise _Stopped(_UNSETTLED)

    def _merge(self, video_id: int, moved: tuple[Path, ...], run: _Run) -> tuple[MergedRecords, tuple[RecordKind, ...]]:
        keep = run.choice.keep
        later_ids = run.choice.discard[run.choice.discard.index(video_id) + 1:]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            forget_locations(db, moved)
            before = target_records(db, keep)
            source = source_records(db, video_id, before.subtitles)
            later_before = {later: series_membership(db, later) for later in later_ids}
            records = merge_records(db, source, before, self._highlights,
                                    defer_auto=_defer_auto(video_id, run.choice.discard, run.sources))
            db.execute("UPDATE videos SET excluded = 1 WHERE id = ?", (video_id,))
            self._settle_queues(db, video_id, keep, records)
            after, later_after = _readable_after(db, keep, later_ids)
        changes = run.changes(source, before)
        run.merged(video_id, before, after, (later_before, later_after))
        return records, changes


def _defer_auto(video_id: int, discard: tuple[int, ...], sources: dict[int, SourceRecords]) -> bool:
    return any(sources[later].series is not None and sources[later].series.edited
               for later in discard[discard.index(video_id) + 1:])


@contextmanager
def _undone(db, begin: str) -> Iterator[None]:
    db.execute(begin)
    try:
        yield
    finally:
        db.rollback()


def _data_version(db) -> int:
    return db.execute("PRAGMA data_version").fetchone()[0]


def _readable_after(db, video_id: int,
                    later_ids: tuple[int, ...]) -> tuple[TargetRecords | None, dict[int, SeriesMembership | None]]:
    try:
        return target_records(db, video_id), {later: series_membership(db, later) for later in later_ids}
    except sqlite3.Error:
        logging.getLogger(__name__).exception("합친 원본의 기록을 읽지 못했습니다")
        return None, {}


def _group(db, choice: NearCleanupChoice) -> _Group:
    videos, target = _videos(db, choice), target_records(db, choice.keep)
    return _Group(choice, videos, subtitles_left_without(db, choice.keep, choice.discard), target,
                  {video_id: source_records(db, video_id, target.subtitles) for video_id in choice.discard})


def _videos(db, choice: NearCleanupChoice) -> dict[int, _Video]:
    ids = json.dumps(choice.video_ids)
    locations: dict[int, list[FileLocation]] = {}
    for video_id, path, size in db.execute("""SELECT video_id, path, size FROM locations
            WHERE video_id IN (SELECT value FROM json_each(?)) ORDER BY path""", (ids,)):
        locations.setdefault(video_id, []).append(FileLocation(Path(path), size))
    videos = {row["id"]: _Video(row["id"], row["title"], row["fingerprint"], row["duration"], tuple(locations[row["id"]]))
              for row in db.execute("""SELECT id, title, fingerprint, duration FROM videos
                  WHERE excluded = 0 AND id IN (SELECT value FROM json_each(?))""", (ids,)) if row["id"] in locations}
    if len(videos) != len(choice.video_ids):
        raise ValueError(_CHANGED)
    return videos

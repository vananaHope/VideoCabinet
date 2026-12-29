from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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
from .record_merge import MergedRecords, RecordChange, combined, merge_records

LENGTHS_DIFFER_SECONDS = 2.0
_PLAYED = "정리하는 동안 이 그룹의 영상을 재생해 옮기지 않았습니다. 재생을 끝낸 뒤 다시 정리하세요."
_CHANGED_MIDWAY = "정리하는 동안 합칠 기록이 바뀌어 옮기지 않았습니다. 목록에서 다시 확인한 뒤 정리하세요."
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
    changes: tuple[RecordChange, ...] = ()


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
class _Plan:
    videos: dict[int, _Video]
    expected: dict[int, MergedRecords]
    preview: NearCleanupPreview


@dataclass
class _Run:
    choice: NearCleanupChoice
    kept: KeptVideo
    unchecked: UncheckedFolders
    expected: dict[int, MergedRecords]
    changed: dict[int, tuple[RecordChange, ...]]
    after_commit: Callable[[int, MergedRecords], None]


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
        return self._plan(choice).preview

    def _plan(self, choice: NearCleanupChoice) -> _Plan:
        with self._connect() as db, _undone(db):
            videos = _videos(db, choice)
            disconnects = subtitles_left_without(db, choice.keep, choice.discard)
            expected = self._expected(db, choice.discard, choice.keep)
            records = combined(merge_records(db, video_id, choice.keep, self._highlights) for video_id in choice.discard)
        kept = videos[choice.keep]
        return _Plan(videos, expected, NearCleanupPreview(
            choice, tuple(location for video_id in choice.discard for location in videos[video_id].locations),
            records, disconnects,
            any(abs(videos[video_id].duration - kept.duration) > LENGTHS_DIFFER_SECONDS for video_id in choice.discard),
            _token(choice, videos, disconnects, expected)))

    def _expected(self, db, video_ids: Iterable[int], keep: int) -> dict[int, MergedRecords]:
        """영상마다 지금의 원본에 그 영상만 합쳤을 때의 기록. 합친 것은 바로 되돌린다."""
        expected = {}
        for video_id in video_ids:
            db.execute("SAVEPOINT one_video")
            try:
                expected[video_id] = merge_records(db, video_id, keep, self._highlights)
            finally:
                db.execute("ROLLBACK TO one_video")
                db.execute("RELEASE one_video")
        return expected

    def _confirmed(self, request: NearCleanupRequest) -> _Plan:
        plan = self._plan(request.choice)
        if plan.preview.token != request.token:
            raise ValueError(_CHANGED)
        return plan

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
            plan = self._confirmed(request)
            run = _Run(choice, kept, unchecked, plan.expected, {}, after_commit)
            return NearCleanupResult(choice.keep, tuple(self._discard(plan.videos[video_id], run) for video_id in choice.discard))

    def _discard(self, video: _Video, run: _Run) -> DiscardResult:
        problem, changes = self._problem(video.video_id, run)
        if problem:
            return DiscardResult(video.video_id, video.title, DiscardState.STOPPED,
                                 CleanupResult(video.video_id, (), (), (), 0), error=problem, changes=changes)
        files = self._duplicates.move_all(video.video_id, video.paths, video.fingerprint, run.kept, run.unchecked)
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

    def _problem(self, video_id: int, run: _Run) -> tuple[str | None, tuple[RecordChange, ...]]:
        if not self._played.isdisjoint(run.choice.video_ids):
            return _PLAYED, ()
        if problem := self._duplicates.kept_problem(run.kept):
            return problem, ()
        try:
            with self._connect() as db, _undone(db):
                now = self._expected(db, (video_id,), run.choice.keep)[video_id]
        except sqlite3.Error as error:
            return f"합칠 기록을 확인하지 못했습니다. ({error})", ()
        changes = run.changed.get(video_id) or now.changes_from(run.expected[video_id])
        return (_CHANGED_MIDWAY if changes else None), changes

    def _merge(self, video_id: int, moved: tuple[Path, ...], run: _Run) -> tuple[MergedRecords, tuple[RecordChange, ...]]:
        keep, later = run.choice.keep, run.choice.discard[run.choice.discard.index(video_id) + 1:]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            forget_locations(db, moved)
            changed = {other: changes for other, now in self._expected(db, later, keep).items()
                       if (changes := now.changes_from(run.expected[other]))}
            records = merge_records(db, video_id, keep, self._highlights)
            db.execute("UPDATE videos SET excluded = 1 WHERE id = ?", (video_id,))
            self._settle_queues(db, video_id, keep, records)
            expected = self._expected(db, later, keep)
        changes = records.changes_from(run.expected[video_id])
        run.expected, run.changed = expected, run.changed | changed
        return records, changes


@contextmanager
def _undone(db) -> Iterator[None]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        db.rollback()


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


def _token(choice: NearCleanupChoice, videos: dict[int, _Video], disconnects: Iterable[Path],
           expected: dict[int, MergedRecords]) -> str:
    confirmed = (choice.keep, choice.discard, [list(map(str, videos[video_id].paths)) for video_id in choice.video_ids],
                 list(map(str, disconnects)), [list(expected[video_id].contents().values()) for video_id in choice.discard])
    return hashlib.sha256(repr(confirmed).encode()).hexdigest()

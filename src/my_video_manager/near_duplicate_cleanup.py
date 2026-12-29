from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import logging
from pathlib import Path

from .duplicates import (CleanupResult, Duplicates, FileLocation, KeptVideo, UncheckedFolders, forget_locations,
                         subtitles_left_without)
from .highlights import Highlights
from .record_merge import MergedHighlight, MergedRecords, combined, merge_records

LENGTHS_DIFFER_SECONDS = 2.0
_CHANGED = "확인한 뒤로 그룹이나 합칠 기록이 바뀌어 정리하지 않았습니다. 새로 고친 목록에서 다시 확인한 뒤 정리하세요."


@dataclass(frozen=True)
class NearCleanupChoice:
    """화면에서 본 유사 중복 그룹과 남길 원본. 나머지는 video_ids 순서대로 원본에 합친다."""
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
    """확인 창에 보일 것. token은 여기 담긴 것이 정리할 때도 그대로인지 가린다."""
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
    """버릴 영상 하나의 결과. records는 합쳤을 때만, error는 합치기에 실패했거나 시작하지 않았을 때만 있다."""
    video_id: int
    title: str
    state: DiscardState
    files: CleanupResult
    records: MergedRecords = MergedRecords()
    error: str = ""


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


class NearDuplicateCleaner:
    def __init__(self, connect, duplicates: Duplicates, highlights: Highlights,
                 is_group: Callable[[tuple[int, ...]], bool], settle_queues: Callable):
        """settle_queues(db, source, target, records)는 합치는 트랜잭션 안에서 두 영상의 대기열을 맞춘다."""
        self._connect, self._duplicates, self._highlights = connect, duplicates, highlights
        self._is_group, self._settle_queues = is_group, settle_queues

    def preview(self, choice: NearCleanupChoice) -> NearCleanupPreview:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                videos = _videos(db, choice)
                disconnects = subtitles_left_without(db, choice.keep, choice.discard)
                records = combined(merge_records(db, video_id, choice.keep, self._highlights)
                                   for video_id in choice.discard)
            finally:
                db.rollback()
        kept = videos[choice.keep]
        return NearCleanupPreview(
            choice, tuple(location for video_id in choice.discard for location in videos[video_id].locations),
            records, disconnects,
            any(abs(videos[video_id].duration - kept.duration) > LENGTHS_DIFFER_SECONDS for video_id in choice.discard),
            _token(choice, videos, disconnects, records))

    def clean(self, request: NearCleanupRequest, merged: Callable[[int, MergedRecords], None]) -> NearCleanupResult:
        """merged(버린 영상, 합친 기록)는 버릴 영상 하나를 커밋할 때마다 부른다."""
        choice = request.choice
        self._duplicates.refuse_without_trash()
        self._duplicates.refuse_playing(choice.video_ids)
        if not self._is_group(choice.video_ids):
            raise ValueError(_CHANGED)
        with self._duplicates.file_use:
            unchecked: UncheckedFolders = {}
            for video_id in choice.video_ids:
                unchecked |= self._duplicates.refresh_subtitles(video_id)
            if self.preview(choice).token != request.token:
                raise ValueError(_CHANGED)
            with self._connect() as db:
                videos = _videos(db, choice)
            kept = videos[choice.keep]
            kept = KeptVideo(kept.video_id, kept.paths, kept.fingerprint)
            if problem := self._duplicates.kept_problem(kept):
                raise ValueError(problem)
            return NearCleanupResult(choice.keep, tuple(
                self._discard(videos[video_id], kept, unchecked, merged) for video_id in choice.discard))

    def _discard(self, video: _Video, kept: KeptVideo, unchecked: UncheckedFolders, merged) -> DiscardResult:
        if problem := self._duplicates.kept_problem(kept):
            return DiscardResult(video.video_id, video.title, DiscardState.STOPPED,
                                 CleanupResult(video.video_id, (), (), (), 0), error=problem)
        files = self._duplicates.move_all(video.video_id, video.paths, video.fingerprint, kept, unchecked)
        if files.failures:
            return DiscardResult(video.video_id, video.title, DiscardState.FILES_LEFT, files)
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                forget_locations(db, files.moved)
                records = merge_records(db, video.video_id, kept.video_id, self._highlights)
                db.execute("UPDATE videos SET excluded = 1 WHERE id = ?", (video.video_id,))
                self._settle_queues(db, video.video_id, kept.video_id, records)
        except Exception as error:
            logging.getLogger(__name__).exception("유사 중복의 기록을 합치지 못했습니다")
            return DiscardResult(video.video_id, video.title, DiscardState.NOT_MERGED, files, error=str(error))
        merged(video.video_id, records)
        return DiscardResult(video.video_id, video.title, DiscardState.MERGED,
                             CleanupResult(video.video_id, files.moved, (), (), files.moved_bytes), records)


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
           records: MergedRecords) -> str:
    def content(highlights: tuple[MergedHighlight, ...]):
        return [(highlight.start, highlight.end, highlight.note, highlight.tag_ids) for highlight in highlights]
    shown = (choice.keep, choice.discard, [list(map(str, videos[video_id].paths)) for video_id in choice.video_ids],
             list(map(str, disconnects)), records.tag_ids, content(records.new_highlights),
             content(records.enriched_highlights), records.viewing_ids, records.resume_point,
             [(copied.source, copied.generations, copied.lines, copied.translated) for copied in records.subtitles])
    return hashlib.sha256(json.dumps(shown).encode()).hexdigest()

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from .highlights import Highlight, Highlights, Note, same_highlight
from .onscreen_checkpoint import delete_region_checkpoint
from .onscreen_subtitles import RegionRect, insert_region, make_direct
from .onscreen_translation import onscreen_generation_token
from .translation_source import ONSCREEN, TRANSCRIPT

NOTE_SEPARATOR = " / "
SAME_REGION_RATIO = 0.5


@dataclass(frozen=True)
class MergedHighlight:
    """tag_ids는 이번에 붙은 태그다."""
    id: int
    start: float
    end: float | None
    note: str | None
    tag_ids: tuple[int, ...]


@dataclass(frozen=True)
class MergedSubtitles:
    """generations는 옮겨 적은 쪽의 세대다."""
    source: str
    generations: tuple[str, ...]
    lines: int
    translated: int


@dataclass(frozen=True)
class MergedRecords:
    """합치기가 남긴 것. viewing_ids는 옮겨 적은 쪽의 시청이고, 이미 있어 건너뛴 기록은 들어 있지 않다."""
    tag_ids: tuple[int, ...] = ()
    new_highlights: tuple[MergedHighlight, ...] = ()
    enriched_highlights: tuple[MergedHighlight, ...] = ()
    viewing_ids: tuple[int, ...] = ()
    resume_point: float | None = None
    subtitles: tuple[MergedSubtitles, ...] = ()

    def copied(self, source: str) -> MergedSubtitles | None:
        return next((subtitles for subtitles in self.subtitles if subtitles.source == source), None)


def combined(merges: Iterable[MergedRecords]) -> MergedRecords:
    """차례로 합친 것을 하나로. 이번에 새로 더한 하이라이트를 뒤이어 보강한 것은 새 하이라이트로만 센다."""
    merges = tuple(merges)
    new = {highlight.id: highlight for merge in merges for highlight in merge.new_highlights}
    enriched = {highlight.id: highlight for merge in merges for highlight in merge.enriched_highlights
                if highlight.id not in new}
    return MergedRecords(
        tuple(tag_id for merge in merges for tag_id in merge.tag_ids), tuple(new.values()), tuple(enriched.values()),
        tuple(viewing_id for merge in merges for viewing_id in merge.viewing_ids),
        next((merge.resume_point for merge in reversed(merges) if merge.resume_point is not None), None),
        tuple(subtitles for merge in merges for subtitles in merge.subtitles))


def merge_records(db, source: int, target: int, highlights: Highlights) -> MergedRecords:
    """source의 기록을 target에 더한다. source의 기록과 두 영상의 대기열은 바꾸지 않는다. 호출자가 쓰기 트랜잭션을 연다."""
    duration = db.execute("SELECT duration FROM videos WHERE id = ?", (target,)).fetchone()[0]
    return MergedRecords(tag_ids=_merge_tags(db, source, target))


def _merge_tags(db, source: int, target: int) -> tuple[int, ...]:
    added = tuple(row[0] for row in db.execute(
        """SELECT tag_id FROM video_tags WHERE video_id = ?
            AND tag_id NOT IN (SELECT tag_id FROM video_tags WHERE video_id = ?) ORDER BY tag_id""", (source, target)))
    db.executemany("INSERT INTO video_tags (video_id, tag_id) VALUES (?, ?)", [(target, tag_id) for tag_id in added])
    db.executemany("""DELETE FROM dismissed_suggestions WHERE tag_id = ?
        AND fingerprint = (SELECT fingerprint FROM videos WHERE id = ?)""", [(tag_id, target) for tag_id in added])
    return added

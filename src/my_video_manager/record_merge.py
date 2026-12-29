from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from .highlights import Highlights, same_highlight
from .onscreen_checkpoint import delete_region_checkpoint
from .onscreen_subtitles import RegionRect, insert_region, make_direct
from .onscreen_translation import onscreen_generation_token
from .translation_source import ONSCREEN, TRANSCRIPT

NOTE_SEPARATOR = " / "
SAME_REGION_RATIO = 0.5
_VIEWING_KEY = "started_at, updated_at, duration, intervals, skipped"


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
    new, enriched = _merge_highlights(db, source, target, duration, highlights)
    viewing_ids, resume_point = _merge_viewings(db, source, target, duration)
    return MergedRecords(_merge_tags(db, source, target), new, enriched, viewing_ids, resume_point)


def _merge_tags(db, source: int, target: int) -> tuple[int, ...]:
    added = tuple(row[0] for row in db.execute(
        """SELECT tag_id FROM video_tags WHERE video_id = ?
            AND tag_id NOT IN (SELECT tag_id FROM video_tags WHERE video_id = ?) ORDER BY tag_id""", (source, target)))
    db.executemany("INSERT INTO video_tags (video_id, tag_id) VALUES (?, ?)", [(target, tag_id) for tag_id in added])
    db.executemany("""DELETE FROM dismissed_suggestions WHERE tag_id = ?
        AND fingerprint = (SELECT fingerprint FROM videos WHERE id = ?)""", [(tag_id, target) for tag_id in added])
    return added


def _merge_highlights(db, source: int, target: int, duration: float,
                      highlights: Highlights) -> tuple[tuple[MergedHighlight, ...], tuple[MergedHighlight, ...]]:
    existing = highlights.list(target, connection=db)
    notes = {highlight.id: highlight.note.text if highlight.note else None for highlight in existing}
    new, enriched = [], {}
    for highlight in highlights.list(source, connection=db):
        note = highlight.note.text if highlight.note else None
        start, end = min(highlight.start, duration), highlight.end
        if end is not None:
            end = min(end, duration)
            end = end if end > start else None
        tag_ids = tuple(row[0] for row in db.execute(
            "SELECT tag_id FROM highlight_tags WHERE highlight_id = ? ORDER BY tag_id", (highlight.id,)))
        same = same_highlight(existing, start, end)
        if same is None:
            copy_id = highlights.take_id(db)
            db.execute("INSERT INTO highlights (id, video_id, start, end, note) VALUES (?, ?, ?, ?, ?)",
                       (copy_id, target, start, end, note))
            for table, time in (("highlight_created_at", "created_at"), ("revisits", "last_revisited_at")):
                db.execute(f"INSERT INTO {table} (highlight_id, {time}) SELECT ?, {time} FROM {table} WHERE highlight_id = ?",
                           (copy_id, highlight.id))
            new.append(MergedHighlight(copy_id, start, end, note, _attach(db, copy_id, tag_ids)))
            continue
        added = _attach(db, same.id, tag_ids)
        known = notes[same.id]
        if note and note not in (known or ""):
            notes[same.id] = f"{known}{NOTE_SEPARATOR}{note}" if known else note
            db.execute("UPDATE highlights SET note = ? WHERE id = ?", (notes[same.id], same.id))
        if added or notes[same.id] != known:
            before = enriched[same.id].tag_ids if same.id in enriched else ()
            enriched[same.id] = MergedHighlight(same.id, same.start, same.end, notes[same.id], before + added)
    return tuple(new), tuple(enriched.values())


def _attach(db, highlight_id: int, tag_ids: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(tag_id for tag_id in tag_ids if db.execute(
        "INSERT OR IGNORE INTO highlight_tags (highlight_id, tag_id) VALUES (?, ?)", (highlight_id, tag_id)).rowcount)


def _viewing_key(row) -> tuple:
    return tuple(row[column] for column in _VIEWING_KEY.split(", "))


def _merge_viewings(db, source: int, target: int, duration: float) -> tuple[tuple[int, ...], float | None]:
    """시청의 길이와 구간은 그 시청을 한 영상의 것이라, 판정과 통계의 합이 그대로이게 자르지 않고 옮긴다.

    옮긴 시청은 ID가 가장 커서 이어볼 위치를 정하게 되므로, 원본의 위치보다 최근인 하나만 위치를 남긴다."""
    copied = {_viewing_key(row) for row in db.execute(f"SELECT {_VIEWING_KEY} FROM viewings WHERE video_id = ?", (target,))}
    rows = [row for row in db.execute(f"SELECT id, ended_at, last_position, {_VIEWING_KEY} FROM viewings "
                                      "WHERE video_id = ? ORDER BY id", (source,)) if _viewing_key(row) not in copied]
    own, other = (db.execute("""SELECT id, updated_at, last_position FROM viewings
        WHERE video_id = ? AND last_position IS NOT NULL ORDER BY id DESC LIMIT 1""", (video_id,)).fetchone()
        for video_id in (target, source))
    newer = other is not None and (own is None or datetime.fromisoformat(other["updated_at"])
                                   > datetime.fromisoformat(own["updated_at"]))
    resume_point = None
    for row in rows:
        position = min(row["last_position"], duration) if newer and row["id"] == other["id"] else None
        resume_point = position if position is not None else resume_point
        db.execute(f"INSERT INTO viewings (video_id, ended_at, last_position, {_VIEWING_KEY}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (target, row["ended_at"], position, *_viewing_key(row)))
    return tuple(row["id"] for row in rows), resume_point

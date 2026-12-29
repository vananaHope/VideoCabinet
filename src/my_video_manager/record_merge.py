from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
import hashlib
import json
from typing import NamedTuple
from uuid import uuid4

from .highlights import Highlights, same_highlight
from .onscreen_checkpoint import delete_region_checkpoint
from .onscreen_subtitles import RegionRect, insert_region, make_direct
from .onscreen_translation import onscreen_generation_token
from .translation_source import ONSCREEN, TRANSCRIPT
from .viewing import SAME_VIEWING

NOTE_SEPARATOR = " / "
SAME_REGION_RATIO = 0.5
_VIEWING_COLUMNS = ", ".join(SAME_VIEWING)


class RecordKind(Enum):
    TAGS = "tags"
    NEW_HIGHLIGHTS = "new_highlights"
    ENRICHED_HIGHLIGHTS = "enriched_highlights"
    VIEWINGS = "viewings"
    TRANSCRIPT = "transcript"
    TRANSCRIPT_TRANSLATION = "transcript_translation"
    ONSCREEN = "onscreen"
    ONSCREEN_TRANSLATION = "onscreen_translation"
    SUBTITLE_SETTINGS = "subtitle_settings"


class ComparableRecords(NamedTuple):
    count: int
    content: object = ()


@dataclass(frozen=True)
class RecordChange:
    kind: RecordKind
    expected: int
    merged: int


@dataclass(frozen=True)
class MergedHighlight:
    id: int
    start: float
    end: float | None
    note: str | None
    added_tag_ids: tuple[int, ...]
    created_at: str | None = None
    revisited_at: str | None = None


@dataclass(frozen=True)
class MergedViewing:
    source_id: int
    watched: tuple
    ended_at: str | None
    resume_point: float | None


@dataclass(frozen=True)
class MergedSubtitles:
    source: str
    lines: int
    translated: int
    line_digest: str
    translation_digest: str


@dataclass(frozen=True)
class MergedRecords:
    tag_ids: tuple[int, ...] = ()
    new_highlights: tuple[MergedHighlight, ...] = ()
    enriched_highlights: tuple[MergedHighlight, ...] = ()
    viewings: tuple[MergedViewing, ...] = ()
    subtitles: tuple[MergedSubtitles, ...] = ()
    subtitle_delay: float | None = None
    glossary: tuple[tuple[str, str], ...] = ()

    def copied(self, source: str) -> MergedSubtitles | None:
        return next((subtitles for subtitles in self.subtitles if subtitles.source == source), None)

    def comparable(self) -> dict[RecordKind, ComparableRecords]:
        new_highlights_without_ids = tuple(replace(highlight, id=0) for highlight in self.new_highlights)
        comparable = {
            RecordKind.TAGS: ComparableRecords(len(self.tag_ids), self.tag_ids),
            RecordKind.NEW_HIGHLIGHTS: ComparableRecords(len(self.new_highlights), new_highlights_without_ids),
            RecordKind.ENRICHED_HIGHLIGHTS: ComparableRecords(len(self.enriched_highlights), self.enriched_highlights),
            RecordKind.VIEWINGS: ComparableRecords(len(self.viewings), self.viewings),
            RecordKind.SUBTITLE_SETTINGS: ComparableRecords((self.subtitle_delay is not None) + len(self.glossary),
                                                            (self.subtitle_delay, self.glossary))}
        for source, lines, translation in ((TRANSCRIPT, RecordKind.TRANSCRIPT, RecordKind.TRANSCRIPT_TRANSLATION),
                                           (ONSCREEN, RecordKind.ONSCREEN, RecordKind.ONSCREEN_TRANSLATION)):
            copied = self.copied(source)
            comparable[lines] = ComparableRecords(copied.lines, copied.line_digest) if copied else ComparableRecords(0)
            comparable[translation] = (ComparableRecords(copied.translated, copied.translation_digest) if copied
                                       else ComparableRecords(0))
        return comparable

    def changes_from(self, expected: "MergedRecords") -> tuple[RecordChange, ...]:
        before, now = expected.comparable(), self.comparable()
        return tuple(RecordChange(kind, before[kind].count, now[kind].count) for kind in RecordKind if before[kind] != now[kind])


def combined(merges: Iterable[MergedRecords]) -> MergedRecords:
    merges = tuple(merges)
    new = {highlight.id: highlight for merge in merges for highlight in merge.new_highlights}
    enriched = {highlight.id: highlight for merge in merges for highlight in merge.enriched_highlights
                if highlight.id not in new}
    return MergedRecords(
        tuple(tag_id for merge in merges for tag_id in merge.tag_ids), tuple(new.values()), tuple(enriched.values()),
        tuple(viewing for merge in merges for viewing in merge.viewings),
        tuple(subtitles for merge in merges for subtitles in merge.subtitles),
        next((merge.subtitle_delay for merge in merges if merge.subtitle_delay is not None), None),
        next((merge.glossary for merge in merges if merge.glossary), ()))


def merge_records(db, source: int, target: int, highlights: Highlights) -> MergedRecords:
    duration = db.execute("SELECT duration FROM videos WHERE id = ?", (target,)).fetchone()[0]
    new, enriched = _merge_highlights(db, source, target, duration, highlights)
    viewings = _merge_viewings(db, source, target, duration)
    subtitles = tuple(copied for copied in (_copy_transcript(db, source, target), _copy_onscreen(db, source, target)) if copied)
    delay, glossary = _copy_subtitle_settings(db, source, target) if subtitles else (None, ())
    return MergedRecords(_merge_tags(db, source, target), new, enriched, viewings, subtitles, delay, glossary)


def _copy_subtitle_settings(db, source: int, target: int) -> tuple[float | None, tuple[tuple[str, str], ...]]:
    delay = db.execute("""SELECT seconds FROM subtitle_delays WHERE video_id = ?
        AND NOT EXISTS (SELECT 1 FROM subtitle_delays WHERE video_id = ?)""", (source, target)).fetchone()
    if delay:
        db.execute("INSERT INTO subtitle_delays (video_id, seconds) VALUES (?, ?)", (target, delay[0]))
    glossary = db.execute("""SELECT source, target, ordinal FROM translation_glossary WHERE video_id = ?
        AND NOT EXISTS (SELECT 1 FROM translation_glossary WHERE video_id = ?) ORDER BY ordinal""", (source, target)).fetchall()
    db.executemany("INSERT INTO translation_glossary (video_id, source, target, ordinal) VALUES (?, ?, ?, ?)",
                   [(target, *entry) for entry in glossary])
    return delay[0] if delay else None, tuple((entry["source"], entry["target"]) for entry in glossary)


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
            times = []
            for table, column in (("highlight_created_at", "created_at"), ("revisits", "last_revisited_at")):
                time = db.execute(f"SELECT {column} FROM {table} WHERE highlight_id = ?", (highlight.id,)).fetchone()
                if time:
                    db.execute(f"INSERT INTO {table} (highlight_id, {column}) VALUES (?, ?)", (copy_id, time[0]))
                times.append(time[0] if time else None)
            new.append(MergedHighlight(copy_id, start, end, note, _attach(db, copy_id, tag_ids), *times))
            continue
        added = _attach(db, same.id, tag_ids)
        known = notes[same.id]
        if note and note not in (known or ""):
            notes[same.id] = f"{known}{NOTE_SEPARATOR}{note}" if known else note
            db.execute("UPDATE highlights SET note = ? WHERE id = ?", (notes[same.id], same.id))
        if added or notes[same.id] != known:
            before = enriched[same.id].added_tag_ids if same.id in enriched else ()
            enriched[same.id] = MergedHighlight(same.id, same.start, same.end, notes[same.id], before + added)
    return tuple(new), tuple(enriched.values())


def _attach(db, highlight_id: int, tag_ids: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(tag_id for tag_id in tag_ids if db.execute(
        "INSERT OR IGNORE INTO highlight_tags (highlight_id, tag_id) VALUES (?, ?)", (highlight_id, tag_id)).rowcount)


def _viewing_key(row) -> tuple:
    return tuple(row[column] for column in SAME_VIEWING)


def _viewing_to_resume_from(db, source: int, target: int) -> int | None:
    own, other = (db.execute("""SELECT id, updated_at FROM viewings
        WHERE video_id = ? AND last_position IS NOT NULL ORDER BY id DESC LIMIT 1""", (video_id,)).fetchone()
        for video_id in (target, source))
    if other is None or own is not None and (datetime.fromisoformat(other["updated_at"])
                                             <= datetime.fromisoformat(own["updated_at"])):
        return None
    return other["id"]


def _merge_viewings(db, source: int, target: int, duration: float) -> tuple[MergedViewing, ...]:
    copied = {_viewing_key(row) for row in db.execute(f"SELECT {_VIEWING_COLUMNS} FROM viewings WHERE video_id = ?", (target,))}
    resume_from = _viewing_to_resume_from(db, source, target)
    merged = tuple(
        MergedViewing(row["id"], _viewing_key(row), row["ended_at"],
                      min(row["last_position"], duration) if row["id"] == resume_from else None)
        for row in db.execute(f"SELECT id, ended_at, last_position, {_VIEWING_COLUMNS} FROM viewings "
                              "WHERE video_id = ? ORDER BY id", (source,)) if _viewing_key(row) not in copied)
    db.executemany(f"INSERT INTO viewings (video_id, ended_at, last_position, {_VIEWING_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   [(target, viewing.ended_at, viewing.resume_point, *viewing.watched) for viewing in merged])
    return merged


def _copy_transcript(db, source: int, target: int) -> MergedSubtitles | None:
    def with_lines(video_id):
        return db.execute("""SELECT id FROM transcripts t WHERE video_id = ?
            AND EXISTS (SELECT 1 FROM transcript_lines WHERE transcript_id = t.id)""", (video_id,)).fetchone()
    original = with_lines(source)
    if original is None or with_lines(target):
        return None
    old, new = original["id"], uuid4().hex
    db.execute("DELETE FROM transcripts WHERE video_id = ?", (target,))
    rows = _copy_rows(db, "transcripts", "video_id = ?", (source,), dict(video_id=target, id=new))
    lines = {row[0]: uuid4().hex for row in db.execute("SELECT id FROM transcript_lines WHERE transcript_id = ?", (old,))}
    rows += _copy_rows(db, "transcript_lines", "transcript_id = ?", (old,), dict(transcript_id=new), id=lines)
    for table in ("transcript_line_models", "subtitle_reviews"):
        rows += _copy_line_rows(db, table, lines, {})
    removed = {row[0]: uuid4().hex for row in db.execute(
        "SELECT line_id FROM transcript_line_originals WHERE transcript_id = ? AND removed_at IS NOT NULL", (old,))}
    rows += _copy_line_rows(db, "transcript_line_originals", removed | lines, dict(video_id=target, transcript_id=new))
    return _copy_translation(db, source, target, TRANSCRIPT, lines, rows, old, new)


def _copy_onscreen(db, source: int, target: int) -> MergedSubtitles | None:
    def regions(video_id):
        return db.execute("""SELECT r.*, s.id AS generation FROM onscreen_subtitle_regions r
            LEFT JOIN onscreen_subtitles s ON s.region_id = r.id WHERE r.video_id = ? ORDER BY r.id""", (video_id,)).fetchall()

    def token(video_id):
        return onscreen_generation_token((region["id"], region["generation"]) for region in regions(video_id))
    if not _has_onscreen_lines(db, source) or _has_onscreen_lines(db, target):
        return None
    make_direct(db, target)
    empty = regions(target)
    lines, rows = {}, []
    for region in regions(source):
        if region["generation"] is None:
            continue
        same = max(empty, key=lambda other: _shared_ratio(region, other), default=None)
        if same is not None and _shared_ratio(region, same) >= SAME_REGION_RATIO:
            empty.remove(same)
            region_id = same["id"]
            rows.append((region["id"], region_id))
            db.execute("DELETE FROM onscreen_subtitles WHERE region_id = ?", (region_id,))
            delete_region_checkpoint(db, region_id)
        else:
            region_id = insert_region(db, target, RegionRect(region["x"], region["y"], region["width"], region["height"]),
                                      region["language"], region["created_at"])
        old, new = region["generation"], uuid4().hex
        rows.append(tuple(region))
        rows += _copy_rows(db, "onscreen_subtitles", "id = ?", (old,), dict(region_id=region_id, id=new))
        copied = {row[0]: uuid4().hex for row in db.execute(
            "SELECT id FROM onscreen_subtitle_lines WHERE generation_id = ?", (old,))}
        rows += _copy_rows(db, "onscreen_subtitle_lines", "generation_id = ?", (old,), dict(generation_id=new), id=copied)
        lines |= copied
    reviews = _copy_line_rows(db, "onscreen_translation_reviews", lines, {})
    return _copy_translation(db, source, target, ONSCREEN, lines, rows, token(source), token(target), reviews)


def _has_onscreen_lines(db, video_id: int) -> bool:
    return db.execute("""SELECT 1 FROM onscreen_subtitle_regions r JOIN onscreen_subtitles s ON s.region_id = r.id
        JOIN onscreen_subtitle_lines l ON l.generation_id = s.id WHERE r.video_id = ? LIMIT 1""", (video_id,)).fetchone() is not None


def _shared_ratio(first, second) -> float:
    if first["language"] != second["language"]:
        return 0.0
    shared = 1.0
    for start, size in (("x", "width"), ("y", "height")):
        shared *= max(0.0, min(first[start] + first[size], second[start] + second[size]) - max(first[start], second[start]))
    return shared / min(region["width"] * region["height"] for region in (first, second))


def _copy_translation(db, source: int, target: int, kind: str, lines: dict[str, str], line_rows: list[tuple],
                      old_token: str, new_token: str, reviews: Iterable[tuple] = ()) -> MergedSubtitles:
    rows = [*reviews]
    for table in ("translation_lines", "translation_line_providers"):
        rows += _copy_line_rows(db, table, lines, dict(video_id=target), "video_id = ? AND source = ?", (source, kind))
    translated = db.execute("SELECT COUNT(*) FROM translation_lines WHERE video_id = ? AND source = ?",
                            (target, kind)).fetchone()[0]
    db.execute("DELETE FROM translation_omissions WHERE video_id = ? AND source = ?", (target, kind))
    rows += _copy_rows(db, "translation_omissions", "video_id = ? AND source = ? AND transcript_id = ?", (source, kind, old_token),
                       dict(video_id=target, transcript_id=new_token))
    return MergedSubtitles(kind, len(lines), translated, _digest(line_rows), _digest(rows))


def _digest(rows: Iterable[tuple]) -> str:
    return hashlib.sha256("\n".join(sorted(map(repr, rows))).encode()).hexdigest()


def _copy_line_rows(db, table: str, lines: dict[str, str], changes: dict, where: str = "1", values: tuple = ()) -> list[tuple]:
    return _copy_rows(db, table, f"{where} AND line_id IN (SELECT value FROM json_each(?))", (*values, json.dumps(list(lines))),
                      changes, line_id=lines)


def _copy_rows(db, table: str, where: str, values: tuple, changes: dict, **renamed: dict[str, str]) -> list[tuple]:
    rows = [dict(row) for row in db.execute(f"SELECT * FROM {table} WHERE {where}", values).fetchall()]
    copied = [(table, *row.values()) for row in rows]
    for row in rows:
        row.update(changes, **{column: ids[row[column]] for column, ids in renamed.items()})
    if rows:
        db.executemany(f"INSERT INTO {table} ({', '.join(rows[0])}) VALUES ({', '.join('?' * len(rows[0]))})",
                       [tuple(row.values()) for row in rows])
    return copied

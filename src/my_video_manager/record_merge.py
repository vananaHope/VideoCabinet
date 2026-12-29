from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import json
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
    subtitles = tuple(copied for copied in (_copy_transcript(db, source, target), _copy_onscreen(db, source, target)) if copied)
    if subtitles:
        db.execute("INSERT OR IGNORE INTO subtitle_delays SELECT ?, seconds FROM subtitle_delays WHERE video_id = ?",
                   (target, source))
        if not db.execute("SELECT 1 FROM translation_glossary WHERE video_id = ?", (target,)).fetchone():
            db.execute("""INSERT INTO translation_glossary (video_id, source, target, ordinal)
                SELECT ?, source, target, ordinal FROM translation_glossary WHERE video_id = ?""", (target, source))
    return MergedRecords(_merge_tags(db, source, target), new, enriched, viewing_ids, resume_point, subtitles)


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


def _copy_transcript(db, source: int, target: int) -> MergedSubtitles | None:
    def with_lines(video_id):
        return db.execute("""SELECT id FROM transcripts t WHERE video_id = ?
            AND EXISTS (SELECT 1 FROM transcript_lines WHERE transcript_id = t.id)""", (video_id,)).fetchone()
    original = with_lines(source)
    if original is None or with_lines(target):
        return None
    old, new = original["id"], uuid4().hex
    db.execute("DELETE FROM transcripts WHERE video_id = ?", (target,))
    _copy_rows(db, "transcripts", "video_id = ?", (source,), dict(video_id=target, id=new))
    lines = {row[0]: uuid4().hex for row in db.execute("SELECT id FROM transcript_lines WHERE transcript_id = ?", (old,))}
    _copy_rows(db, "transcript_lines", "transcript_id = ?", (old,), dict(transcript_id=new), id=lines)
    for table in ("transcript_line_models", "subtitle_reviews"):
        _copy_line_rows(db, table, lines, {})
    removed = {row[0]: uuid4().hex for row in db.execute(
        "SELECT line_id FROM transcript_line_originals WHERE transcript_id = ? AND removed_at IS NOT NULL", (old,))}
    _copy_line_rows(db, "transcript_line_originals", removed | lines, dict(video_id=target, transcript_id=new))
    return _copy_translation(db, source, target, TRANSCRIPT, lines, (old,), old, new)


def _copy_onscreen(db, source: int, target: int) -> MergedSubtitles | None:
    def regions(video_id):
        return db.execute("""SELECT r.*, s.id AS generation FROM onscreen_subtitle_regions r
            LEFT JOIN onscreen_subtitles s ON s.region_id = r.id WHERE r.video_id = ? ORDER BY r.id""", (video_id,)).fetchall()

    def token(video_id):
        return onscreen_generation_token((region["id"], region["generation"]) for region in regions(video_id))
    if not _has_onscreen_lines(db, source) or _has_onscreen_lines(db, target):
        return None
    empty = regions(target)
    lines, generations = {}, []
    for region in regions(source):
        if region["generation"] is None:
            continue
        same = max(empty, key=lambda other: _shared_ratio(region, other), default=None)
        if same is not None and _shared_ratio(region, same) >= SAME_REGION_RATIO:
            empty.remove(same)
            region_id = same["id"]
            db.execute("DELETE FROM onscreen_subtitles WHERE region_id = ?", (region_id,))
            delete_region_checkpoint(db, region_id)
        else:
            make_direct(db, target)
            region_id = insert_region(db, target, RegionRect(region["x"], region["y"], region["width"], region["height"]),
                                      region["language"], region["created_at"])
        old, new = region["generation"], uuid4().hex
        _copy_rows(db, "onscreen_subtitles", "id = ?", (old,), dict(region_id=region_id, id=new))
        copied = {row[0]: uuid4().hex for row in db.execute(
            "SELECT id FROM onscreen_subtitle_lines WHERE generation_id = ?", (old,))}
        _copy_rows(db, "onscreen_subtitle_lines", "generation_id = ?", (old,), dict(generation_id=new), id=copied)
        lines |= copied
        generations.append(old)
    _copy_line_rows(db, "onscreen_translation_reviews", lines, {})
    return _copy_translation(db, source, target, ONSCREEN, lines, tuple(generations), token(source), token(target))


def _has_onscreen_lines(db, video_id: int) -> bool:
    return db.execute("""SELECT 1 FROM onscreen_subtitle_regions r JOIN onscreen_subtitles s ON s.region_id = r.id
        JOIN onscreen_subtitle_lines l ON l.generation_id = s.id WHERE r.video_id = ? LIMIT 1""", (video_id,)).fetchone() is not None


def _shared_ratio(first, second) -> float:
    """두 영역이 겹치는 넓이가 작은 쪽에서 차지하는 비율. 읽을 언어가 다르면 0이다."""
    if first["language"] != second["language"]:
        return 0.0
    shared = 1.0
    for start, size in (("x", "width"), ("y", "height")):
        shared *= max(0.0, min(first[start] + first[size], second[start] + second[size]) - max(first[start], second[start]))
    return shared / min(region["width"] * region["height"] for region in (first, second))


def _copy_translation(db, source: int, target: int, kind: str, lines: dict[str, str], generations: tuple[str, ...],
                      old_token: str, new_token: str) -> MergedSubtitles:
    for table in ("translation_lines", "translation_line_providers"):
        _copy_line_rows(db, table, lines, dict(video_id=target), "video_id = ? AND source = ?", (source, kind))
    translated = db.execute("SELECT COUNT(*) FROM translation_lines WHERE video_id = ? AND source = ?",
                            (target, kind)).fetchone()[0]
    db.execute("DELETE FROM translation_omissions WHERE video_id = ? AND source = ?", (target, kind))
    _copy_rows(db, "translation_omissions", "video_id = ? AND source = ? AND transcript_id = ?", (source, kind, old_token),
               dict(video_id=target, transcript_id=new_token))
    return MergedSubtitles(kind, generations, len(lines), translated)


def _copy_line_rows(db, table: str, lines: dict[str, str], changes: dict, where: str = "1", values: tuple = ()) -> None:
    _copy_rows(db, table, f"{where} AND line_id IN (SELECT value FROM json_each(?))", (*values, json.dumps(list(lines))),
               changes, line_id=lines)


def _copy_rows(db, table: str, where: str, values: tuple, changes: dict, **renamed: dict[str, str]) -> None:
    """조건에 맞는 행을 changes의 열만 바꿔 다시 넣는다. renamed는 열마다 옛 ID → 새 ID다."""
    rows = [dict(row) for row in db.execute(f"SELECT * FROM {table} WHERE {where}", values).fetchall()]
    for row in rows:
        row.update(changes, **{column: ids[row[column]] for column, ids in renamed.items()})
    if rows:
        db.executemany(f"INSERT INTO {table} ({', '.join(rows[0])}) VALUES ({', '.join('?' * len(rows[0]))})",
                       [tuple(row.values()) for row in rows])

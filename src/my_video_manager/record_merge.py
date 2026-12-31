from collections.abc import Iterable
from dataclasses import dataclass
from uuid import uuid4

from .highlights import Highlights, same_highlight
from .onscreen_checkpoint import delete_region_checkpoint
from .onscreen_subtitles import RegionRect, insert_region, make_direct
from .record_inputs import (Region, SourceRecords, SourceSubtitles, TableRows, Tag, TargetRecords, onscreen_regions,
                            onscreen_token, series_to_inherit, settings_to_copy, subtitles_to_copy, tags_to_add,
                            viewings_to_copy)
from .translation_source import TRANSCRIPT
from .viewing import SAME_VIEWING

NOTE_SEPARATOR = " / "
SAME_REGION_RATIO = 0.5


@dataclass(frozen=True)
class MergedSubtitles:
    source: str
    lines: int
    translated: int
    targets: tuple[tuple[str, str | None], ...]
    target_providers: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class MergedSeries:
    series_id: int
    name: str
    position: int
    episode: int


@dataclass(frozen=True)
class MergedRecords:
    tag_ids: tuple[int, ...] = ()
    new_highlights: tuple[int, ...] = ()
    enriched_highlights: tuple[int, ...] = ()
    viewings: tuple[int, ...] = ()
    subtitles: tuple[MergedSubtitles, ...] = ()
    series: MergedSeries | None = None

    def copied(self, source: str) -> MergedSubtitles | None:
        return next((subtitles for subtitles in self.subtitles if subtitles.source == source), None)


def combined(merges: Iterable[MergedRecords]) -> MergedRecords:
    merges = tuple(merges)
    new = tuple(highlight_id for merge in merges for highlight_id in merge.new_highlights)
    enriched = dict.fromkeys(highlight_id for merge in merges for highlight_id in merge.enriched_highlights)
    return MergedRecords(
        tuple(tag_id for merge in merges for tag_id in merge.tag_ids), new,
        tuple(highlight_id for highlight_id in enriched if highlight_id not in new),
        tuple(viewing_id for merge in merges for viewing_id in merge.viewings),
        tuple(subtitles for merge in merges for subtitles in merge.subtitles),
        next((merge.series for merge in merges if merge.series is not None), None))


def merge_records(db, source: SourceRecords, target: TargetRecords, highlights: Highlights, *,
                  defer_auto: bool = False) -> MergedRecords:
    new, enriched = _merge_highlights(db, source, target, highlights)
    _copy_subtitle_settings(db, source, target)
    return MergedRecords(_merge_tags(db, source, target), new, enriched, _merge_viewings(db, source, target),
                         tuple(_copy_transcript(db, subtitles, target) if subtitles.source == TRANSCRIPT
                               else _copy_onscreen(db, subtitles, target) for subtitles in subtitles_to_copy(source, target)),
                         _merge_series(db, source, target, defer_auto=defer_auto))


def _merge_series(db, source: SourceRecords, target: TargetRecords, *,
                  defer_auto: bool = False) -> MergedSeries | None:
    chosen = series_to_inherit(source, target, defer_auto=defer_auto)
    if chosen is None:
        return None
    db.execute("UPDATE series_videos SET video_id = ? WHERE series_id = ? AND position = ? AND video_id = ?",
               (target.video_id, chosen.series_id, chosen.position, source.video_id))
    db.executemany("INSERT OR IGNORE INTO series_overrides (video_id) VALUES (?)",
                   ((target.video_id,), (source.video_id,)))
    return MergedSeries(chosen.series_id, chosen.name, chosen.position, chosen.episode)


def _copy_subtitle_settings(db, source: SourceRecords, target: TargetRecords) -> None:
    delay, glossary = settings_to_copy(source, target)
    if delay is not None:
        db.execute("INSERT INTO subtitle_delays (video_id, seconds) VALUES (?, ?)", (target.video_id, delay))
    db.executemany("INSERT INTO translation_glossary (video_id, source, target, ordinal) VALUES (?, ?, ?, ?)",
                   [(target.video_id, *entry) for entry in glossary])


def _merge_tags(db, source: SourceRecords, target: TargetRecords) -> tuple[int, ...]:
    added = tuple(tag.id for tag in tags_to_add(source, target))
    db.executemany("INSERT INTO video_tags (video_id, tag_id) VALUES (?, ?)", [(target.video_id, tag_id) for tag_id in added])
    db.executemany("""DELETE FROM dismissed_suggestions WHERE tag_id = ?
        AND fingerprint = (SELECT fingerprint FROM videos WHERE id = ?)""", [(tag_id, target.video_id) for tag_id in added])
    return added


def _merge_highlights(db, source: SourceRecords, target: TargetRecords,
                      highlights: Highlights) -> tuple[tuple[int, ...], tuple[int, ...]]:
    notes = {highlight.id: highlight.note for highlight in target.highlights}
    new, enriched = [], {}
    for highlight in source.highlights:
        start, end = highlight.within(target.duration)
        same = same_highlight(target.highlights, start, end)
        if same is None:
            copy_id = highlights.take_id(db)
            db.execute("INSERT INTO highlights (id, video_id, start, end, note) VALUES (?, ?, ?, ?, ?)",
                       (copy_id, target.video_id, start, end, highlight.note))
            for table, column, time in (("highlight_created_at", "created_at", highlight.created_at),
                                        ("revisits", "last_revisited_at", highlight.revisited_at)):
                if time is not None:
                    db.execute(f"INSERT INTO {table} (highlight_id, {column}) VALUES (?, ?)", (copy_id, time))
            _attach(db, copy_id, highlight.tags)
            new.append(copy_id)
            continue
        known = notes[same.id]
        if highlight.note and highlight.note not in (known or ""):
            notes[same.id] = f"{known}{NOTE_SEPARATOR}{highlight.note}" if known else highlight.note
            db.execute("UPDATE highlights SET note = ? WHERE id = ?", (notes[same.id], same.id))
        if _attach(db, same.id, highlight.tags) or notes[same.id] != known:
            enriched[same.id] = True
    return tuple(new), tuple(enriched)


def _attach(db, highlight_id: int, tags: tuple[Tag, ...]) -> int:
    return sum(db.execute("INSERT OR IGNORE INTO highlight_tags (highlight_id, tag_id) VALUES (?, ?)",
                          (highlight_id, tag.id)).rowcount for tag in tags)


def _merge_viewings(db, source: SourceRecords, target: TargetRecords) -> tuple[int, ...]:
    copied = viewings_to_copy(source, target)
    db.executemany(f"INSERT INTO viewings (video_id, ended_at, last_position, {', '.join(SAME_VIEWING)}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   [(target.video_id, viewing.ended_at, resume_point, *viewing.watched) for viewing, resume_point in copied])
    return tuple(viewing.id for viewing, _ in copied)


def _copy_transcript(db, subtitles: SourceSubtitles, target: TargetRecords) -> MergedSubtitles:
    transcript = uuid4().hex
    db.execute("DELETE FROM transcripts WHERE video_id = ?", (target.video_id,))
    for rows in subtitles.generations:
        _insert(db, rows, video_id=target.video_id, id=transcript)
    return _copy_lines(db, subtitles, target, transcript, transcript_id=transcript)


def _copy_onscreen(db, subtitles: SourceSubtitles, target: TargetRecords) -> MergedSubtitles:
    make_direct(db, target.video_id)
    empty, region_ids = list(target.regions), {}
    for region in subtitles.regions:
        same = max(empty, key=lambda other: _shared_ratio(region, other), default=None)
        if same is not None and _shared_ratio(region, same) >= SAME_REGION_RATIO:
            empty.remove(same)
            region_ids[region.id] = same.id
            db.execute("DELETE FROM onscreen_subtitles WHERE region_id = ?", (same.id,))
            delete_region_checkpoint(db, same.id)
        else:
            region_ids[region.id] = insert_region(db, target.video_id, RegionRect(region.x, region.y, region.width, region.height),
                                                  region.language, region.created_at)
    generations = {region.generation: uuid4().hex for region in subtitles.regions}
    for rows in subtitles.generations:
        _insert(db, rows, region_id=region_ids, id=generations)
    return _copy_lines(db, subtitles, target, onscreen_token(onscreen_regions(db, target.video_id)), generation_id=generations)


def _copy_lines(db, subtitles: SourceSubtitles, target: TargetRecords, token: str, **generation) -> MergedSubtitles:
    ids = {line_id: uuid4().hex for rows, column in ((subtitles.lines, "id"), *((rows, "line_id") for rows in subtitles.line_details))
           for line_id in rows.column(column)}
    _insert(db, subtitles.lines, id=ids, **generation)
    db.execute("DELETE FROM translation_omissions WHERE video_id = ? AND source = ?", (target.video_id, subtitles.source))
    for rows in (*subtitles.line_details, subtitles.reviews, subtitles.translation, subtitles.providers, subtitles.omissions):
        _insert(db, rows, line_id=ids, video_id=target.video_id, transcript_id=token)
    targets, target_providers = (tuple((ids[line_id], value) for line_id, value in rows.rows)
                                 for rows in (subtitles.targets, subtitles.target_providers))
    return MergedSubtitles(subtitles.source, len(subtitles.lines.rows), subtitles.translated_lines(), targets, target_providers)


def _shared_ratio(first: Region, second: Region) -> float:
    if first.language != second.language:
        return 0.0
    shared = 1.0
    for start, size in (("x", "width"), ("y", "height")):
        shared *= max(0.0, min(getattr(first, start) + getattr(first, size), getattr(second, start) + getattr(second, size))
                      - max(getattr(first, start), getattr(second, start)))
    return shared / min(region.width * region.height for region in (first, second))


def _insert(db, rows: TableRows, **changes) -> None:
    def changed(column, value):
        change = changes.get(column, value)
        return change[value] if isinstance(change, dict) else change
    db.executemany(f"INSERT INTO {rows.table} ({', '.join(rows.columns)}) VALUES ({', '.join('?' * len(rows.columns))})",
                   [tuple(map(changed, rows.columns, row)) for row in rows.rows])

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import NamedTuple

from .highlights import same_highlight
from .onscreen_translation import onscreen_generation_token
from .translation_source import ONSCREEN, TRANSCRIPT
from .viewing import SAME_VIEWING


class RecordKind(Enum):
    TAGS = "tags"
    HIGHLIGHTS = "highlights"
    VIEWINGS = "viewings"
    TRANSCRIPT = "transcript"
    TRANSCRIPT_TRANSLATION = "transcript_translation"
    ONSCREEN = "onscreen"
    ONSCREEN_TRANSLATION = "onscreen_translation"
    SUBTITLE_SETTINGS = "subtitle_settings"
    SERIES = "series"


_SUBTITLE_KINDS = {TRANSCRIPT: (RecordKind.TRANSCRIPT, RecordKind.TRANSCRIPT_TRANSLATION),
                   ONSCREEN: (RecordKind.ONSCREEN, RecordKind.ONSCREEN_TRANSLATION)}


class Tag(NamedTuple):
    id: int
    name: str


class SeriesMembership(NamedTuple):
    series_id: int
    name: str
    edited: bool
    position: int
    episode: int


class HighlightRecord(NamedTuple):
    id: int
    start: float
    end: float | None
    note: str | None
    created_at: str | None
    revisited_at: str | None
    tags: tuple[Tag, ...]

    def within(self, duration: float) -> tuple[float, float | None]:
        start = min(self.start, duration)
        end = None if self.end is None else min(self.end, duration)
        return start, end if end is not None and end > start else None


class ViewingRecord(NamedTuple):
    id: int
    ended_at: str | None
    last_position: float | None
    watched: tuple

    @property
    def updated_at(self) -> datetime:
        return datetime.fromisoformat(self.watched[SAME_VIEWING.index("updated_at")])


class Region(NamedTuple):
    id: int
    x: float
    y: float
    width: float
    height: float
    language: str
    created_at: str
    generation: str | None


class TableRows(NamedTuple):
    table: str
    columns: tuple[str, ...]
    rows: tuple[tuple, ...]

    def column(self, name: str) -> tuple:
        index = self.columns.index(name)
        return tuple(row[index] for row in self.rows)

    def where(self, column: str) -> "TableRows":
        return self._replace(rows=tuple(row for row, chosen in zip(self.rows, self.column(column)) if chosen))


@dataclass(frozen=True)
class SourceSubtitles:
    source: str
    generations: tuple[TableRows, ...]
    lines: TableRows
    line_details: tuple[TableRows, ...]
    reviews: TableRows
    translation: TableRows
    providers: TableRows
    omissions: TableRows
    targets: TableRows
    target_providers: TableRows
    regions: tuple[Region, ...] = ()

    def line_inputs(self) -> tuple:
        return (*self.generations, self.lines, *self.line_details, self.reviews.where("original_reviewed").column("line_id"),
                self.omissions, self.regions)

    def translation_inputs(self) -> tuple:
        inputs = (self.translation.rows, self.providers.rows, self.reviews.where("translation_reviewed").column("line_id"),
                  self.targets.rows, self.target_providers.rows)
        return inputs if any(inputs) else ()

    def translated_lines(self) -> int:
        return len({*self.translation.column("line_id"), *(line_id for line_id, text in self.targets.rows if text is not None)})


@dataclass(frozen=True)
class SourceRecords:
    video_id: int
    tags: tuple[Tag, ...]
    highlights: tuple[HighlightRecord, ...]
    viewings: tuple[ViewingRecord, ...]
    subtitles: tuple[SourceSubtitles, ...]
    delay: float | None
    glossary: tuple[tuple[str, str, int], ...]
    series: SeriesMembership | None = None


@dataclass(frozen=True)
class TargetRecords:
    video_id: int
    duration: float
    tag_ids: frozenset[int]
    highlights: tuple[HighlightRecord, ...]
    viewings: tuple[ViewingRecord, ...]
    subtitles: frozenset[str]
    regions: tuple[Region, ...]
    has_delay: bool
    has_glossary: bool
    series: SeriesMembership | None = None


class CopiedViewing(NamedTuple):
    viewing: ViewingRecord
    resume_point: float | None


class SubtitleSettings(NamedTuple):
    delay: float | None
    glossary: tuple[tuple[str, str, int], ...]


def tags_to_add(source: SourceRecords, target: TargetRecords) -> tuple[Tag, ...]:
    return tuple(tag for tag in source.tags if tag.id not in target.tag_ids)


def viewings_to_copy(source: SourceRecords, target: TargetRecords) -> tuple[CopiedViewing, ...]:
    known = {viewing.watched for viewing in target.viewings}
    resumed, own = _last_stopped(source.viewings), _last_stopped(target.viewings)
    if resumed is not None and own is not None and resumed.updated_at <= own.updated_at:
        resumed = None
    return tuple(CopiedViewing(viewing, min(viewing.last_position, target.duration) if viewing is resumed else None)
                 for viewing in source.viewings if viewing.watched not in known)


def _last_stopped(viewings: tuple[ViewingRecord, ...]) -> ViewingRecord | None:
    return next((viewing for viewing in reversed(viewings) if viewing.last_position is not None), None)


def subtitles_to_copy(source: SourceRecords, target: TargetRecords) -> tuple[SourceSubtitles, ...]:
    return tuple(subtitles for subtitles in source.subtitles if subtitles.source not in target.subtitles)


def settings_to_copy(source: SourceRecords, target: TargetRecords) -> SubtitleSettings:
    if not subtitles_to_copy(source, target):
        return SubtitleSettings(None, ())
    return SubtitleSettings(None if target.has_delay else source.delay, () if target.has_glossary else source.glossary)


def series_to_inherit(source: SourceRecords, target: TargetRecords, *,
                      defer_auto: bool = False) -> SeriesMembership | None:
    if target.series is not None or source.series is None:
        return None
    if defer_auto and not source.series.edited:
        return None
    return source.series


def merge_inputs(source: SourceRecords, target: TargetRecords) -> dict[RecordKind, tuple]:
    settings = settings_to_copy(source, target)
    inputs = {kind: () for kind in RecordKind} | {
        RecordKind.TAGS: tags_to_add(source, target),
        RecordKind.HIGHLIGHTS: _highlight_inputs(source, target),
        RecordKind.VIEWINGS: viewings_to_copy(source, target),
        RecordKind.SUBTITLE_SETTINGS: settings if settings != (None, ()) else (),
        RecordKind.SERIES: (source.series,) if target.series is None and source.series is not None else ()}
    for subtitles in subtitles_to_copy(source, target):
        lines, translation = _SUBTITLE_KINDS[subtitles.source]
        places = tuple((region.x, region.y, region.width, region.height, region.language) for region in target.regions) if subtitles.source == ONSCREEN else ()
        inputs[lines], inputs[translation] = (*subtitles.line_inputs(), places), subtitles.translation_inputs()
    return inputs


def _highlight_inputs(source: SourceRecords, target: TargetRecords) -> tuple:
    def inputs(highlight):
        place = highlight.within(target.duration)
        same = same_highlight(target.highlights, *place)
        enriched = (same.id, same.start, same.end, same.note, tuple(tag.id for tag in same.tags)) if same else None
        return *place, highlight.note, highlight.created_at, highlight.revisited_at, highlight.tags, enriched
    return tuple(map(inputs, source.highlights))


def source_records(db, video_id: int, kept_subtitles: frozenset[str]) -> SourceRecords:
    read = {TRANSCRIPT: _transcript, ONSCREEN: _onscreen}
    subtitles = tuple(found for source, rows in read.items() if source not in kept_subtitles and (found := rows(db, video_id)))
    tags = db.execute("""SELECT t.id, t.name FROM video_tags v JOIN tags t ON t.id = v.tag_id
        WHERE v.video_id = ? ORDER BY t.id""", (video_id,))
    delay = db.execute("SELECT seconds FROM subtitle_delays WHERE video_id = ?", (video_id,)).fetchone()
    glossary = db.execute("SELECT source, target, ordinal FROM translation_glossary WHERE video_id = ? ORDER BY ordinal", (video_id,))
    return SourceRecords(video_id, tuple(Tag(*tag) for tag in tags), _highlights(db, video_id), _viewings(db, video_id),
                         subtitles, delay[0] if delay else None, tuple(map(tuple, glossary)), series_membership(db, video_id))


def target_records(db, video_id: int) -> TargetRecords:
    def has(table):
        return db.execute(f"SELECT 1 FROM {table} WHERE video_id = ? LIMIT 1", (video_id,)).fetchone() is not None
    return TargetRecords(
        video_id, db.execute("SELECT duration FROM videos WHERE id = ?", (video_id,)).fetchone()[0],
        frozenset(tag_id for tag_id, in db.execute("SELECT tag_id FROM video_tags WHERE video_id = ?", (video_id,))),
        _highlights(db, video_id), _viewings(db, video_id),
        frozenset(source for source, has_lines in ((TRANSCRIPT, _transcript_id(db, video_id)), (ONSCREEN, _has_onscreen_lines(db, video_id)))
                  if has_lines),
        onscreen_regions(db, video_id), has("subtitle_delays"), has("translation_glossary"), series_membership(db, video_id))


def series_membership(db, video_id: int) -> SeriesMembership | None:
    row = db.execute("""SELECT s.id, s.name, s.edited, sv.position,
            (SELECT COUNT(*) FROM series_videos o JOIN videos v ON v.id = o.video_id
             WHERE o.series_id = sv.series_id AND v.excluded = 0 AND o.position < sv.position) + 1
        FROM series_videos sv JOIN series s ON s.id = sv.series_id
        WHERE sv.video_id = ?""", (video_id,)).fetchone()
    return SeriesMembership(row[0], row[1], bool(row[2]), row[3], row[4]) if row else None


def onscreen_regions(db, video_id: int) -> tuple[Region, ...]:
    return tuple(Region(*row) for row in db.execute(
        """SELECT r.id, r.x, r.y, r.width, r.height, r.language, r.created_at, s.id FROM onscreen_subtitle_regions r
            LEFT JOIN onscreen_subtitles s ON s.region_id = r.id WHERE r.video_id = ? ORDER BY r.id""", (video_id,)))


def onscreen_token(regions: Iterable[Region]) -> str:
    return onscreen_generation_token((region.id, region.generation) for region in regions)


def _highlights(db, video_id: int) -> tuple[HighlightRecord, ...]:
    tags: dict[int, list[Tag]] = {}
    for highlight_id, *tag in db.execute("""SELECT h.id, t.id, t.name FROM highlights h
            JOIN highlight_tags ht ON ht.highlight_id = h.id JOIN tags t ON t.id = ht.tag_id
            WHERE h.video_id = ? ORDER BY t.id""", (video_id,)):
        tags.setdefault(highlight_id, []).append(Tag(*tag))
    return tuple(HighlightRecord(*row, tuple(tags.get(row[0], ()))) for row in db.execute(
        """SELECT h.id, h.start, h.end, h.note, c.created_at, r.last_revisited_at FROM highlights h
            LEFT JOIN highlight_created_at c ON c.highlight_id = h.id LEFT JOIN revisits r ON r.highlight_id = h.id
            WHERE h.video_id = ? ORDER BY h.start, h.id""", (video_id,)))


def _viewings(db, video_id: int) -> tuple[ViewingRecord, ...]:
    return tuple(ViewingRecord(row[0], row[1], row[2], tuple(row[3:])) for row in db.execute(
        f"SELECT id, ended_at, last_position, {', '.join(SAME_VIEWING)} FROM viewings WHERE video_id = ? ORDER BY id", (video_id,)))


def _transcript_id(db, video_id: int) -> str | None:
    row = db.execute("""SELECT id FROM transcripts t WHERE video_id = ?
        AND EXISTS (SELECT 1 FROM transcript_lines WHERE transcript_id = t.id)""", (video_id,)).fetchone()
    return row[0] if row else None


def _has_onscreen_lines(db, video_id: int) -> bool:
    return db.execute("""SELECT 1 FROM onscreen_subtitle_regions r JOIN onscreen_subtitles s ON s.region_id = r.id
        JOIN onscreen_subtitle_lines l ON l.generation_id = s.id WHERE r.video_id = ? LIMIT 1""", (video_id,)).fetchone() is not None


def _transcript(db, video_id: int) -> SourceSubtitles | None:
    transcript = _transcript_id(db, video_id)
    if transcript is None:
        return None
    ids = dict(video=video_id, transcript=transcript, source=TRANSCRIPT, token=transcript)
    of_lines = "line_id IN (SELECT id FROM transcript_lines WHERE transcript_id = :transcript)"
    return SourceSubtitles(
        TRANSCRIPT, (_rows(db, "transcripts", "id = :transcript", ids),),
        _rows(db, "transcript_lines", "transcript_id = :transcript ORDER BY ordinal", ids),
        (_rows(db, "transcript_line_models", f"{of_lines} ORDER BY line_id", ids),
         _rows(db, "transcript_line_originals",
               f"{of_lines} OR transcript_id = :transcript AND removed_at IS NOT NULL ORDER BY line_id", ids)),
        _rows(db, "subtitle_reviews", f"{of_lines} ORDER BY line_id", ids), *_translation(db, of_lines, ids))


def _onscreen(db, video_id: int) -> SourceSubtitles | None:
    if not _has_onscreen_lines(db, video_id):
        return None
    regions = onscreen_regions(db, video_id)
    ids = dict(video=video_id, source=ONSCREEN, token=onscreen_token(regions))
    of_regions = "region_id IN (SELECT id FROM onscreen_subtitle_regions WHERE video_id = :video)"
    of_generations = f"generation_id IN (SELECT id FROM onscreen_subtitles WHERE {of_regions})"
    of_lines = f"line_id IN (SELECT id FROM onscreen_subtitle_lines WHERE {of_generations})"
    return SourceSubtitles(
        ONSCREEN, (_rows(db, "onscreen_subtitles", f"{of_regions} ORDER BY region_id", ids),),
        _rows(db, "onscreen_subtitle_lines", f"{of_generations} ORDER BY generation_id, ordinal", ids), (),
        _rows(db, "onscreen_translation_reviews", f"{of_lines} ORDER BY line_id", ids), *_translation(db, of_lines, ids),
        tuple(region for region in regions if region.generation is not None))


def _translation(db, of_lines: str, ids: dict) -> tuple[TableRows, TableRows, TableRows, TableRows, TableRows]:
    of_video = "video_id = :video AND source = :source"
    of_half_done = f"""queue_id IN (SELECT id FROM translation_queue q WHERE {of_video} AND transcript_id = :token
        AND EXISTS (SELECT 1 FROM translation_targets WHERE queue_id = q.id AND text IS NOT NULL))"""
    return (*(_rows(db, table, f"{of_video} AND {of_lines} ORDER BY line_id", ids)
              for table in ("translation_lines", "translation_line_providers")),
            _rows(db, "translation_omissions", f"{of_video} AND transcript_id = :token", ids),
            *(_rows(db, table, f"{of_half_done} ORDER BY line_id", ids, columns)
              for table, columns in (("translation_targets", "line_id, text"), ("translation_target_providers", "line_id, provider"))))


def _rows(db, table: str, where: str, values: dict, columns: str = "*") -> TableRows:
    found = db.execute(f"SELECT {columns} FROM {table} WHERE {where}", values)
    return TableRows(table, tuple(column[0] for column in found.description), tuple(map(tuple, found)))

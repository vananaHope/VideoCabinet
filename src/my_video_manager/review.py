"""줄 검수와 구간 교체. 기존 자막 테이블의 구조와 줄 식별 계약을 유지한다."""

from dataclasses import dataclass, replace
from contextlib import nullcontext
import math
import os
from pathlib import Path
import re
from uuid import uuid4

from .subtitles import TranscriptLine, subtitle_srt, transcript_srt, normalize_subtitle_text
from .subtitle_queue_kind import TRANSCRIPTION
from .transcript_originals import RANGE, record_before_change, record_line_models, record_removed
from .translation_kind import translation_task
from .translation_source import ONSCREEN, TRANSCRIPT


class ReviewConfirmationRequired(ValueError):
    pass


def widen_range(start, end, spans, duration):
    """고른 구간을 검사하고, 경계에 걸친 줄 전체(그 줄에 이어 걸친 줄까지)를 포함하도록 넓힌다."""
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= duration):
        raise ValueError("구간은 0 이상 영상 길이 이하이며 끝이 시작보다 뒤여야 합니다.")
    while True:
        previous = start, end
        for line_start, line_end in spans:
            if line_start < end and line_end > start:
                start = max(0, min(start, line_start))
                end = min(duration, max(end, line_end))
        if previous == (start, end):
            return start, end


@dataclass(frozen=True)
class ReviewLine:
    original: TranscriptLine
    translation: str | None
    original_reviewed: bool
    translation_reviewed: bool


@dataclass(frozen=True)
class SubtitleExport:
    text: str
    missing_lines: int
    default_path: Path
    pending_retranslation_lines: int = 0
    task_label: str = "번역"
    subtitle_label: str = "번역 자막"

    @property
    def warning(self):
        if self.task_label != "다듬기":
            saved = "번역" if self.task_label == "번역" else self.subtitle_label
            return (f"{self.missing_lines}줄 미번역 · 재번역 대기 {self.pending_retranslation_lines}줄입니다. "
                    f"저장된 {saved}으로 내보낼까요?")
        return (f"{self.missing_lines}줄 다듬지 않음 · 다시 {self.task_label} 대기 {self.pending_retranslation_lines}줄입니다. "
                f"저장된 {self.subtitle_label}으로 내보낼까요?")


@dataclass(frozen=True)
class ReviewPlayback:
    video_id: int
    start: float
    action: str  # play 또는 seek. 재생 엔진이 수행할 동작.


class Review:
    def __init__(self, connect, clock, subtitles, playback_location, order):
        self._connect, self._clock = connect, clock
        self._subtitles, self._playback_location = subtitles, playback_location
        self._order = order
        self.translations = None
        with connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS subtitle_reviews (
                    line_id TEXT PRIMARY KEY REFERENCES transcript_lines(id) ON DELETE CASCADE,
                    original_reviewed INTEGER NOT NULL DEFAULT 0,
                    translation_reviewed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS subtitle_review_ranges (
                    queue_id INTEGER PRIMARY KEY REFERENCES subtitle_queue(id) ON DELETE CASCADE,
                    transcript_id TEXT NOT NULL REFERENCES transcripts(id) ON DELETE CASCADE,
                    start REAL NOT NULL,
                    end REAL NOT NULL
                );
            """)

    @staticmethod
    def protected_lines(db):
        return {r[0] for r in db.execute("SELECT line_id FROM subtitle_reviews WHERE translation_reviewed = 1")}

    def lines(self, video_id, *, connection=None):
        with (nullcontext(connection) if connection is not None else self._connect()) as db:
            rows = db.execute("""
                SELECT l.*, r.original_reviewed, r.translation_reviewed,
                       COALESCE(tr.text, target.text) AS translated
                FROM transcript_lines l JOIN transcripts t ON t.id = l.transcript_id
                LEFT JOIN subtitle_reviews r ON r.line_id = l.id
                LEFT JOIN translation_lines tr ON tr.line_id = l.id AND tr.source = ?
                LEFT JOIN translation_queue q ON q.video_id=t.video_id AND q.source = ?
                LEFT JOIN translation_targets target ON target.line_id = l.id AND target.queue_id=q.id
                WHERE t.video_id = ? ORDER BY l.ordinal
            """, (TRANSCRIPT, TRANSCRIPT, video_id)).fetchall()
        return tuple(ReviewLine(TranscriptLine(r["id"], r["start"], r["end"], r["text"]),
                                r["translated"], bool(r["original_reviewed"]),
                                bool(r["translation_reviewed"])) for r in rows)

    def reviewed_count(self, video_id):
        return sum(line.original_reviewed or line.translation_reviewed for line in self.lines(video_id))

    def regeneration_warning(self, video_id):
        task = self.translations.task(video_id)
        return (f"전체를 다시 생성하면 검수한 {self.reviewed_count(video_id)}줄(원어 수정·{task.label} 직접 수정)을 "
                f"포함한 기존 원어 자막과 {task.subtitle_label}이 사라집니다. 계속할까요?")

    @staticmethod
    def _line(db, video_id, line_id):
        row = db.execute("SELECT l.*, t.spoken_language FROM transcript_lines l JOIN transcripts t "
                         "ON t.id = l.transcript_id WHERE l.id = ? AND t.video_id = ?",
                         (line_id, video_id)).fetchone()
        if row is None:
            raise ValueError("자막 줄이 바뀌었습니다. 목록을 새로 확인하세요.")
        return row

    @staticmethod
    def _editable(db, video_id):
        if db.execute("SELECT 1 FROM subtitle_queue WHERE video_id = ? AND kind = ? AND state IN ('queued', 'transcribing')",
                      (video_id, TRANSCRIPTION)).fetchone():
            raise ValueError("원어 자막 재생성이 끝난 뒤 검수하세요.")

    def edit(self, video_id, line_id, text, *, translated=False, overwrite_reviewed=False, keep_reviewed=False):
        text = normalize_subtitle_text(text)
        if not text:
            raise ValueError("자막 텍스트를 입력하세요.")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._line(db, video_id, line_id)
            self._editable(db, video_id)
            eligible = row["spoken_language"] not in (None, "und")
            task = translation_task(row["spoken_language"])
            if translated and not eligible:
                raise ValueError("원어를 알 수 없는 자막은 처리할 수 없습니다.")
            if not translated and row["text"] == text:
                return
            reviewed = db.execute("SELECT translation_reviewed FROM subtitle_reviews WHERE line_id = ?",
                                  (line_id,)).fetchone()
            if not translated and reviewed and reviewed[0] and not overwrite_reviewed and not keep_reviewed:
                if task.kind == "translation":
                    raise ReviewConfirmationRequired("직접 고친 번역이 덮어써집니다. 계속할까요?")
                raise ReviewConfirmationRequired(f"직접 고친 {task.subtitle_label}이 있습니다. 사용자 수정본을 유지하거나 새 원어로 다시 {task.label}할지 선택하세요.")
            db.execute("INSERT OR IGNORE INTO subtitle_reviews(line_id) VALUES (?)", (line_id,))
            if translated:
                db.execute("UPDATE subtitle_reviews SET translation_reviewed = 1 WHERE line_id = ?", (line_id,))
                db.execute("INSERT INTO translation_lines VALUES (?, ?, ?, ?) ON CONFLICT(video_id, source, line_id) "
                           "DO UPDATE SET text = excluded.text", (line_id, text, video_id, TRANSCRIPT))
                db.execute("DELETE FROM translation_line_providers WHERE line_id = ? AND source = ?", (line_id, TRANSCRIPT))
                # 이미 실행 중인 응답도 이 줄을 다시 쓰지 못한다.
                db.execute("DELETE FROM translation_targets WHERE line_id = ? AND queue_id IN "
                           "(SELECT id FROM translation_queue WHERE video_id=? AND source=?)", (line_id, video_id, TRANSCRIPT))
                self.translations.finish_ready(db, video_id)
            else:
                record_before_change(db, [line_id], self._clock().isoformat())  # 처음 고칠 때만 고치기 전 줄을 남긴다
                db.execute("UPDATE transcript_lines SET text = ? WHERE id = ?", (text, line_id))
                db.execute("UPDATE subtitle_reviews SET original_reviewed = 1, translation_reviewed = ? "
                           "WHERE line_id = ?", (bool(keep_reviewed and reviewed and reviewed[0]), line_id))
                if eligible and not (keep_reviewed and reviewed and reviewed[0]):
                    self.translations.request(video_id, [line_id], connection=db, preserve_state=True)

    def range_bounds(self, video_id, start, end, *, connection=None):
        with (nullcontext(connection) if connection is not None else self._connect()) as db:
            duration = db.execute("SELECT duration FROM videos WHERE id = ?", (video_id,)).fetchone()
            if duration is None:
                raise ValueError("영상을 찾을 수 없습니다.")
            lines = db.execute("SELECT l.start, l.end FROM transcript_lines l JOIN transcripts t "
                               "ON t.id = l.transcript_id WHERE t.video_id = ?", (video_id,)).fetchall()
        return widen_range(start, end, lines, duration[0])

    def request_range(self, video_id, start, end):
        self._playback_location(video_id)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            start, end = self.range_bounds(video_id, start, end, connection=db)
            self._editable(db, video_id)
            transcript = db.execute("SELECT * FROM transcripts WHERE video_id = ?", (video_id,)).fetchone()
            if transcript is None:
                raise ValueError("먼저 원어 자막을 만드세요.")
            self._order.request(db, video_id, renew=True)
            db.execute("DELETE FROM subtitle_queue WHERE video_id = ? AND kind = ?", (video_id, TRANSCRIPTION))
            language = transcript["spoken_language"]
            cursor = db.execute("INSERT INTO subtitle_queue(video_id, spoken_language, requested_at) VALUES (?, ?, ?)",
                                (video_id, None if language == "und" else language, self._clock().isoformat()))
            db.execute("INSERT INTO subtitle_review_ranges VALUES (?, ?, ?, ?)",
                       (cursor.lastrowid, transcript["id"], start, end))
        return next(e for e in self._subtitles.queue() if e.id == cursor.lastrowid)

    def range_for(self, queue_id):
        with self._connect() as db:
            return db.execute("SELECT * FROM subtitle_review_ranges WHERE queue_id = ?", (queue_id,)).fetchone()

    def replace_range(self, db, pending, interval, segments, model):
        """겹치는 줄 전체를 덮는 확장 범위로 결과를 자른 뒤 원자적으로 교체한다. model은 새 줄을 만든 받아쓰기 모델이다
        (원어 자막의 모델 기록은 그대로 둔다)."""
        start, end = interval["start"], interval["end"]
        transcript_id = interval["transcript_id"]
        segments = tuple(replace(s, start=max(0, s.start), end=min(end - start, s.end)) for s in segments
                         if max(0, s.start) < min(end - start, s.end))
        removed = [row[0] for row in db.execute("SELECT id FROM transcript_lines WHERE transcript_id = ? "
                                                "AND start < ? AND end > ?", (transcript_id, end, start))]
        record_removed(db, removed, self._clock().isoformat(), RANGE)  # 지우기 전 줄을 남기고, 남긴 그 줄만 지운다
        db.executemany("DELETE FROM transcript_lines WHERE id = ?", [(line_id,) for line_id in removed])
        retained = db.execute("SELECT id, start FROM transcript_lines WHERE transcript_id = ? ORDER BY ordinal",
                              (transcript_id,)).fetchall()
        # UNIQUE는 행마다 검사된다. 모든 기존 순서를 먼저 충돌하지 않는 음수로 이동한다.
        db.execute("UPDATE transcript_lines SET ordinal = -ordinal - 1 WHERE transcript_id = ?", (transcript_id,))
        new = [(uuid4().hex, s) for s in segments]
        ordered = [(r["id"], r["start"]) for r in retained] + [(id_, start + s.start) for id_, s in new]
        ordered.sort(key=lambda item: item[1])
        ordinals = {id_: i for i, (id_, _) in enumerate(ordered)}
        db.executemany("UPDATE transcript_lines SET ordinal = ? WHERE id = ?",
                       [(ordinals[r["id"]], r["id"]) for r in retained])
        db.executemany("INSERT INTO transcript_lines VALUES (?, ?, ?, ?, ?, ?)",
                       [(id_, transcript_id, ordinals[id_], start + s.start, min(end, start + s.end), s.text.strip())
                        for id_, s in new])
        record_line_models(db, [id_ for id_, _ in new], model)
        language = db.execute("SELECT spoken_language FROM transcripts WHERE id = ?", (transcript_id,)).fetchone()[0]
        if new and language not in (None, "und"):
            self.translations.request(pending.video_id, [id_ for id_, _ in new], connection=db,
                                      preserve_state=True, continue_order=True)
        self.translations.finish_ready(db, pending.video_id)

    def export(self, video_id, *, translated=False, source=TRANSCRIPT):
        if source == ONSCREEN:
            return self._export_onscreen(video_id, translated)
        with self._connect() as db:
            db.execute("BEGIN")
            transcript = self._subtitles.transcript(video_id, connection=db)
            if transcript is None:
                raise ValueError("내보낼 원어 자막이 없습니다.")
            lines = self.lines(video_id, connection=db)
            title = db.execute("SELECT title FROM videos WHERE id = ?", (video_id,)).fetchone()[0]
            pending = _pending_retranslation(db, video_id, TRANSCRIPT) if translated else 0
        selected = tuple(replace(line.original, text=line.translation) if translated else line.original
                         for line in lines if not translated or line.translation is not None)
        if not selected:
            raise ValueError("내보낼 자막 줄이 없습니다")
        task = translation_task(transcript.spoken_language)
        language = ("ko.refined" if task.kind == "refinement" else "ko") if translated else transcript.spoken_language or "und"
        return SubtitleExport(transcript_srt(replace(transcript, lines=selected)), len(lines) - len(selected),
                              self._export_path(video_id, title, language), pending, task.label, task.subtitle_label)

    def _export_onscreen(self, video_id, translated):
        """영역이 여럿이어도 화면 자막 줄의 시각 순서(시작, 영역, 줄 순서)로 한 파일에 합친다."""
        with self._connect() as db:
            db.execute("BEGIN")
            original = self.translations.sources.lines(ONSCREEN, video_id, connection=db)
            # 영역만 정하고 아직 읽지 않았으면 화면 자막이 없다. 읽은 글자 없음은 줄이 빈 화면 자막이다.
            if original is None or not original.complete and not original.lines:
                raise ValueError("내보낼 화면 자막이 없습니다")
            title = db.execute("SELECT title FROM videos WHERE id = ?", (video_id,)).fetchone()[0]
            # 검수 줄과 같은 규칙: 확정 번역 줄이 먼저이고, 없으면 진행 중인 요청의 저장된 묶음을 쓴다.
            saved = {**dict(db.execute("SELECT target.line_id, target.text FROM translation_targets target "
                                       "JOIN translation_queue q ON q.id = target.queue_id "
                                       "WHERE q.video_id = ? AND q.source = ? AND target.text IS NOT NULL",
                                       (video_id, ONSCREEN))),
                     **dict(db.execute("SELECT line_id, text FROM translation_lines WHERE video_id = ? AND source = ?",
                                       (video_id, ONSCREEN)))} if translated else {}
            pending = _pending_retranslation(db, video_id, ONSCREEN) if translated else 0
        lines = original.lines
        selected = tuple(TranscriptLine(line.id, line.start, line.end, saved[line.id]) if translated else line
                         for line in lines if not translated or line.id in saved)
        if not selected:
            raise ValueError("내보낼 자막 줄이 없습니다")
        task = translation_task(None, source=ONSCREEN)
        # 영역마다 읽을 언어가 다를 수 있다. 여러 언어면 ISO 639의 mul(여러 언어)로 적는다.
        languages = {line.language for line in lines}
        language = "ko" if translated else languages.pop() if len(languages) == 1 else "mul"
        return SubtitleExport(subtitle_srt(selected), len(lines) - len(selected),
                              self._export_path(video_id, title, f"{language}.onscreen"), pending,
                              task.label, task.subtitle_label)

    def onscreen_export_available(self, video_id, *, translated=False):
        """_export_onscreen이 거부하지 않는가. 줄 묶음과 SRT를 만들지 않고 현재 화면 자막 줄 하나만 찾는다."""
        translation = """ AND (EXISTS (SELECT 1 FROM translation_lines saved
                WHERE saved.video_id = r.video_id AND saved.source = :source AND saved.line_id = l.id)
            OR EXISTS (SELECT 1 FROM translation_queue q JOIN translation_targets target ON target.queue_id = q.id
                WHERE q.video_id = r.video_id AND q.source = :source AND target.line_id = l.id
                AND target.text IS NOT NULL))"""
        with self._connect() as db:
            return bool(db.execute(
                "SELECT EXISTS (SELECT 1 FROM onscreen_subtitle_lines l "
                "JOIN onscreen_subtitles s ON s.id = l.generation_id "
                "JOIN onscreen_subtitle_regions r ON r.id = s.region_id "
                f"WHERE r.video_id = :video{translation if translated else ''})",
                dict(video=video_id, source=ONSCREEN)).fetchone()[0])

    def _export_path(self, video_id, title, suffix):
        filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).rstrip(". ") or "영상"
        # Windows의 예약 장치 이름은 확장자를 붙여도 파일 이름으로 쓸 수 없다.
        if re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]",
                        filename.split(".", 1)[0].rstrip(), re.I):
            filename = "_" + filename
        # 언어와 확장자 자리를 남겨 둔다. 경계에 걸린 글자는 통째로 뺀다.
        ending = f".{suffix}.srt"
        encoding, limit = ("utf-16-le", 510) if os.name == "nt" else ("utf-8", 255)
        available = limit - len(ending.encode(encoding))
        filename = filename.encode(encoding)[:available].decode(encoding, errors="ignore").rstrip(". ")
        # 파일 없음 영상도 검수·내보내기는 가능하다. 위치가 없으면 홈 폴더를 제안한다.
        try:
            folder = self._playback_location(video_id).path.parent
        except (ValueError, FileNotFoundError):
            folder = Path.home()
        return folder / (filename + ending)


def _pending_retranslation(db, video_id, source):
    """저장된 번역이 있지만 다시 번역을 기다리는 줄 수."""
    return db.execute("SELECT COUNT(*) FROM translation_targets target "
                      "JOIN translation_lines saved ON saved.line_id = target.line_id AND saved.source=? "
                      "JOIN translation_queue q ON q.id = target.queue_id "
                      "WHERE q.video_id = ? AND q.source=?", (source, video_id, source)).fetchone()[0]

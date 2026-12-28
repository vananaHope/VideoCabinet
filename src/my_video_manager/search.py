"""검색 결과와 자막 FTS5 색인. 트리거는 앱 전용 SQL 함수에 의존하지 않는다."""

from dataclasses import dataclass
import json
from pathlib import Path
from threading import Event, Lock
from .translation_kind import ONSCREEN_TRANSLATION, translation_task
from .translation_source import ONSCREEN, TRANSCRIPT

from typing import Literal
import unicodedata


SearchSource = Literal["title", "filename", "tag", "note", "transcript", "translation", "refinement", "external",
                       "onscreen", "onscreen_translation", "scene"]
SEARCH_LIMIT = 500
SOURCE_LABELS = {"title": "제목", "filename": "파일 이름", "tag": "태그", "note": "메모",
                 "transcript": "원어 자막", "translation": "번역 자막", "refinement": translation_task("ko").subtitle_label,
                 "external": "외부 자막", "onscreen": "화면 자막", "onscreen_translation": ONSCREEN_TRANSLATION.subtitle_label,
                 "scene": "장면"}
# (검색 출처, 표, 줄 ID 열, 번역 출처). 번역 출처가 있으면 translation_lines에서 그 출처의 줄만 색인한다.
SUBTITLE_SOURCES = (("transcript", "transcript_lines", "id", None),
                    ("translation", "translation_lines", "line_id", TRANSCRIPT),
                    ("external", "external_subtitle_lines", "id", None),
                    ("onscreen", "onscreen_subtitle_lines", "id", None),
                    ("onscreen_translation", "translation_lines", "line_id", ONSCREEN))
SUBTITLE_RESULT_SOURCES = ("transcript", "translation", "refinement", "external", "onscreen", "onscreen_translation")
BULK_NORMALIZATION_THRESHOLD = 10_000

CONTENT_UPDATE_TRIGGER = """CREATE TRIGGER IF NOT EXISTS search_content_update
    AFTER UPDATE ON search_subtitle_lines BEGIN
    INSERT INTO subtitle_search_v2(subtitle_search_v2, rowid, normalized)
        SELECT 'delete', old.id, old.normalized WHERE old.normalized IS NOT NULL;
    INSERT INTO subtitle_search_v2(rowid, normalized)
        SELECT new.id, new.normalized WHERE new.normalized IS NOT NULL; END"""


@dataclass(frozen=True)
class SearchResult:
    video_id: int
    title: str
    source: SearchSource
    text: str
    start: float | None = None
    missing: bool = False
    language: str | None = None
    # 장면 결과만: 검색어와 장면의 유사도(코사인). 클수록 닮았다.
    score: float | None = None
    # 자막 결과만: 그 줄이 끝나는 시각.
    end: float | None = None
    # 같은 영상·출처의 결과를 가르는 이름(자막 줄, 태그, 메모의 ID나 파일 이름). 없으면 시각이 그 구실을 한다(장면).
    identity: str | None = None

    @property
    def key(self) -> str:
        """이 결과 하나만 가리키는 이름. 목록을 다시 찾아도 같은 결과면 같다."""
        # 한국어 줄은 다듬기 전후 가운데 하나만 나오므로 다듬어져 출처가 바뀌어도 같은 결과다.
        source = "transcript" if self.source == "refinement" else self.source
        return f"{self.video_id}:{source}:{self.start if self.identity is None else self.identity}"


@dataclass(frozen=True)
class SearchResponse:
    results: tuple[SearchResult, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class SceneSearch:
    """뒤에서 찾은 장면 결과와 장면 검색 상태. 화면 스레드가 DB·디스크를 건드리지 않고 읽는다."""
    query: str = ''
    results: tuple[SearchResult, ...] = ()
    truncated: bool = False
    searching: bool = False
    opening: bool = False
    error: str = ''
    indexed: int = 0
    model_ready: bool | None = None


def in_shown_order(shown, found) -> list[SearchResult]:
    """보이던 결과의 자리를 지키며 새로 찾은 결과를 합친다. 같은 결과는 새 내용으로 바꾸고 처음 보는 것만 뒤에 붙인다."""
    return list({result.key: result for result in (*shown, *found)}.values())


def search_key(text: str) -> str:
    """띄어쓰기·대소문자·Unicode 표현 차이를 무시한 리터럴 부분 검색."""
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


class Search:
    def __init__(self, connect):
        self._connect = connect
        self._ready = Event()
        self._preparing = Lock()
        # 쓰기 경로는 준비 작업 전에 호출되어도 안전해야 한다. 가벼운 스키마와
        # 함수에 의존하지 않는 트리거만 즉시 설치하고 기존 데이터 처리는 미룬다.
        self._install_schema()

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    def prepare(self) -> None:
        """별도 스레드에서 호출할 수 있다. 동시 요청은 한 번의 준비 작업을 공유한다."""
        if self.ready:
            return
        with self._preparing:
            if not self.ready:
                with self._connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    for source, table, identifier, translation_source in SUBTITLE_SOURCES:
                        self._backfill_source(db, source, table, identifier, translation_source)
                    self._normalize_pending(db)
                self._ready.set()

    def _install_schema(self):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # 이전 검색 빌드의 함수 의존 트리거를 반드시 교체한다.
            for source, *_ in SUBTITLE_SOURCES:
                for event in ("insert", "delete", "update"):
                    db.execute(f"DROP TRIGGER IF EXISTS search_{source}_{event}")
            db.execute("DROP TABLE IF EXISTS subtitle_search")
            db.execute("""CREATE TABLE IF NOT EXISTS search_subtitle_lines (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, line_id TEXT NOT NULL,
                text TEXT NOT NULL, normalized TEXT, UNIQUE(source, line_id)
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS search_pending_normalization
                ON search_subtitle_lines(id) WHERE normalized IS NULL""")
            db.execute("CREATE TABLE IF NOT EXISTS search_backfill_sources (source TEXT PRIMARY KEY)")
            db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS subtitle_search_v2 USING fts5(
                normalized, content='search_subtitle_lines', content_rowid='id', tokenize='trigram'
            )""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS search_content_insert
                AFTER INSERT ON search_subtitle_lines WHEN new.normalized IS NOT NULL BEGIN
                INSERT INTO subtitle_search_v2(rowid, normalized) VALUES(new.id, new.normalized); END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS search_content_delete
                AFTER DELETE ON search_subtitle_lines WHEN old.normalized IS NOT NULL BEGIN
                INSERT INTO subtitle_search_v2(subtitle_search_v2, rowid, normalized)
                VALUES('delete', old.id, old.normalized); END""")
            db.execute(CONTENT_UPDATE_TRIGGER)
            for source, table, identifier, translation_source in SUBTITLE_SOURCES:
                self._install_source(db, source, table, identifier, translation_source)

    @staticmethod
    def _install_source(db, source, table, identifier, translation_source):
        # 식별자는 위의 상수만 사용한다. 원문 저장·수정·삭제는 함수 없는 접속에서도 동작한다.
        insert = f"""INSERT INTO search_subtitle_lines(source, line_id, text)
            VALUES('{source}', new.{identifier}, new.text)
            ON CONFLICT(source, line_id) DO UPDATE SET text=excluded.text, normalized=NULL;"""
        # line_id is TEXT even for integer external IDs; matching affinity keeps
        # SQLite on the (source, line_id) index for every subtitle source.
        delete = f"DELETE FROM search_subtitle_lines WHERE source='{source}' AND line_id=CAST(old.{identifier} AS TEXT);"
        for event, body in (("INSERT", insert), ("DELETE", delete), ("UPDATE", delete + insert)):
            trigger_event = "UPDATE OF text" if event == "UPDATE" else event
            reference = "old" if event == "DELETE" else "new"
            condition = f"WHEN {reference}.source='{translation_source}'" if translation_source else ""
            db.execute(f"""CREATE TRIGGER search_{source}_{event.lower()}
                AFTER {trigger_event} ON {table} {condition} BEGIN {body} END""")
    @staticmethod
    def _backfill_source(db, source, table, identifier, translation_source):
        # 준비 전에 새 줄을 저장해도 기존 줄을 빠뜨리지 않도록 완료 표식은 별도로 둔다.
        # 출처마다 표식이 따로라 새로 더한 출처도 처음 준비할 때 기존 줄을 한 번 채운다.
        if not db.execute("SELECT 1 FROM search_backfill_sources WHERE source=?", (source,)).fetchone():
            condition = " WHERE source=?" if translation_source else ""
            parameters = (source, translation_source) if translation_source else (source,)
            db.execute(f"""INSERT OR IGNORE INTO search_subtitle_lines(source, line_id, text)
                SELECT ?, {identifier}, text FROM {table}{condition}""", parameters)
            db.execute("INSERT INTO search_backfill_sources VALUES (?)", (source,))

    @staticmethod
    def _normalize_pending(db):
        bulk = db.execute("""SELECT count(*) FROM (SELECT id FROM search_subtitle_lines
            WHERE normalized IS NULL LIMIT ?)""", (BULK_NORMALIZATION_THRESHOLD,)).fetchone()[0] >= BULK_NORMALIZATION_THRESHOLD
        if bulk:
            # 같은 쓰기 트랜잭션 안에서만 트리거를 잠시 빼고 한 번에 재색인한다.
            # 실패 시 DDL과 데이터가 함께 롤백되므로 외부 연결은 중간 상태를 보지 않는다.
            db.execute("DROP TRIGGER search_content_update")
        while rows := db.execute("SELECT id, text FROM search_subtitle_lines WHERE normalized IS NULL LIMIT 1000").fetchall():
            db.executemany("UPDATE search_subtitle_lines SET normalized=? WHERE id=?",
                           [(search_key(row["text"]), row["id"]) for row in rows])
        if bulk:
            db.execute("INSERT INTO subtitle_search_v2(subtitle_search_v2) VALUES('rebuild')")
            db.execute(CONTENT_UPDATE_TRIGGER)

    def find(self, query: str, videos) -> SearchResponse:
        return self._find(query, videos, SEARCH_LIMIT)

    def still_found(self, query: str, videos, results) -> tuple[SearchResult, ...]:
        """앞서 찾은 글자 결과 가운데 지금도 일치하는 것을 새로 읽어 같은 순서로 돌려준다.

        상한에서 밀려나 find()에 없는 결과와 더는 일치하지 않는 결과를 가른다.
        """
        lines = [result.identity for result in results if result.source in SUBTITLE_RESULT_SOURCES]
        matching = {result.key: result for result in self._find(query, videos, None, lines).results}
        return tuple(matching[result.key] for result in results if result.key in matching)

    def _find(self, query, videos, limit, line_ids=None):
        self.prepare()
        key = search_key(query)
        if not key:
            return SearchResponse()
        by_id = {video.id: video for video in videos}
        results = []

        def add(video_id, source, text, identity, start=None, end=None, language=None):
            video = by_id.get(video_id)
            if video is not None and key in search_key(text):
                results.append(SearchResult(video_id, video.title, source, text, start, video.missing, language,
                                            end=end, identity=str(identity)))
            return limit is not None and len(results) > limit

        def response():
            selected = results[:limit]
            subtitles = [result for result in selected if result.source in SUBTITLE_RESULT_SOURCES]
            other = [result for result in selected if result.source not in SUBTITLE_RESULT_SOURCES]
            subtitles.sort(key=lambda result: (result.video_id, result.start, result.source, result.text))
            return SearchResponse(tuple(other + subtitles), len(results) > len(selected))

        for video in videos:
            if add(video.id, "title", video.title, ""):
                return response()
        for video in videos:
            for name in dict.fromkeys(Path(location.path).name for location in video.locations):
                if add(video.id, "filename", name, name):
                    return response()
        with self._connect() as db:
            # 검색 직전에 미정규화 행을 채운다. 부분 인덱스로 이미 처리한 줄은 다시 읽지 않는다.
            db.execute("BEGIN IMMEDIATE")
            self._normalize_pending(db)
            for row in db.execute("""SELECT a.video_id, t.id, t.name FROM video_tags a
                    JOIN tags t ON t.id = a.tag_id
                    UNION SELECT h.video_id, t.id, t.name FROM highlight_tags a
                    JOIN tags t ON t.id = a.tag_id JOIN highlights h ON h.id = a.highlight_id"""):
                if add(row["video_id"], "tag", row["name"], row["id"]):
                    return response()
            for row in db.execute("SELECT id, video_id, note, start FROM highlights WHERE note IS NOT NULL ORDER BY id"):
                if add(row["video_id"], "note", row["note"], row["id"], row["start"]):
                    return response()
            # 1~2자는 리터럴 부분 문자열 조회, 3자 이상은 FTS5 후보 조회.
            # 커서는 상한+1개를 찾으면 즉시 닫아 전체 결과를 만들거나 정렬하지 않는다.
            if line_ids is not None:
                sources = ", ".join(f"'{source}'" for source, *_ in SUBTITLE_SOURCES)
                candidates = f"""SELECT * FROM search_subtitle_lines WHERE source IN ({sources})
                    AND line_id IN (SELECT value FROM json_each(?)) AND instr(normalized, ?) > 0"""
                values = (json.dumps(line_ids), key)
            elif len(key) < 3:
                candidates, values = "SELECT * FROM search_subtitle_lines WHERE instr(normalized, ?) > 0", (key,)
            else:
                candidates = """SELECT c.* FROM subtitle_search_v2 f
                    JOIN search_subtitle_lines c ON c.id=f.rowid WHERE subtitle_search_v2 MATCH ?"""
                values = ('"' + key.replace('"', '""') + '"',)
            seen_korean_lines = set()
            # 화면 번역 자막은 화면 자막 줄과 일대일이라 그 줄의 시각과 영상을 쓴다.
            # 지난 세대의 줄이면 영상을 찾지 못해 결과에서 빠진다.
            for row in db.execute(f"""SELECT c.source, c.line_id, t.spoken_language, c.text,
                    coalesce(l.start, e.start, o.start) AS start, coalesce(l.end, e.end, o.end) AS end,
                    coalesce(t.video_id, f.video_id, r.video_id) AS video_id, s.language
                    FROM ({candidates}) c
                    LEFT JOIN transcript_lines l ON c.source IN ('transcript', 'translation') AND l.id=c.line_id
                    LEFT JOIN transcripts t ON t.id=l.transcript_id
                    LEFT JOIN external_subtitle_lines e ON c.source='external' AND e.id=c.line_id
                    LEFT JOIN external_subtitles s ON s.id=e.subtitle_id
                    LEFT JOIN external_subtitle_files f ON f.id=s.file_id
                    LEFT JOIN onscreen_subtitle_lines o ON c.source IN ('onscreen', 'onscreen_translation') AND o.id=c.line_id
                    LEFT JOIN onscreen_subtitles g ON g.id=o.generation_id
                    LEFT JOIN onscreen_subtitle_regions r ON r.id=g.region_id""", values):
                source, text = row['source'], row['text']
                task = translation_task(row['spoken_language'])
                if task.kind == 'refinement' and source in ('transcript', 'translation'):
                    if row['line_id'] in seen_korean_lines:
                        continue
                    seen_korean_lines.add(row['line_id'])
                    if source == 'transcript':
                        # 같은 ID만 조회해 첫 일치 위치에서 다듬은 행을 고른다.
                        # 전체 후보 정렬 없이 상한+1개에서 읽기를 끝낼 수 있다.
                        refined = db.execute('SELECT text FROM translation_lines WHERE line_id=? AND source=?',
                                             (row['line_id'], TRANSCRIPT)).fetchone()
                        if refined is not None and key in search_key(refined['text']):
                            source, text = task.kind, refined['text']
                    else:
                        source = task.kind
                if add(row["video_id"], source, text, row["line_id"], row["start"], row["end"], row["language"]):
                    break
        return response()

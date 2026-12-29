"""영상 옆의 읽기 전용 자막 파일을 찾고, 언어별 줄과 읽기 경고를 보관한다."""

from bisect import bisect_left
from collections import Counter, defaultdict, deque
from concurrent.futures import CancelledError
from dataclasses import dataclass
import errno
from html import unescape
from html.parser import HTMLParser
from itertools import islice
import math
import os
from pathlib import Path
import re

from .run_unique_ids import RunUniqueIds


EXTENSIONS = {".srt", ".vtt", ".smi"}
WARNING_PREFIX = "외부 자막: "
PARSER_GENERATION = 3
PARSER_GENERATION_KEY = "external_subtitles.parser_generation"
PENDING_REPARSE_KEY = "external_subtitles.pending_reparse_paths"
LANGUAGES = {
    "ko": "ko", "kor": "ko", "korean": "ko", "krcc": "ko",
    "en": "en", "eng": "en", "english": "en", "encc": "en",
    "ja": "ja", "jpn": "ja", "japanese": "ja", "jpcc": "ja",
    "zh": "zh", "zho": "zh", "chi": "zh", "chinese": "zh", "cncc": "zh",
}


@dataclass(frozen=True)
class ExternalSubtitleLine:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class ExternalSubtitle:
    language: str | None
    language_class: str
    lines: tuple[ExternalSubtitleLine, ...]


@dataclass(frozen=True)
class ExternalSubtitleFile:
    id: int
    video_id: int
    path: Path
    encoding: str | None
    warning: str | None
    subtitles: tuple[ExternalSubtitle, ...]


@dataclass(frozen=True)
class ExternalSubtitleTrackSummary:
    language: str | None
    language_class: str
    line_count: int


@dataclass(frozen=True)
class ExternalSubtitleFileSummary:
    id: int
    name: str
    warning: str | None
    subtitles: tuple[ExternalSubtitleTrackSummary, ...]
    parent_parts: tuple[str, ...] = ()


class _ReadError(ValueError):
    """파서에서 사용자를 위해 작성한 읽기 실패 문구."""


def _read_error_message(error, *, folder=False):
    if isinstance(error, _ReadError):
        return str(error)
    if isinstance(error, UnicodeError):
        return "자막의 문자 인코딩이 올바르지 않습니다. UTF-8, UTF-16, CP949/EUC-KR 파일인지 확인해 주세요."
    if isinstance(error, OSError):
        target = "자막 폴더를" if folder else "자막 파일을"
        winerror = getattr(error, "winerror", None)
        if isinstance(error, PermissionError) and winerror in (None, 5):
            message = f"{target} 읽을 권한이 없습니다. 접근 권한을 확인해 주세요."
        elif isinstance(error, FileNotFoundError):
            message = f"{target} 찾을 수 없습니다. 다시 검사해 주세요."
        else:
            subject = "폴더와" if folder else "파일과"
            message = f"{target} 읽지 못했습니다. {subject} 저장 장치 상태를 확인해 주세요."
        if winerror is None and error.errno in (errno.EACCES, errno.ENOENT):
            return message
        # str(error)는 filename을 포함한다. strerror에도 경로를 넣는 공급자가 있어 가린다.
        detail = error.strerror or type(error).__name__
        for filename in (error.filename, error.filename2):
            if isinstance(filename, (str, bytes, os.PathLike)) and filename:
                detail = detail.replace(os.fsdecode(filename), "[경로 생략]")
        detail = re.sub(r'''(?:[A-Za-z]:[\\/]|\\\\|(?<![\w.])(?:~/|/)(?=[\w.]))[^\r\n"'<>]*''', "[경로 생략]", detail)
        return f"{message} (원인: {detail})"
    return ("자막 형식을 해석하지 못했습니다. 파일 내용과 자막 시각을 확인해 주세요. "
            f"(원인: {type(error).__name__})")


def _extends(name, stem):
    """확장자를 뺀 자막 이름이 영상 이름 그대로이거나 구분 문자로 이어지는지. 둘 다 casefold한 값이다."""
    return name.startswith(stem) and (len(name) == len(stem) or name[len(stem)] in "._- [(")


def connects(video: Path, subtitle: Path) -> bool:
    """이 위치의 영상에 연결될 수 있는 자막 파일인지. 더 긴 이름의 영상이 가져가는 경우는 refresh가 정한다."""
    return subtitle.parent == video.parent and _extends(subtitle.stem.casefold(), video.stem.casefold())


def _language(value):
    return next((LANGUAGES[token] for token in re.split(r"[^a-z]+", value.casefold())
                 if token in LANGUAGES), None)


def _decode(data):
    # BOM을 우선한다. BOM 없는 UTF-16은 ASCII 타임코드의 NUL 바이트로 판별한다.
    # 짧은 CP949의 유효 UTF-8 바이트나 NUL 위치가 치우친 UTF-16은 오판할 수 있다.
    if data.startswith(b"\xef\xbb\xbf"):
        return data.rstrip(b"\x00").decode("utf-8-sig"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16-le" if data.startswith(b"\xff\xfe") else "utf-16-be"
        if len(data) % 2 and data.endswith(b"\x00"):
            data = data[:-1]
        return data[2:].decode(encoding).rstrip("\x00"), encoding
    # 판별에서만 끝 NUL을 제외한다. UTF-16의 마지막 코드 단위는 보존한다.
    trimmed = data.rstrip(b"\x00")
    if b"\x00" in trimmed:
        sample = trimmed[:512]
        encoding = "utf-16-le" if sample[1::2].count(0) > sample[::2].count(0) else "utf-16-be"
        if len(data) % 2 and data.endswith(b"\x00"):
            data = data[:-1]
        return data.decode(encoding).rstrip("\x00"), encoding
    for encoding in ("utf-8", "cp949", "euc-kr"):
        try:
            return trimmed.decode(encoding), encoding
        except UnicodeDecodeError:
            pass
    raise _ReadError("지원 인코딩(UTF-8, UTF-16, CP949/EUC-KR)으로 읽을 수 없습니다.")


def _plain(value):
    value = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", "", value, flags=re.I | re.S)
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
    value = re.sub(r"<[^>]*>", "", value)
    return "\n".join(line for raw in unescape(value).splitlines() if (line := " ".join(raw.split())))


_TIME = r"(?:\d+:)?\d{2}:\d{2}[.,]\d{3}"
_CUE = re.compile(rf"^\s*({_TIME})\s*-->\s*({_TIME})(?:\s+.*)?$")


def _seconds(value):
    parts = value.replace(",", ".").split(":")
    if float(parts[-1]) >= 60 or (len(parts) == 3 and int(parts[-2]) >= 60):
        raise ValueError("자막 시각의 분·초가 잘못되었습니다.")
    seconds = sum(float(part) * 60 ** index for index, part in enumerate(reversed(parts)))
    if not math.isfinite(seconds * 1000):
        raise ValueError("밀리초로 표시할 수 없는 자막 시각입니다.")
    return seconds


def _timed_text(text, language):
    lines = []
    skipped = 0
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    # Metadata belongs to the header, but some writers omit its blank terminator.
    if re.match(r"^WEBVTT(?:\s|$)", text):
        rows = text.splitlines()
        index = 1
        while index < len(rows) and rows[index].strip() and "-->" not in rows[index]:
            index += 1
        text = "\n".join(rows[index:]).lstrip()
    for block in re.split(r"\n\s*\n", text):
        rows = block.splitlines()
        if not rows or re.match(r"^(WEBVTT|NOTE|STYLE|REGION)(?:\s|$)", rows[0]):
            continue
        index = 0 if _CUE.match(rows[0]) else 1
        match = _CUE.match(rows[index]) if index < len(rows) else None
        if not match:
            skipped += 1
            continue
        try:
            start, end = map(_seconds, match.groups())
        except ValueError:
            skipped += 1
            continue
        if end <= start:
            skipped += 1
            continue
        value = _plain("\n".join(rows[index + 1:]))
        if value:
            lines.append(ExternalSubtitleLine(start, end, value))
    return (ExternalSubtitle(language, "", tuple(lines)),), skipped


class _Sami(HTMLParser):
    """SMI는 P 종료 태그를 생략할 수 있으므로 다음 P/SYNC에서도 문단을 닫는다."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.syncs = []
        self.start = None
        self.paragraphs = {}
        self.language_class = ""
        self.parts = []
        self.in_paragraph = False
        self.has_p = False
        self.hidden = 0
        self.skipped = 0

    def _paragraph(self):
        if self.in_paragraph:
            text = "\n".join(line for raw in "".join(self.parts).splitlines()
                             if (line := " ".join(raw.split())))
            previous = self.paragraphs.get(self.language_class, "")
            self.paragraphs[self.language_class] = "\n".join(filter(None, (previous, text)))
        self.parts = []
        self.in_paragraph = False

    def _sync(self):
        self._paragraph()
        if self.start is not None:
            self.syncs.append((self.start, self.paragraphs, self.has_p))
        self.paragraphs = {}
        self.has_p = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("style", "script"):
            self.hidden += 1
        elif not self.hidden and tag == "sync":
            self._sync()
            value = attrs.get("start") or ""
            milliseconds = float(value) if re.fullmatch(r"-?\d+", value) else math.nan
            if not math.isfinite(milliseconds):
                self.skipped += 1
                self.start = None
            else:
                self.start = milliseconds / 1000
        elif not self.hidden and tag == "p":
            self._paragraph()
            self.has_p = True
            self.language_class = (attrs.get("class") or "").casefold()
            self.in_paragraph = True
        elif not self.hidden and tag == "br" and self.in_paragraph:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = max(0, self.hidden - 1)
        elif tag == "p":
            self._paragraph()

    def handle_data(self, data):
        if self.hidden:
            return
        if not self.in_paragraph and self.start is not None and data.strip():
            self.language_class = ""
            self.in_paragraph = True
        if self.in_paragraph:
            self.parts.append(data)


def _sami(text, language, duration):
    parser = _Sami()
    parser.feed(text)
    parser.close()
    parser._sync()
    if not parser.syncs:
        raise _ReadError("자막 형식을 해석하지 못했습니다. SMI SYNC 시각을 찾을 수 없습니다.")
    declared = {}
    for name, body in re.findall(r"\.([\w-]+)\s*\{([^}]+)\}", text):
        match = re.search(r"\blang\s*:\s*([\w-]+)", body, re.I)
        if match:
            declared[name.casefold()] = _language(match[1])
    histories = {}
    skipped = parser.skipped
    for start, paragraphs, has_p in sorted(parser.syncs, key=lambda sync: sync[0]):
        start = max(0, start)
        # P-less SYNC replaces all active classes with its default text (if any).
        if not has_p:
            paragraphs = dict.fromkeys(histories, "") | paragraphs
        for name, value in paragraphs.items():
            histories.setdefault(name, []).append((start, value))
    tracks = {}
    for name, syncs in histories.items():
        track = tracks.setdefault(name, [])
        for index, (start, value) in enumerate(syncs):
            end = (syncs[index + 1][0] if index + 1 < len(syncs)
                   else duration if math.isfinite(duration) and duration > 0 else start + 5)
            if value and end > start:
                track.append(ExternalSubtitleLine(start, end, value))
    return tuple(ExternalSubtitle(declared.get(name) or _language(name) or language, name, tuple(lines))
                 for name, lines in tracks.items()), skipped


class ExternalSubtitles:
    def __init__(self, connect, settings):
        self._connect = connect
        self._settings = settings
        with connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS external_subtitle_files (
                id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES videos(id),
                path TEXT NOT NULL, size INTEGER, mtime_ns INTEGER, encoding TEXT, warning TEXT,
                UNIQUE(video_id, path))""")
            db.execute("""CREATE TABLE IF NOT EXISTS external_subtitles (
                id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES external_subtitle_files(id)
                ON DELETE CASCADE, language TEXT, language_class TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS external_subtitles_file ON external_subtitles(file_id)")
            db.execute("""CREATE TABLE IF NOT EXISTS external_subtitle_lines (
                id INTEGER PRIMARY KEY, subtitle_id INTEGER NOT NULL REFERENCES external_subtitles(id)
                ON DELETE CASCADE, start REAL NOT NULL, end REAL NOT NULL, text TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS external_subtitle_lines_track ON external_subtitle_lines(subtitle_id)")
        self._line_ids = RunUniqueIds(connect, "external_subtitle_lines")

    def files(self, video_id):
        with self._connect() as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM videos WHERE id=?", (video_id,)).fetchone():
                raise ValueError("영상을 찾을 수 없습니다.")
            result = []
            for file in db.execute("SELECT * FROM external_subtitle_files WHERE video_id=? ORDER BY path", (video_id,)):
                tracks = []
                for track in db.execute("SELECT * FROM external_subtitles WHERE file_id=? ORDER BY id", (file["id"],)):
                    lines = tuple(ExternalSubtitleLine(row["start"], row["end"], row["text"]) for row in db.execute(
                        "SELECT * FROM external_subtitle_lines WHERE subtitle_id=? ORDER BY start, id", (track["id"],)))
                    tracks.append(ExternalSubtitle(track["language"], track["language_class"], lines))
                result.append(ExternalSubtitleFile(file["id"], video_id, Path(file["path"]),
                                                   file["encoding"], file["warning"], tuple(tracks)))
            return tuple(result)

    def summaries(self, video_id):
        """선택 영상의 파일·언어별 줄 수만 조회하며 자막 본문은 읽지 않는다."""
        with self._connect() as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM videos WHERE id=?", (video_id,)).fetchone():
                raise ValueError("영상을 찾을 수 없습니다.")
            rows = db.execute("""SELECT f.id, f.path, f.warning, s.id AS track_id,
                s.language, s.language_class, count(l.id) AS line_count
                FROM external_subtitle_files f
                LEFT JOIN external_subtitles s ON s.file_id=f.id
                LEFT JOIN external_subtitle_lines l ON l.subtitle_id=s.id
                WHERE f.video_id=? GROUP BY f.id, s.id ORDER BY f.path, s.id""", (video_id,))
            files = {}
            for row in rows:
                file = files.setdefault(row["id"], (row, []))
                if row["track_id"] is not None:
                    file[1].append(ExternalSubtitleTrackSummary(
                        row["language"], row["language_class"], row["line_count"]))
            paths = {id: Path(row["path"]) for id, (row, _) in files.items()}
            names = Counter(path.name.casefold() for path in paths.values())
            tails = {id: path.parent.parts[-1:] if names[path.name.casefold()] > 1 else ()
                     for id, path in paths.items()}
            while True:
                counts = Counter((paths[id].name.casefold(), tuple(p.casefold() for p in parts))
                                 for id, parts in tails.items())
                collisions = [id for id, parts in tails.items() if parts and
                              counts[paths[id].name.casefold(), tuple(p.casefold() for p in parts)] > 1
                              and len(parts) < len(paths[id].parent.parts)]
                if not collisions:
                    break
                for id in collisions:
                    tails[id] = paths[id].parent.parts[-len(tails[id]) - 1:]
            return tuple(ExternalSubtitleFileSummary(row["id"],
                         paths[row["id"]].name, row["warning"], tuple(tracks), tails[row["id"]])
                         for row, tracks in files.values())

    def refresh(self, video_ids=None, *, folders=None, skipped_folders=(), preserved_folders=(),
                complete_scan=False, failed_paths=()):
        """한 검사에서 폴더 목록은 한 번만 읽고, 변경되었거나 경고가 있는 파일을 파싱한다.

        preserved_folders(끊긴 감시 폴더) 아래의 자막 기록은 확인하지 않고 그대로 둔다.
        """
        reparse = self._settings.get(PARSER_GENERATION_KEY) != PARSER_GENERATION
        pending = {Path(path) for path in self._settings.get(PENDING_REPARSE_KEY, [])}
        deferred = {Path(path) for path in (*preserved_folders, *failed_paths, *skipped_folders)}
        with self._connect() as db:
            locations = db.execute("""SELECT l.video_id, l.path, v.duration FROM locations l
                JOIN videos v ON v.id=l.video_id""").fetchall()
            old = db.execute("SELECT * FROM external_subtitle_files").fetchall()
            if preserved_folders:
                def available(row):
                    return not any(Path(row["path"]).is_relative_to(folder) for folder in preserved_folders)
                locations = [row for row in locations if available(row)]
                old = [row for row in old if available(row)]
            if folders is not None:
                def in_scope(row):
                    path = Path(row["path"])
                    return (any(path.is_relative_to(folder) for folder in folders)
                            and not any(path.is_relative_to(folder) for folder in skipped_folders))
                locations = [row for row in locations if in_scope(row)]
                old = [row for row in old if in_scope(row)]
            if video_ids is not None:
                # Registering a longer name can take a sidecar away from another
                # video in this directory. Reconcile all its registered siblings.
                affected = {Path(row["path"]).parent for row in (*locations, *old) if row["video_id"] in video_ids}
                locations = [row for row in locations if Path(row["path"]).parent in affected]
                old = [row for row in old if Path(row["path"]).parent in affected]
            previous = {(row["video_id"], row["path"]): row for row in old}
            directories = {}
            found = {}
            warnings = []
            unavailable = set()
            owners = {}
            # 확장자를 뺀 뒤 casefold한 같은 기준으로 접두어 길이와 언어 위치를 잰다(ß → ss).
            for location in sorted(locations, key=lambda row: len(Path(row["path"]).stem.casefold()), reverse=True):
                path = Path(location["path"])
                if path.parent not in directories:
                    try:
                        with os.scandir(path.parent) as entries:
                            candidates = sorted((Path(entry.name).stem.casefold(), Path(entry.path)) for entry in entries
                                                if Path(entry.name).suffix.casefold() in EXTENSIONS
                                                and entry.is_file(follow_symlinks=False))
                        directories[path.parent] = candidates
                    except (FileNotFoundError, NotADirectoryError):
                        directories[path.parent] = []
                    except OSError as error:
                        unavailable.add(path.parent)
                        warnings.append((path.parent, f"{WARNING_PREFIX}{_read_error_message(error, folder=True)}"))
                        directories[path.parent] = []
                candidates = directories[path.parent]
                stem = path.stem.casefold()
                index = bisect_left(candidates, (stem,))
                for name, candidate in islice(candidates, index, None):
                    if not name.startswith(stem):
                        break
                    if not _extends(name, stem):
                        continue
                    remainder = name[len(stem):]
                    if owners.get(candidate, len(stem)) > len(stem):
                        continue
                    owners[candidate] = len(stem)
                    # 영상 읽기 실패가 계속되면 그 영상의 미완료 표지는 유지하되,
                    # 이미 읽은 정상 자막까지 매 검사마다 다시 파싱하지 않는다.
                    retry_location = (any(path.is_relative_to(root) for root in pending)
                                      and not any(path.is_relative_to(root) for root in deferred))
                    retry = retry_location or any(candidate.is_relative_to(root) for root in pending)
                    found[(location["video_id"], str(candidate))] = (candidate, _language(remainder),
                                                                    location["duration"], retry)
            for key, (path, language, duration, retry) in found.items():
                saved = previous.get(key)
                size = mtime = encoding = warning = None
                tracks = ()
                try:
                    info = path.stat()
                    size, mtime = info.st_size, info.st_mtime_ns
                    if not (reparse or retry) and saved and (saved["size"], saved["mtime_ns"]) == (size, mtime) and not saved["warning"]:
                        continue
                    text, encoding = _decode(path.read_bytes())
                    if "\x00" in text:
                        raise _ReadError("자막에 NUL 문자가 있습니다.")
                    is_smi = path.suffix.casefold() == ".smi"
                    detect_format = is_smi and not re.search(r"<sync\b", text, re.I)
                    if detect_format and re.search(r"^\s*\[(?:Script Info|Events)\]\s*$", text, re.I | re.M):
                        raise _ReadError("SMI가 아닌 ASS 형식입니다. ASS 자막은 지원하지 않습니다.")
                    timed_text = detect_format and any(_CUE.match(row) for row in text.splitlines())
                    tracks, skipped = (_sami(text, language, duration) if is_smi and not timed_text
                                       else _timed_text(text, language))
                    if not any(track.lines for track in tracks):
                        raise _ReadError("읽을 수 있는 자막 줄이 없습니다.")
                    if skipped:
                        warning = f"{WARNING_PREFIX}{skipped}개 블록을 건너뜀"
                    after = path.stat()
                    if (after.st_size, after.st_mtime_ns) != (size, mtime):
                        raise _ReadError("검사 중 자막 파일이 변경되었습니다. 다시 검사해 주세요.")
                except CancelledError:
                    raise
                except Exception as error:
                    if isinstance(error, OSError):
                        deferred.add(path)
                    warning = f"{WARNING_PREFIX}{_read_error_message(error)}"
                    tracks = ()
                if warning:
                    warnings.append((path, warning))
                kept_ids = defaultdict(deque)
                if saved:
                    file_id = saved["id"]
                    for row in db.execute("""SELECT s.language, s.language_class, l.start, l.end, l.text, l.id
                            FROM external_subtitle_lines l JOIN external_subtitles s ON s.id=l.subtitle_id
                            WHERE s.file_id=? ORDER BY l.id""", (file_id,)):
                        *line, line_id = row
                        kept_ids[tuple(line)].append(line_id)
                    db.execute("DELETE FROM external_subtitles WHERE file_id=?", (file_id,))
                    db.execute("UPDATE external_subtitle_files SET size=?, mtime_ns=?, encoding=?, warning=? WHERE id=?",
                               (size, mtime, encoding, warning, file_id))
                else:
                    file_id = db.execute("""INSERT INTO external_subtitle_files
                        (video_id, path, size, mtime_ns, encoding, warning) VALUES (?, ?, ?, ?, ?, ?)""",
                                         (*key, size, mtime, encoding, warning)).lastrowid
                for track in tracks:
                    track_id = db.execute("INSERT INTO external_subtitles(file_id, language, language_class) VALUES (?, ?, ?)",
                                          (file_id, track.language, track.language_class)).lastrowid
                    for line in track.lines:
                        same = kept_ids[track.language, track.language_class, line.start, line.end, line.text]
                        db.execute("INSERT INTO external_subtitle_lines(id, subtitle_id, start, end, text) VALUES (?, ?, ?, ?, ?)",
                                   (same.popleft() if same else self._line_ids.take(db), track_id, line.start, line.end, line.text))
                # File signature, warning, tracks and search rows commit together.
                # No write transaction spans reading/parsing the next file.
                db.commit()
            for key, row in previous.items():
                if key not in found and Path(row["path"]).parent not in unavailable:
                    db.execute("DELETE FROM external_subtitle_files WHERE id=?", (row["id"],))
                    db.commit()
        # 부분 검사/등록으로 전체 라이브러리의 세대 이전을 완료했다고 기록하지 않는다.
        # 중단 예외는 이 지점에 도달하지 않으며 다음 검사에서 재시도한다.
        if video_ids is None and (complete_scan or (not reparse and folders is not None)):
            deferred.update(unavailable)
            # 부분 검사는 완전히 포함한 미완료 범위만 정리한다. 전체 검사에서는
            # 더 이상 등록 위치/감시 폴더가 없는 오래된 경로도 자연스럽게 제거된다.
            remaining = {path for path in pending if not complete_scan
                         and not any(path.is_relative_to(root) for root in folders)}
            remaining.update(path for path in deferred if reparse or any(
                path.is_relative_to(root) or root.is_relative_to(path) for root in pending))
            # 먼저 미완료 범위를 저장한다. 두 쓰기 사이에 중단되면 이전 세대가 남아
            # 전체 재시도를 하므로, 못 읽은 범위를 완료한 것으로 잃지 않는다.
            self._settings.set(PENDING_REPARSE_KEY, sorted(map(str, remaining)))
            if reparse and complete_scan:
                self._settings.set(PARSER_GENERATION_KEY, PARSER_GENERATION)
        return tuple(warnings)

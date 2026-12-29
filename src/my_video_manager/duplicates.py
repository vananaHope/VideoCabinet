"""복사본 찾기와 중복 정리. 같은 영상(내용 지문)의 위치가 둘 이상인 복사본만 다룬다."""

from dataclasses import dataclass
import json
from pathlib import Path

from .external_subtitles import connects
from .viewing import ViewingStatus


@dataclass(frozen=True)
class DuplicateLocation:
    """복사본 하나. subtitles는 이 위치만 남아도 영상에 연결되는 외부 자막 파일이다."""
    path: Path
    size: int | None  # 검사 때 기록한 파일 용량. 기록이 없으면 None이다.
    subtitles: tuple[Path, ...] = ()


@dataclass(frozen=True)
class DuplicateGroup:
    """복사본이 있는 영상 하나와 그 위치 전부(경로순). keep은 처음에 남길 것으로 고른 위치다."""
    video_id: int
    title: str
    duration: float
    format: str
    thumbnail: Path
    width: int | None
    height: int | None
    locations: tuple[DuplicateLocation, ...]
    keep: Path
    tag_count: int
    highlight_count: int
    has_subtitles: bool
    has_translation: bool
    status: ViewingStatus

    @property
    def bitrate(self) -> float | None:
        """평균 비트레이트(bit/s). 용량을 아는 위치가 없거나 길이가 0이면 None이다."""
        size = max((location.size for location in self.locations if location.size is not None), default=None)
        return size * 8 / self.duration if size is not None and self.duration > 0 else None


def suggested_keep(locations) -> Path:
    """처음에 남길 위치: 연결된 외부 자막이 많은 곳, 경로가 짧은 곳, 경로 사전순."""
    return min(locations, key=lambda location: (-len(location.subtitles), len(str(location.path)),
                                                str(location.path))).path


# 제외하지 않은 영상 가운데 위치가 둘 이상인 것. 통계의 복사본 수(LibraryInventory)도 같은 기준이다.
_DUPLICATED = """SELECT l.video_id FROM locations l JOIN videos v ON v.id = l.video_id
    WHERE v.excluded = 0 GROUP BY l.video_id HAVING COUNT(*) > 1"""


class Duplicates:
    def __init__(self, connect, thumbnails: Path):
        self._connect, self._thumbnails = connect, thumbnails

    def count(self) -> int:
        with self._connect() as db:
            return db.execute(f"SELECT COUNT(*) FROM ({_DUPLICATED})").fetchone()[0]

    def groups(self, statuses, translated_video_ids) -> tuple[DuplicateGroup, ...]:
        """확보할 수 있는 용량이 큰 그룹부터. DB만 읽고 파일은 건드리지 않는다."""
        with self._connect() as db:
            db.execute("BEGIN")
            ids = json.dumps([row[0] for row in db.execute(_DUPLICATED)])
            chosen = "IN (SELECT value FROM json_each(?))"
            videos = db.execute(f"""SELECT id, title, duration, format, thumbnail, width, height
                FROM videos WHERE id {chosen}""", (ids,)).fetchall()
            locations = _by_video(db.execute(
                f"SELECT video_id, path, size FROM locations WHERE video_id {chosen} ORDER BY path", (ids,)))
            subtitles = _by_video(db.execute(
                f"SELECT video_id, path FROM external_subtitle_files WHERE video_id {chosen} ORDER BY path", (ids,)))
            tags, highlights, transcripts = (dict(db.execute(
                f"SELECT video_id, COUNT(*) FROM {table} WHERE video_id {chosen} GROUP BY video_id", (ids,)))
                for table in ("video_tags", "highlights", "transcripts"))
            translated = translated_video_ids(transcripts, connection=db)
        groups = []
        for row in videos:
            video_id = row["id"]
            sidecars = [Path(path) for path, in subtitles.get(video_id, ())]
            copies = tuple(DuplicateLocation(path, size, tuple(file for file in sidecars if connects(path, file)))
                           for path, size in ((Path(path), size) for path, size in locations[video_id]))
            groups.append(DuplicateGroup(
                video_id, row["title"], row["duration"], row["format"], self._thumbnails / Path(row["thumbnail"]).name,
                row["width"], row["height"], copies, suggested_keep(copies), tags.get(video_id, 0),
                highlights.get(video_id, 0), video_id in transcripts, video_id in translated,
                statuses.get(video_id, ViewingStatus())))
        return tuple(sorted(groups, key=lambda group: (-_reclaimable(group), group.title, group.video_id)))


def _by_video(rows) -> dict[int, list[tuple]]:
    result = {}
    for video_id, *values in rows:
        result.setdefault(video_id, []).append(tuple(values))
    return result


def _reclaimable(group: DuplicateGroup) -> int:
    return sum(location.size or 0 for location in group.locations if location.path != group.keep)

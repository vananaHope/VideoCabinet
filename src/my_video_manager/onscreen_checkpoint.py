"""화면 자막 읽기의 체크포인트: 영역마다 여기까지 읽은 장별 글자를 라이브러리 DB에 남겨 멈춘 자리부터 이어 읽는다.

합친 줄이 아니라 장별 글자를 남긴다. 줄 합치기(merge_samples)는 앞뒤 장을 함께 보므로, 이어 읽은 뒤 전체 장을 한 번에
합쳐야 중단 없이 읽은 결과와 같다. 마지막으로 OCR한 그림도 남겨, 이어 읽는 첫 장부터 같은 그림 판정이 그대로 이어진다.
정식 화면 자막 표에는 쓰지 않는다. 그 일과 체크포인트 삭제는 OnScreenSubtitles가 한 트랜잭션에서 한다.
"""

from dataclasses import astuple, dataclass, field, fields
from itertools import groupby
import logging
import sqlite3
import zlib

from .subtitle_queue_kind import ONSCREEN_SUBTITLE


logger = logging.getLogger(__name__)


def migrate_onscreen_checkpoints(db) -> None:
    """v19: 화면 자막 읽기의 체크포인트. 영역마다 하나이고, 장별 글자는 같은 글자가 이어진 장끼리 한 행이다.
    기존 라이브러리에는 체크포인트가 없어 대기 중이던 읽기는 처음부터 읽는다."""
    db.execute("""CREATE TABLE onscreen_subtitle_checkpoints (
        region_id INTEGER PRIMARY KEY REFERENCES onscreen_subtitle_regions(id) ON DELETE CASCADE,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL,
        x REAL NOT NULL, y REAL NOT NULL, width REAL NOT NULL, height REAL NOT NULL,
        language TEXT NOT NULL,
        engine TEXT NOT NULL,
        whole INTEGER NOT NULL, start REAL NOT NULL, end REAL NOT NULL,
        completed_until REAL NOT NULL,
        completed INTEGER NOT NULL,
        image_width INTEGER, image_height INTEGER, image BLOB)""")
    db.execute("CREATE INDEX onscreen_subtitle_checkpoints_video ON onscreen_subtitle_checkpoints(video_id)")
    db.execute("""CREATE TABLE onscreen_subtitle_checkpoint_samples (
        region_id INTEGER NOT NULL REFERENCES onscreen_subtitle_checkpoints(region_id) ON DELETE CASCADE,
        first INTEGER NOT NULL,
        count INTEGER NOT NULL,
        text TEXT NOT NULL,
        PRIMARY KEY(region_id, first))""")


@dataclass(frozen=True)
class ReadingConditions:
    """무엇을 어떻게 읽는지. 하나라도 다르면 이전 체크포인트를 이어 쓰지 않는다."""
    fingerprint: str
    x: float
    y: float
    width: float
    height: float
    language: str
    engine: str
    whole: bool
    start: float
    end: float


@dataclass
class RegionReading:
    """영역 하나의 읽기. texts는 start부터 일정한 간격으로 읽은 장마다의 글자다."""
    region_id: int
    video_id: int
    conditions: ReadingConditions
    texts: list[str] = field(default_factory=list)
    image: tuple[int, int, bytes] | None = None  # 마지막으로 OCR한 그림(가로, 세로, 화소)
    completed: bool = False
    saved: int = 0  # 체크포인트에 든 장 수


_CONDITIONS = tuple(item.name for item in fields(ReadingConditions))


class OnScreenCheckpoints:
    def __init__(self, connect):
        self._connect = connect

    def resume(self, region_id: int, video_id: int, conditions: ReadingConditions) -> RegionReading:
        """조건이 모두 같은 체크포인트가 있으면 거기까지 읽은 상태, 없으면 처음 상태.
        조건이 다른 것은 쓰지 않으며, 새로 읽은 첫 체크포인트(save)가 대신한다."""
        reading = RegionReading(region_id, video_id, conditions)
        with self._connect() as db:
            db.execute("BEGIN")  # 머리와 장별 글자를 같은 읽기 스냅샷에서 읽는다.
            row = db.execute("SELECT * FROM onscreen_subtitle_checkpoints WHERE region_id = ?", (region_id,)).fetchone()
            if row is None or tuple(row[name] for name in _CONDITIONS) != astuple(conditions):
                return reading
            for sample in db.execute("SELECT count, text FROM onscreen_subtitle_checkpoint_samples "
                                     "WHERE region_id = ? ORDER BY first", (region_id,)):
                reading.texts += [sample["text"]] * sample["count"]
        if row["image"] is not None:
            reading.image = row["image_width"], row["image_height"], zlib.decompress(row["image"])
        reading.completed, reading.saved = bool(row["completed"]), len(reading.texts)
        return reading

    def save(self, queue_id: int, reading: RegionReading, completed_until: float) -> None:
        """지난번 뒤에 읽은 장을 더한다. 그사이 요청이 바뀌었거나 영역이 지워졌으면 아무것도 쓰지 않는다.

        체크포인트는 다시 읽는 시간을 줄일 뿐이라, DB가 바쁘거나 쓰지 못해도 읽기를 멈추지 않는다. 못 남긴 장은 다음에
        함께 남긴다.
        """
        image = (None, None, None) if reading.image is None else (
            *reading.image[:2], zlib.compress(reading.image[2], 1))
        rows, first = [], reading.saved
        for text, group in groupby(reading.texts[reading.saved:]):
            count = sum(1 for _ in group)
            rows.append((reading.region_id, first, count, text))
            first += count
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM subtitle_queue q JOIN onscreen_subtitle_regions r "
                                  "ON r.video_id = q.video_id WHERE q.id = ? AND q.kind = ? AND r.id = ?",
                                  (queue_id, ONSCREEN_SUBTITLE, reading.region_id)).fetchone():
                    return
                if not reading.saved:  # 조건이 달라 쓰지 않은 이전 체크포인트를 버린다.
                    db.execute("DELETE FROM onscreen_subtitle_checkpoints WHERE region_id = ?", (reading.region_id,))
                db.execute(
                    f"INSERT INTO onscreen_subtitle_checkpoints(region_id, video_id, {', '.join(_CONDITIONS)}, "
                    "completed_until, completed, image_width, image_height, image) "
                    f"VALUES ({', '.join('?' * (len(_CONDITIONS) + 7))}) "
                    "ON CONFLICT(region_id) DO UPDATE SET completed_until = excluded.completed_until, "
                    "completed = excluded.completed, image_width = excluded.image_width, "
                    "image_height = excluded.image_height, image = excluded.image",
                    (reading.region_id, reading.video_id, *astuple(reading.conditions), completed_until,
                     reading.completed, *image))
                db.executemany("INSERT INTO onscreen_subtitle_checkpoint_samples VALUES (?, ?, ?, ?)", rows)
        except sqlite3.OperationalError:
            logger.warning("화면 자막 읽기의 체크포인트를 남기지 못했습니다.", exc_info=True)
            return
        reading.saved = len(reading.texts)


def delete_checkpoints(db, video_id: int) -> None:
    db.execute("DELETE FROM onscreen_subtitle_checkpoints WHERE video_id = ?", (video_id,))

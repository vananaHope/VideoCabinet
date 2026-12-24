"""화면 자막 읽기의 체크포인트: 영역마다 여기까지 읽은 장별 글자를 라이브러리 DB에 남겨 멈춘 자리부터 이어 읽는다.

합친 줄이 아니라 장별 글자를 남긴다. 줄 합치기(merge_samples)는 앞뒤 장을 함께 보므로, 이어 읽은 뒤 전체 장을 한 번에
합쳐야 중단 없이 읽은 결과와 같다. 마지막으로 OCR한 그림도 남겨, 이어 읽는 첫 장부터 같은 그림 판정이 그대로 이어진다.
정식 화면 자막 표에는 쓰지 않는다. 그 일과 체크포인트 삭제는 OnScreenSubtitles가 한 트랜잭션에서 한다.
"""

from dataclasses import astuple, dataclass, field, fields
from itertools import groupby
import logging
import sqlite3
from typing import Sequence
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

    def resume(self, region_id: int, video_id: int, conditions: ReadingConditions, *,
               queue_id: int | None = None) -> RegionReading:
        """조건이 모두 같고 연속적인 체크포인트가 있으면 거기까지 읽은 상태, 없으면 처음 상태.
        queue_id를 주면 조건이 다르거나 깨진 체크포인트를 바로 지운다."""
        return self.resume_all(queue_id, video_id, ((region_id, conditions),))[0]

    def resume_all(self, queue_id: int | None, video_id: int,
                   targets: Sequence[tuple[int, ReadingConditions]]) -> tuple[RegionReading, ...]:
        """한 번의 읽기 스냅샷에서 이번 대상 영역 전체의 체크포인트를 대조한다.

        조건이 다르거나 장별 글자 연속성이 어긋난 체크포인트는 빈 상태로 돌려주고 폐기 목록에 모아,
        폐기할 것이 있을 때만 쓰기 잠금을 열어 지운다.
        """
        targets = tuple(targets)
        if not targets:
            return ()
        readings, stale = [], []
        with self._connect() as db:
            db.execute("BEGIN")  # 머리와 장별 글자를 같은 읽기 스냅샷에서 읽는다.
            for region_id, conditions in targets:
                reading = RegionReading(region_id, video_id, conditions)
                row = db.execute("SELECT * FROM onscreen_subtitle_checkpoints WHERE region_id = ?",
                                 (region_id,)).fetchone()
                if row is None:
                    readings.append(reading)
                    continue
                if tuple(row[name] for name in _CONDITIONS) != astuple(conditions):
                    stale.append(region_id)
                    readings.append(reading)
                    continue
                texts, contiguous = [], True
                for sample in db.execute("SELECT first, count, text FROM onscreen_subtitle_checkpoint_samples "
                                         "WHERE region_id = ? ORDER BY first", (region_id,)):
                    if sample["first"] != len(texts) or sample["count"] <= 0:
                        contiguous = False
                        break
                    texts += [sample["text"]] * sample["count"]
                completed = bool(row["completed"])
                if not contiguous or (not texts and not completed):
                    stale.append(region_id)
                    readings.append(reading)
                    continue
                if row["image"] is not None:
                    try:
                        reading.image = row["image_width"], row["image_height"], zlib.decompress(row["image"])
                    except zlib.error:
                        stale.append(region_id)
                        readings.append(reading)
                        continue
                reading.texts = texts
                reading.completed, reading.saved = completed, len(texts)
                readings.append(reading)
        if stale and queue_id is not None:
            self._discard(queue_id, stale)
        return tuple(readings)

    def _discard(self, queue_id: int, region_ids: Sequence[int]) -> None:
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM subtitle_queue WHERE id = ? AND kind = ?",
                                  (queue_id, ONSCREEN_SUBTITLE)).fetchone():
                    return
                for region_id in region_ids:
                    delete_region_checkpoint(db, region_id)
        except sqlite3.OperationalError:
            logger.warning("조건이 맞지 않는 화면 자막 체크포인트를 지우지 못했습니다.", exc_info=True)

    def save(self, queue_id: int, reading: RegionReading, completed_until: float) -> None:
        """지난번 뒤에 읽은 장을 더한다. 그사이 요청이 바뀌었거나 영역·머리 행이 지워졌으면 아무것도 쓰지 않는다.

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
                    delete_region_checkpoint(db, reading.region_id)
                    db.execute(
                        f"INSERT INTO onscreen_subtitle_checkpoints(region_id, video_id, {', '.join(_CONDITIONS)}, "
                        "completed_until, completed, image_width, image_height, image) "
                        f"VALUES ({', '.join('?' * (len(_CONDITIONS) + 7))})",
                        (reading.region_id, reading.video_id, *astuple(reading.conditions), completed_until,
                         reading.completed, *image))
                else:
                    changed = db.execute(
                        "UPDATE onscreen_subtitle_checkpoints SET completed_until = ?, completed = ?, "
                        "image_width = ?, image_height = ?, image = ? WHERE region_id = ?",
                        (completed_until, reading.completed, *image, reading.region_id)).rowcount
                    if changed != 1:
                        return
                db.executemany("INSERT INTO onscreen_subtitle_checkpoint_samples VALUES (?, ?, ?, ?)", rows)
        except sqlite3.OperationalError:
            logger.warning("화면 자막 읽기의 체크포인트를 남기지 못했습니다.", exc_info=True)
            return
        reading.saved = len(reading.texts)


def delete_region_checkpoint(db, region_id: int) -> None:
    db.execute("DELETE FROM onscreen_subtitle_checkpoints WHERE region_id = ?", (region_id,))


def delete_checkpoints(db, video_id: int) -> None:
    db.execute("DELETE FROM onscreen_subtitle_checkpoints WHERE video_id = ?", (video_id,))

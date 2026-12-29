"""유사 중복: 지문은 다르지만 화면과 길이가 거의 같은 영상을 그룹으로 찾고, 다른 영상이라고 한 쌍은 다시 내지 않는다."""
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
import json
from pathlib import Path

from .duplicates import ComparedVideo, FileLocation, read_compared

NEAR_DUPLICATE_MIN_SCORE = 0.94
NEAR_DUPLICATE_MIN_DURATION = 10.0
NEAR_DUPLICATE_MAX_SECONDS_APART = 5.0
NEAR_DUPLICATE_MAX_RATIO_APART = 0.03
# float32 요약의 곱과 길이의 뺄셈이 반올림으로 기준에 못 미치는 만큼.
_ROUNDING = 1e-6
_BLOCK = 256


def migrate_dismissed_pairs(db) -> None:
    db.execute("""CREATE TABLE dismissed_duplicate_pairs (
        fp_a TEXT NOT NULL, fp_b TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (fp_a, fp_b))""")


@dataclass(frozen=True)
class NearDuplicateGroup:
    """videos는 원본으로 추천하는 순서다."""
    videos: tuple[ComparedVideo, ...]

    @property
    def suggested(self) -> int:
        return self.videos[0].video_id

    @property
    def reclaimable(self) -> int:
        return sum(location.size or 0 for video in self.videos[1:] for location in video.locations)


@dataclass(frozen=True)
class NearDuplicates:
    """compared는 비교한 영상 수, unindexed는 장면 요약이 없어 비교하지 못한 영상 수다."""
    groups: tuple[NearDuplicateGroup, ...]
    compared: int
    unindexed: int


class NearDuplicateFinder:
    def __init__(self, connect, thumbnails: Path, summaries: Callable):
        self._connect, self._thumbnails, self._summaries = connect, thumbnails, summaries

    def find(self, statuses, translated_video_ids, cancelled: Callable[[], bool]) -> NearDuplicates | None:
        with self._connect() as db:
            videos = {fingerprint: (video_id, duration) for fingerprint, video_id, duration in db.execute(
                """SELECT fingerprint, id, duration FROM videos v WHERE excluded = 0 AND duration >= ?
                    AND EXISTS (SELECT 1 FROM locations WHERE video_id = v.id)""", (NEAR_DUPLICATE_MIN_DURATION,))}
        summaries = self._summaries(videos, cancelled=cancelled)
        found = find_near_duplicates({fingerprint: duration for fingerprint, (_, duration) in videos.items()},
                                     summaries, cancelled=cancelled)
        if cancelled():
            return None
        members = [[videos[fingerprint][0] for fingerprint in group] for group in found]
        with self._connect() as db:
            db.execute("BEGIN")
            ids = json.dumps([video_id for group in members for video_id in group])
            locations = defaultdict(list)
            for video_id, path, size in db.execute("""SELECT video_id, path, size FROM locations
                    WHERE video_id IN (SELECT value FROM json_each(?)) ORDER BY path""", (ids,)):
                locations[video_id].append(FileLocation(Path(path), size))
            compared = {video["video_id"]: ComparedVideo(**video, locations=tuple(locations[video["video_id"]]))
                        for video in read_compared(db, ids, self._thumbnails, statuses, translated_video_ids)}
        groups = (NearDuplicateGroup(tuple(sorted((compared[video_id] for video_id in group), key=_original_order)))
                  for group in members)
        return NearDuplicates(tuple(sorted(groups, key=lambda group: (-group.reclaimable, group.suggested))),
                              len(summaries), len(videos) - len(summaries))


def _original_order(video: ComparedVideo):
    return (-(video.width or 0) * (video.height or 0), -(-1 if video.bitrate is None else video.bitrate),
            -(video.highlight_count + video.tag_count + video.has_subtitles), video.video_id)


def find_near_duplicates(durations: Mapping[str, float], summaries: Mapping[str, object],
                         dismissed: Collection[tuple[str, str]] = (), *,
                         cancelled: Callable[[], bool] = lambda: False) -> tuple[tuple[str, ...], ...]:
    """화면과 길이가 거의 같은 지문의 그룹. 한 그룹 안에는 직접 닮지 않고 다른 영상을 거쳐 이어진 지문도 있다.

    summaries는 (D,) float32 단위 벡터이고 durations에 모두 있어야 한다. 유사도는 블록끼리만 곱해 전체 행렬을 만들지 않는다.
    """
    import numpy as np
    order = sorted(summaries, key=lambda fingerprint: (durations[fingerprint], fingerprint))
    if len(order) < 2:
        return ()
    lengths = np.array([durations[fingerprint] for fingerprint in order])
    # 길이순이라, 짧은 쪽이 r일 때 길이 조건에 맞는 긴 쪽은 r 뒤로 이어지다 reach[r]에서 끝난다.
    shortest_match = lengths - np.minimum(NEAR_DUPLICATE_MAX_SECONDS_APART, lengths * NEAR_DUPLICATE_MAX_RATIO_APART)
    reach = np.searchsorted(shortest_match, lengths + _ROUNDING, side="right")
    labels = np.arange(len(order))
    for top in range(0, len(order), _BLOCK):
        bottom = min(top + _BLOCK, len(order))
        end = int(reach[bottom - 1])
        shorter = np.stack([summaries[fingerprint] for fingerprint in order[top:bottom]])
        for left in range(top, end, _BLOCK):
            if cancelled():
                return ()
            right = min(left + _BLOCK, end)
            longer = np.stack([summaries[fingerprint] for fingerprint in order[left:right]])
            near = shorter @ longer.T >= NEAR_DUPLICATE_MIN_SCORE - _ROUNDING
            columns = np.arange(left, right)
            near &= (columns > np.arange(top, bottom)[:, None]) & (columns < reach[top:bottom, None])
            rows, columns = np.nonzero(near)
            _join(labels, rows + top, columns + left)
    groups = defaultdict(list)
    for fingerprint, label in zip(order, labels.tolist()):
        groups[label].append(fingerprint)
    return tuple(tuple(group) for group in groups.values() if len(group) > 1)


def _join(labels, first, second) -> None:
    while True:
        apart = labels[first] != labels[second]
        if not apart.any():
            return
        first, second = first[apart], second[apart]
        kept, joined = sorted((labels[first[0]], labels[second[0]]))
        labels[labels == joined] = kept

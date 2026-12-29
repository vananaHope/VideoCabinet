from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import combinations
import json
from pathlib import Path
from sys import intern

from .duplicates import ComparedVideo, FileLocation, read_compared_fields

NEAR_DUPLICATE_MIN_SCORE = 0.94
NEAR_DUPLICATE_MIN_DURATION = 10.0
NEAR_DUPLICATE_MAX_SECONDS_APART = 5.0
NEAR_DUPLICATE_MAX_RATIO_APART = 0.03
_SCORE_ROUNDING = 1e-6
_SECONDS_ROUNDING = 1e-9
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
class DismissalRequest:
    """사용자가 다른 영상이라고 한 것. video_ids는 화면에서 본 그룹이고, apart가 있으면 그 영상과 나머지의 쌍만 무시한다."""
    video_ids: tuple[int, ...]
    apart: int | None = None

    def __post_init__(self):
        if len(self.video_ids) < 2:
            raise ValueError("무시하려면 영상이 둘 이상 있어야 합니다.")
        if len(set(self.video_ids)) != len(self.video_ids):
            raise ValueError("같은 영상을 두 번 골랐습니다.")
        if self.apart is not None and self.apart not in self.video_ids:
            raise ValueError("이 그룹에 없는 영상입니다.")

    @property
    def pairs(self) -> list[tuple[int, int]]:
        if self.apart is None:
            return list(combinations(self.video_ids, 2))
        return [(self.apart, video_id) for video_id in self.video_ids if video_id != self.apart]


@dataclass(frozen=True)
class DismissedVideo:
    id: int
    title: str
    excluded: bool
    missing: bool


@dataclass(frozen=True)
class Dismissal:
    """한 번에 무시한 영상. dismissed_at이 무시마다 다르므로 해제할 때 이름으로 쓴다."""
    dismissed_at: str
    videos: tuple[DismissedVideo, ...]


@dataclass(frozen=True)
class NearDuplicates:
    """compared는 비교한 영상 수, unindexed는 장면 요약이 없어 비교하지 못한 영상 수다. dismissals는 최근 것이 앞이다."""
    groups: tuple[NearDuplicateGroup, ...]
    compared: int
    unindexed: int
    dismissals: tuple[Dismissal, ...]


class NearDuplicateFinder:
    def __init__(self, connect, clock: Callable[[], datetime], thumbnails: Path, summaries: Callable):
        self._connect, self._clock, self._thumbnails, self._summaries = connect, clock, thumbnails, summaries

    def dismiss(self, request: DismissalRequest) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            fingerprints = dict(db.execute("SELECT id, fingerprint FROM videos WHERE id IN (SELECT value FROM json_each(?))",
                                           (json.dumps(request.video_ids),)).fetchall())
            if len(fingerprints) != len(request.video_ids):
                raise ValueError("라이브러리에 없는 영상이 있어 무시하지 않았습니다. 다시 찾은 목록에서 고르세요.")
            now = self._clock()
            while db.execute("SELECT 1 FROM dismissed_duplicate_pairs WHERE created_at = ?", (now.isoformat(),)).fetchone():
                now += timedelta(microseconds=1)
            db.executemany("INSERT OR IGNORE INTO dismissed_duplicate_pairs (fp_a, fp_b, created_at) VALUES (?, ?, ?)",
                           [(*sorted((fingerprints[a], fingerprints[b])), now.isoformat()) for a, b in request.pairs])

    def restore(self, dismissed_at: str) -> None:
        with self._connect() as db:
            if not db.execute("DELETE FROM dismissed_duplicate_pairs WHERE created_at = ?", (dismissed_at,)).rowcount:
                raise ValueError("이미 무시를 해제했습니다.")

    def find(self, statuses, translated_video_ids, cancelled: Callable[[], bool]) -> NearDuplicates | None:
        members, compared_count, unindexed, dismissals = self._search(cancelled)
        if cancelled():
            return None
        with self._connect() as db:
            db.execute("BEGIN")
            video_ids = [video_id for group in members for video_id in group]
            locations = defaultdict(list)
            for video_id, path, size in db.execute("""SELECT video_id, path, size FROM locations
                    WHERE video_id IN (SELECT value FROM json_each(?)) ORDER BY path""", (json.dumps(video_ids),)):
                locations[video_id].append(FileLocation(Path(path), size))
            compared = {video["video_id"]: ComparedVideo(**video, locations=tuple(locations[video["video_id"]]))
                        for video in read_compared_fields(db, video_ids, self._thumbnails, statuses, translated_video_ids)}
            shown = _shown_dismissals(db, dismissals)
        groups = (NearDuplicateGroup(tuple(sorted((compared[video_id] for video_id in group), key=_original_order)))
                  for group in members)
        return NearDuplicates(tuple(sorted(groups, key=lambda group: (-group.reclaimable, group.suggested))),
                              compared_count, unindexed, shown)

    def is_group(self, video_ids: Collection[int]) -> bool:
        """지금 찾아도 이 영상들만으로 한 그룹인지."""
        members, *_ = self._search(lambda: False)
        return set(video_ids) in map(set, members)

    def _search(self, cancelled: Callable[[], bool]) -> tuple[list[list[int]], int, int, dict[str, set[str]]]:
        with self._connect() as db:
            videos = {fingerprint: (video_id, duration) for fingerprint, video_id, duration in db.execute(
                """SELECT fingerprint, id, duration FROM videos v WHERE excluded = 0 AND duration >= ?
                    AND EXISTS (SELECT 1 FROM locations WHERE video_id = v.id)""", (NEAR_DUPLICATE_MIN_DURATION,))}
        summaries = self._summaries(videos, cancelled=cancelled)
        dismissed, dismissals = defaultdict(list), defaultdict(set)
        with self._connect() as db:
            for a, b, dismissed_at in db.execute("SELECT fp_a, fp_b, created_at FROM dismissed_duplicate_pairs"):
                a, b = intern(a), intern(b)
                dismissed[a].append(b)
                dismissed[b].append(a)
                dismissals[dismissed_at] |= {a, b}
        found = find_near_duplicates({fingerprint: duration for fingerprint, (_, duration) in videos.items()},
                                     summaries, dismissed, cancelled=cancelled)
        return ([[videos[fingerprint][0] for fingerprint in group] for group in found],
                len(summaries), len(videos) - len(summaries), dismissals)


def _shown_dismissals(db, dismissals: Mapping[str, set[str]]) -> tuple[Dismissal, ...]:
    known = {row["fingerprint"]: DismissedVideo(row["id"], row["title"], bool(row["excluded"]), bool(row["missing"]))
             for row in db.execute("""SELECT fingerprint, id, title, excluded,
                    NOT EXISTS (SELECT 1 FROM locations WHERE video_id = v.id) AS missing FROM videos v
                    WHERE fingerprint IN (SELECT fp_a FROM dismissed_duplicate_pairs
                                          UNION SELECT fp_b FROM dismissed_duplicate_pairs)""")}
    shown = ((dismissed_at, [known[fingerprint] for fingerprint in fingerprints if fingerprint in known])
             for dismissed_at, fingerprints in dismissals.items())
    return tuple(Dismissal(dismissed_at, tuple(sorted(videos, key=lambda video: (video.title, video.id))))
                 for dismissed_at, videos in sorted(shown, reverse=True, key=lambda item: item[0]) if videos)


def _original_order(video: ComparedVideo):
    return (-(video.width or 0) * (video.height or 0), -(-1 if video.bitrate is None else video.bitrate),
            -(video.highlight_count + video.tag_count + video.has_subtitles), video.video_id)


def find_near_duplicates(durations: Mapping[str, float], summaries: Mapping[str, object],
                         dismissed: Mapping[str, Sequence[str]], *,
                         cancelled: Callable[[], bool] = lambda: False) -> tuple[tuple[str, ...], ...]:
    """화면과 길이가 거의 같은 지문의 그룹. 한 그룹 안에는 직접 닮지 않고 다른 영상을 거쳐 이어진 지문도 있다.

    summaries는 (D,) float32 단위 벡터이고 durations에 모두 있어야 한다. dismissed는 지문마다 닮은 것으로 보지 않을
    지문이며, 한 쌍은 두 지문 모두에 있어야 한다.
    """
    import numpy as np
    order = sorted(summaries, key=lambda fingerprint: (durations[fingerprint], fingerprint))
    if len(order) < 2:
        return ()
    lengths = np.array([durations[fingerprint] for fingerprint in order])
    shortest_match = lengths - np.minimum(NEAR_DUPLICATE_MAX_SECONDS_APART, lengths * NEAR_DUPLICATE_MAX_RATIO_APART)
    length_match_end = np.searchsorted(shortest_match, lengths + _SECONDS_ROUNDING, side="right")
    has_dismissal = np.array([fingerprint in dismissed for fingerprint in order])
    labels = np.arange(len(order))
    for top in range(0, len(order), _BLOCK):
        bottom = min(top + _BLOCK, len(order))
        end = int(length_match_end[bottom - 1])
        shorter = np.stack([summaries[fingerprint] for fingerprint in order[top:bottom]])
        for left in range(top, end, _BLOCK):
            if cancelled():
                return ()
            right = min(left + _BLOCK, end)
            longer = np.stack([summaries[fingerprint] for fingerprint in order[left:right]])
            near = shorter @ longer.T >= NEAR_DUPLICATE_MIN_SCORE - _SCORE_ROUNDING
            columns = np.arange(left, right)
            near &= (columns > np.arange(top, bottom)[:, None]) & (columns < length_match_end[top:bottom, None])
            uncertain = near & has_dismissal[top:bottom, None] & has_dismissal[left:right]
            rows, columns = np.nonzero(near & ~uncertain)
            _join(labels, rows + top, columns + left)
            for row in np.flatnonzero(uncertain.any(axis=1)):
                first = top + row
                others = left + np.flatnonzero(uncertain[row])
                not_joined = others[labels[others] != labels[first]]
                apart = set(dismissed[order[first]])
                similar = [other for other in not_joined.tolist() if order[other] not in apart]
                _join(labels, np.full(len(similar), first), np.array(similar, dtype=np.intp))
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

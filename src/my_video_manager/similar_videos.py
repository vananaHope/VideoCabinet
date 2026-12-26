"""비슷한 영상 제안: 태그가 붙은 영상(예시)과 화면이 닮은, 아직 그 태그가 없는 영상을 고른다."""

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

SIMILAR_MIN_EXAMPLES = 2
SIMILAR_LIMIT = 20
# 임시 값. 관리자가 실제 라이브러리에서 측정한 뒤 정한다.
SIMILAR_MIN_SCORE = 0.85


@dataclass(frozen=True)
class SimilarVideo:
    video_id: int
    title: str
    duration: float
    thumbnail: Path
    missing: bool
    score: float


@dataclass(frozen=True)
class SimilarVideos:
    """examples: 장면 색인이 끝난 예시 수. indexed: 라이브러리(제외 뺌)에서 장면 색인이 끝난 영상 수이고 예시도 센다.

    candidates는 점수가 높은 순이다. examples가 SIMILAR_MIN_EXAMPLES보다 적으면 비어 있다.
    """
    tag_id: int
    examples: int
    indexed: int
    candidates: tuple[SimilarVideo, ...]


def similarity(first, second) -> float:
    """요약 행렬 둘(행마다 단위 벡터)의 닮음. 서로 가장 닮은 구간끼리의 코사인을 양쪽에서 평균 낸다."""
    scores = first @ second.T
    return float((scores.max(axis=1).mean() + scores.max(axis=0).mean()) / 2)


def rank_similar(examples: Iterable, candidates: Iterable[tuple[int, object]]) -> list[tuple[int, float]]:
    """(영상 ID, 점수) 목록. 점수는 예시별 닮음 가운데 높은 두 개의 평균이다. 예시는 하나 이상이어야 한다.

    SIMILAR_MIN_SCORE 이상만 점수 내림차순(같으면 영상 ID순)으로 SIMILAR_LIMIT개까지 둔다.
    """
    examples = list(examples)
    ranked = []
    for video_id, summary in candidates:
        best = sorted((similarity(summary, example) for example in examples), reverse=True)[:2]
        score = sum(best) / len(best)
        if score >= SIMILAR_MIN_SCORE:
            ranked.append((video_id, score))
    ranked.sort(key=lambda item: (-item[1], item[0]))
    return ranked[:SIMILAR_LIMIT]

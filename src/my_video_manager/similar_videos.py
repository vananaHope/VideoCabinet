"""비슷한 영상 제안: 태그가 붙은 영상(예시)과 화면이 닮은, 아직 그 태그가 없는 영상을 고른다."""

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

SIMILAR_MIN_EXAMPLES = 2
SIMILAR_LIMIT = 20
# 실제 장면 모델로 잰 근거는 ADR-0012에 있다. 모델이나 summarize_scenes를 바꾸면 다시 잰다.
SIMILAR_MIN_SCORE = 0.80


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


def rank_similar(examples: Iterable, candidates: Iterable[tuple[int, object]]) -> list[tuple[int, float]]:
    """(영상 ID, 점수) 목록. 점수는 요약 벡터 코사인 가운데 가장 닮은 예시 두 편의 평균이다. 예시는 하나 이상이어야 한다.

    SIMILAR_MIN_SCORE 이상만 점수 내림차순(같으면 영상 ID순)으로 SIMILAR_LIMIT개까지 둔다.
    """
    import numpy as np
    candidates = list(candidates)
    if not candidates:
        return []
    scores = np.stack([summary for _, summary in candidates]) @ np.stack(list(examples)).T
    scores = np.sort(scores, axis=1)[:, -2:].mean(axis=1)
    ranked = [(video_id, float(score)) for (video_id, _), score in zip(candidates, scores) if score >= SIMILAR_MIN_SCORE]
    ranked.sort(key=lambda item: (-item[1], item[0]))
    return ranked[:SIMILAR_LIMIT]

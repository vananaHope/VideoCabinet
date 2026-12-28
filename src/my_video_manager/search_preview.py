"""검색 미리보기의 재생 구간과, 미리보는 중에 만들 하이라이트 구간을 정한다."""

from __future__ import annotations

from dataclasses import dataclass

from .search import SUBTITLE_RESULT_SOURCES, SearchResult

PREVIEW_SECONDS = 5.0
LEAD_SECONDS = 1.0


@dataclass(frozen=True)
class SearchPreview:
    """검색 결과 하나를 미리 볼 계획. 재생 구간(start, end)과 하이라이트로 남길 구간은 모두 영상 안이다."""
    video_id: int
    start: float
    end: float
    highlight_start: float
    highlight_end: float


def slide_inside(start: float, length: float, duration: float) -> tuple[float, float]:
    """start에서 length초인 구간을 자르지 않고 영상 안으로 민다. 영상이 더 짧으면 영상 전체다."""
    start = max(0.0, min(start, duration - length))
    return start, min(start + length, duration)


def plan(result: SearchResult, *, duration: float, resume_point: float | None) -> SearchPreview:
    first = (resume_point or 0.0) if result.start is None else result.start - LEAD_SECONDS
    span = slide_inside(first, PREVIEW_SECONDS, duration)
    highlight = span
    if result.source in SUBTITLE_RESULT_SOURCES:
        start, end = max(0.0, result.start), min(result.end, duration)
        missing = max(0.0, PREVIEW_SECONDS - (end - start))
        highlight = slide_inside(start - missing / 2, max(PREVIEW_SECONDS, end - start), duration)
    return SearchPreview(result.video_id, *span, *highlight)

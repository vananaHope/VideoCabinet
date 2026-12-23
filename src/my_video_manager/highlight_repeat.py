"""구간 반복: 구간 하이라이트 하나를 끝날 때마다 처음부터 다시 본다.

대상은 켤 때 지금 위치가 든 구간 하이라이트이고, 든 구간이 없으면 가장 가까운 구간 하이라이트다(지점 하이라이트와 열린 구간은
대상이 아니다). 반복 구간은 켤 때의 (시작, 끝)으로 고정해, 반복 도중 하이라이트를 고치거나 지워도 다른 자리로 튀지 않는다.
`PlaybackHub` 리스너로 붙어 위치·탐색 보고로 구간 끝 도달과 구간 이탈을 판단한다(`SpanLoop`, 대사 반복과 같은 규칙). 탐색은 화면이 한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .highlights import Highlight, nearest_highlight
from .line_navigation import LineMove
from .span_loop import SpanLoop

NO_RANGES = "구간 하이라이트가 없습니다"
REPEAT_OFF = "구간 반복 꺼짐"


@dataclass(frozen=True)
class HighlightRepeat:
    """켜진 구간 반복. index는 켤 때 대상 구간의 번호(시작 순, 1부터), total은 그때 이 영상의 구간 하이라이트 수다."""
    highlight_id: int
    index: int
    total: int
    start: float
    end: float


class HighlightLoop:
    def __init__(self):
        self._loop = SpanLoop(REPEAT_OFF)
        self._reset()

    def _reset(self, position: float = 0.0):
        self._position = position
        self._repeat: HighlightRepeat | None = None
        self._loop.reset()

    @property
    def repeat(self) -> HighlightRepeat | None:
        return self._repeat if self._loop.active else None

    def stop(self) -> None:
        """구간 반복을 문구 없이 끈다. 대사 반복을 켤 때 쓴다."""
        self._loop.stop()

    def toggle(self, highlights: Iterable[Highlight]) -> LineMove:
        """켜져 있으면 끄고, 꺼져 있으면 대상 구간을 반복한다. 지금 위치가 구간 밖이면 구간 시작을 target으로 돌려준다."""
        if self.repeat is not None:
            self._loop.stop()
            return LineMove(None, REPEAT_OFF)
        ranges = sorted((h for h in highlights if h.end is not None), key=lambda h: (h.start, h.id))
        # 지금 위치가 든 구간이 여럿이면(붙은 구간·안에 든 구간) 가장 짧은 구간, 같으면 늦게 시작한 구간이다.
        # 든 구간이 없을 때만 가장 가까운 구간을 고른다(구간 끝 자리는 그 구간 밖이다).
        containing = [h for h in ranges if h.start <= self._position < h.end]
        target = (min(containing, key=lambda h: (h.end - h.start, -h.start, h.id)) if containing
                  else nearest_highlight(ranges, self._position))
        if target is None:
            return LineMove(None, NO_RANGES)
        index = ranges.index(target)
        self._repeat = HighlightRepeat(target.id, index + 1, len(ranges), target.start, target.end)
        self._loop.start(target.start, target.end)
        inside = target.start <= self._position < target.end
        return LineMove(None if inside else target.start, f"구간 반복 켜짐 {index + 1}/{len(ranges)}")

    def due(self, *, eof: bool = False) -> LineMove | None:
        """위치 보고를 모두 반영한 뒤 부른다. 구간 끝(또는 영상 끝)에 닿았으면 구간 시작을, 탐색으로 꺼졌으면 꺼짐 문구를 한 번 돌려준다."""
        taken = self._loop.take(eof=eof)
        return None if taken is None else LineMove(*taken)

    def playback_started(self, session, position):
        self._reset(position)

    def playback_position(self, session, position, seeked):
        self._position = position
        self._loop.report(position, seeked)

    def playback_ended(self, session, position):
        self._reset()

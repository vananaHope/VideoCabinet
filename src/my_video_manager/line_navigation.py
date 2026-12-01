"""대사 이동·대사 반복: 대사 줄 만들기, 이전·다음 목표, 반복 구간과 돌아갈 시각.

대사 줄은 받아쓰기 자막 줄이고, 하나도 없으면 화면 자막 줄이다. 명령마다 지금 저장된 줄을 다시 읽는다.
반복 대상은 켤 때의 (시작, 끝)으로 고정해, 반복 도중 줄이 바뀌어도 다른 자리로 튀지 않는다.
`PlaybackHub` 리스너로 붙어 위치·탐색 보고로 반복 구간 끝 도달과 구간 이탈을 판단한다. 탐색은 화면이 한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

# 대사 앞뒤 여유(초). 받아쓰기 시각이 조금 어긋나도 첫 마디·끝 마디가 잘리지 않게 한다.
LEAD = 0.2
TAIL = 0.3
# 시작이 이만큼 안으로 같은 줄(여러 화면 자막 영역)은 한 대사로 묶는다.
SAME_START = 0.05
# 이전 대사: 지금 위치에서 이만큼 전보다 시작이 이른 마지막 대사(하이라이트 이동과 같은 규칙).
PREVIOUS_WINDOW = 1.0
# 엔진이 이동·반복 탐색의 목표 근처에 도착했다고 보는 거리. 이때는 목표 대사의 시작을 지금 위치로 본다.
ARRIVAL = 0.25
# 정확 탐색의 도착 오차. 반복 구간 경계에서 이만큼은 구간 안으로 본다.
SEEK_TOLERANCE = 0.05

NO_LINES = "대사가 없습니다"
FIRST_LINE = "첫 대사입니다"
LAST_LINE = "마지막 대사입니다"
REPEAT_OFF = "대사 반복 꺼짐"

Span = tuple[float, float]


@dataclass(frozen=True)
class LineMove:
    """명령·반복 확인의 결과. target이 있으면 화면이 그 시각으로 탐색하고, status는 재생 상태 표시 문구다."""
    target: float | None
    status: str | None


@dataclass(frozen=True)
class LineRepeat:
    """켜진 대사 반복. index는 켤 때(또는 이동할 때) 대상 대사의 번호(1부터), total은 그때 대사 수다."""
    index: int
    total: int
    start: float
    end: float


def dialogue_lines(transcript: Iterable[Span], onscreen: Iterable[Span]) -> tuple[Span, ...]:
    """대사 줄 (시작, 끝) 목록. 받아쓰기 줄이 하나도 없으면 화면 자막 줄을 쓴다."""
    for spans in (transcript, onscreen):
        valid = sorted((float(start), float(end)) for start, end in spans if end > start)
        if not valid:
            continue
        grouped: list[Span] = []
        for start, end in valid:
            if grouped and start - grouped[-1][0] <= SAME_START:
                grouped[-1] = (grouped[-1][0], max(grouped[-1][1], end))
            else:
                grouped.append((start, end))
        return tuple(grouped)
    return ()


class LineNavigation:
    def __init__(self, transcript: Callable[[int], Iterable[Span]], onscreen: Callable[[int], Iterable[Span]],
                 duration: Callable[[int], float | None]):
        self._transcript, self._onscreen, self._duration = transcript, onscreen, duration
        self._reset(None, 0.0)

    def _reset(self, video_id, position):
        self._video_id = video_id
        self._position = position
        self.repeat: LineRepeat | None = None
        self._due = False
        self._notice: str | None = None
        # (탐색 목표, 그 대사의 시작). 엔진이 목표 근처에 있으면 그 대사 위에 있는 것으로 본다.
        self._anchor: Span | None = None

    def lines(self, video_id: int) -> tuple[Span, ...]:
        return dialogue_lines(self._transcript(video_id), self._onscreen(video_id))

    def has_lines(self, video_id: int) -> bool:
        return bool(self.lines(video_id))

    def _reference(self) -> float:
        position, anchor = self._position, self._anchor
        if anchor is not None and abs(position - anchor[0]) <= ARRIVAL:
            return max(position, anchor[1])
        return position

    def move(self, *, forward: bool) -> LineMove:
        lines = self._current_lines()
        if not lines:
            return LineMove(None, NO_LINES)
        reference = self._reference()
        if forward:
            index = next((i for i, (start, _) in enumerate(lines) if start > reference), None)
        else:
            index = next((i for i in reversed(range(len(lines)))
                          if lines[i][0] < reference - PREVIOUS_WINDOW), None)
        if index is None:
            return LineMove(None, LAST_LINE if forward else FIRST_LINE)
        target = max(0.0, lines[index][0] - LEAD)
        self._anchor = (target, lines[index][0])
        if self.repeat is not None:
            self._repeat_line(lines, index)
        number = f"{index + 1}/{len(lines)}"
        return LineMove(target, f"다음 대사 ▶ {number}" if forward else f"◀ 이전 대사 {number}")

    def toggle_repeat(self) -> LineMove:
        if self.repeat is not None:
            self.repeat = None
            self._due = False
            return LineMove(None, REPEAT_OFF)
        lines = self._current_lines()
        if not lines:
            return LineMove(None, NO_LINES)
        reference = self._reference()
        index = next((i for i in reversed(range(len(lines))) if lines[i][0] <= reference < lines[i][1]), None)
        if index is None:
            index = next((i for i in reversed(range(len(lines))) if lines[i][1] <= reference), 0)
        self._repeat_line(lines, index)
        # 이미 구간 끝을 지난 자리(대사 사이 빈 자리)에서 켜면 다음 확인에서 바로 그 대사 시작으로 돌아간다.
        self._due = self._position >= self.repeat.end
        return LineMove(None, f"대사 반복 켜짐 {index + 1}/{len(lines)}")

    def _current_lines(self):
        if self._video_id is None:
            raise ValueError("재생 중인 영상이 없습니다.")
        return self.lines(self._video_id)

    def _repeat_line(self, lines, index):
        start, end = lines[index]
        self._repeat_origin = start
        end += TAIL
        duration = self._duration(self._video_id)
        if duration:
            end = min(end, duration)
        self.repeat = LineRepeat(index + 1, len(lines), max(0.0, start - LEAD), end)
        self._due = False

    def due(self, *, eof: bool = False) -> LineMove | None:
        """위치 보고를 모두 반영한 뒤 부른다. 반복 구간 끝(또는 영상 끝)에 닿았으면 구간 시작을 돌려준다.

        탐색으로 반복 구간을 벗어나 반복이 꺼졌으면 탐색 없이 "대사 반복 꺼짐"을 한 번 돌려준다.
        """
        if self._notice is not None:
            notice, self._notice = self._notice, None
            return LineMove(None, notice)
        repeat = self.repeat
        if repeat is None or not (self._due or eof):
            return None
        self._due = False
        self._anchor = (repeat.start, self._repeat_origin)
        return LineMove(repeat.start, None)

    def playback_started(self, session, position):
        self._reset(session.video_id, position)

    def playback_position(self, session, position, seeked):
        self._position = position
        repeat = self.repeat
        if repeat is None:
            return
        if seeked:
            if not repeat.start - SEEK_TOLERANCE <= position <= repeat.end + SEEK_TOLERANCE:
                self.repeat = None
                self._notice = REPEAT_OFF
            self._due = False
        elif position >= repeat.end:
            self._due = True

    def playback_ended(self, session, position):
        self._reset(None, 0.0)

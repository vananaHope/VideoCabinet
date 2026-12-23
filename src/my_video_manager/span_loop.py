"""반복 구간 하나를 재생 위치 보고로 지킨다. 대사 반복과 구간 반복이 같이 쓴다.

구간 끝(또는 영상 끝)에 닿으면 다음 확인에서 구간 시작을 돌려준다. 탐색으로 구간 밖에 나가면 스스로 꺼지고 꺼짐 문구를
한 번 남긴다. 탐색은 화면이 한다.
"""

from __future__ import annotations

# 정확 탐색의 도착 오차. 반복 구간 경계에서 이만큼은 구간 안으로 본다.
SEEK_TOLERANCE = 0.05

Span = tuple[float, float]


class SpanLoop:
    def __init__(self, off_notice: str):
        self._off_notice = off_notice
        self.reset()

    def reset(self) -> None:
        """재생이 바뀔 때. 남은 꺼짐 문구도 버린다."""
        self.span: Span | None = None
        self._due = False
        self._notice: str | None = None

    @property
    def active(self) -> bool:
        return self.span is not None

    def start(self, start: float, end: float, *, due: bool = False) -> None:
        """(start, end)를 반복한다. due면 다음 확인에서 바로 시작으로 돌아간다(이미 끝을 지난 자리에서 켰을 때)."""
        self.span = (start, end)
        self._due = due

    def stop(self) -> None:
        self.span = None
        self._due = False

    def report(self, position: float, seeked: bool) -> None:
        if self.span is None:
            return
        start, end = self.span
        if seeked:
            if not start - SEEK_TOLERANCE <= position <= end + SEEK_TOLERANCE:
                self.stop()
                self._notice = self._off_notice
            self._due = False
        elif position >= end:
            self._due = True

    def take(self, *, eof: bool = False) -> tuple[float | None, str | None] | None:
        """위치 보고를 모두 반영한 뒤 부른다. (돌아갈 시각, None) 또는 탐색으로 꺼졌을 때 (None, 꺼짐 문구)를 한 번 돌려준다."""
        if self._notice is not None:
            notice, self._notice = self._notice, None
            return None, notice
        if self.span is None or not (self._due or eof):
            return None
        self._due = False
        return self.span[0], None

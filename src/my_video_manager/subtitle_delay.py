"""자막 시간 맞추기: 영상마다 기억하는 자막 지연(초). Qt·mpv에 의존하지 않는다.

값은 mpv의 sub-delay와 같은 뜻이다. 양수면 자막이 늦게, 음수면 빠르게 나온다.
라이브러리 DB에 있어 백업·복원에 따라가고, 영상 id는 파일 내용으로 정해지므로 이름을 바꾸거나 옮겨도 따라간다.
"""

from __future__ import annotations

from typing import Callable

# 키 한 번에 옮기는 폭(초). 기본 키 배치와 메뉴가 같은 값을 쓴다.
STEP = 0.1


def normalized_delay(seconds: float) -> float:
    """0.1초 단위 더하기의 부동소수 오차(0.30000000000000004)를 없앤다. -0.0은 0으로 둔다."""
    return round(float(seconds), 3) + 0.0


def delay_amount(seconds: float) -> str:
    """맞춘 양만(예: '0.3초 늦게'). 0이면 빈 문자열이다."""
    seconds = normalized_delay(seconds)
    return f"{abs(seconds):g}초 {'늦게' if seconds > 0 else '빠르게'}" if seconds else ""


def delay_label(seconds: float) -> str:
    """재생 상태 표시에 쓰는 지금 자막 시간(예: '자막 0.3초 늦게', '자막 시간 원래대로')."""
    amount = delay_amount(seconds)
    return f"자막 {amount}" if amount else "자막 시간 원래대로"


class SubtitleDelays:
    """영상별 자막 지연. 0이면 행을 지워 '맞춘 적 없음'과 같게 둔다."""

    def __init__(self, connect: Callable):
        self._connect = connect
        with connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS subtitle_delays (
                video_id INTEGER PRIMARY KEY REFERENCES videos(id), seconds REAL NOT NULL)""")

    def get(self, video_id: int) -> float:
        with self._connect() as db:
            row = db.execute("SELECT seconds FROM subtitle_delays WHERE video_id=?", (video_id,)).fetchone()
        return normalized_delay(row[0]) if row else 0.0

    def set(self, video_id: int, seconds: float) -> float:
        seconds = normalized_delay(seconds)
        with self._connect() as db:
            if seconds == 0:
                db.execute("DELETE FROM subtitle_delays WHERE video_id=?", (video_id,))
            else:
                db.execute("INSERT OR REPLACE INTO subtitle_delays VALUES (?, ?)", (video_id, seconds))
        return seconds

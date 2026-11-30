"""재생 소리: 앱이 들고 있는 음량·음소거·음량 평준화와 영상별 음성 트랙 기억. Qt·mpv에 의존하지 않는다.

영상마다 mpv 엔진을 새로 만들므로 소리 상태는 엔진이 아니라 여기 있다. 화면은 새 엔진을 만들 때마다 이 값을 넣는다.
음량과 음량 평준화는 설정에 남고, 음소거는 앱을 켜 둔 동안만 이어진다.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .settings import Settings

MIN_VOLUME, MAX_VOLUME = 0, 100
DEFAULT_VOLUME = 100
VOLUME_SETTING = "playback.volume"
NORMALIZATION_SETTING = "playback.loudness_normalization"


# 파일이 알려 주는 언어 코드(ISO 639)의 표시 이름. 목록에 없으면 코드 그대로 보인다.
LANGUAGE_NAMES = {
    **dict.fromkeys(("ja", "jpn"), "일본어"), **dict.fromkeys(("ko", "kor"), "한국어"),
    **dict.fromkeys(("en", "eng"), "영어"), **dict.fromkeys(("zh", "chi", "zho"), "중국어"),
    **dict.fromkeys(("fr", "fre", "fra"), "프랑스어"), **dict.fromkeys(("de", "ger", "deu"), "독일어"),
    **dict.fromkeys(("es", "spa"), "스페인어"), **dict.fromkeys(("it", "ita"), "이탈리아어"),
    **dict.fromkeys(("ru", "rus"), "러시아어"), **dict.fromkeys(("pt", "por"), "포르투갈어"),
}


def language_name(code: str | None) -> str | None:
    if not code or code.casefold() in ("und", "mis", "zxx"):
        return None
    return LANGUAGE_NAMES.get(code.casefold(), code)


@dataclass(frozen=True)
class AudioTrack:
    """영상 파일 안의 음성 트랙 하나. order는 파일 안 음성 트랙 가운데 몇 번째인지(1부터)다."""
    id: int
    order: int
    language: str | None = None
    title: str | None = None
    channels: str | None = None
    default: bool = False
    selected: bool = False

    @property
    def name(self) -> str:
        """재생 상태 표시에 쓰는 짧은 이름. 언어나 제목이 없으면 '트랙 N'이다."""
        return language_name(self.language) or self.title or f"트랙 {self.order}"

    @property
    def label(self) -> str:
        """음성 트랙 목록의 이름. 파일이 알려 주는 언어·제목·채널 구성을 모두 보인다."""
        parts = [part for part in (language_name(self.language), self.title) if part] or [f"트랙 {self.order}"]
        if self.channels:
            parts.append(self.channels)
        return " · ".join(parts)


@dataclass(frozen=True)
class AudioTrackChoice:
    """고른 음성 트랙. 트랙 번호가 아니라 순서·언어·제목으로 다시 찾는다."""
    order: int
    language: str | None = None
    title: str | None = None

    @classmethod
    def of(cls, track: AudioTrack) -> AudioTrackChoice:
        return cls(track.order, track.language, track.title)


def match_audio_track(tracks: Sequence[AudioTrack], choice: AudioTrackChoice | None, *,
                      same_file: bool) -> AudioTrack | None:
    """기억한 선택에 맞는 트랙. 없으면 None(파일 기본 트랙을 그대로 쓴다).

    같은 파일의 기록은 순서로 맞춘다. 시리즈의 다른 화에 쓸 때는 언어+제목, 언어, 순서 차례로 찾는다.
    """
    if choice is None:
        return None
    by_order = next((track for track in tracks if track.order == choice.order), None)
    if same_file:
        return by_order
    if choice.language:
        for same in (lambda t: t.language == choice.language and t.title == choice.title,
                     lambda t: t.language == choice.language):
            found = next((track for track in tracks if same(track)), None)
            if found is not None:
                return found
    return by_order


def next_audio_track(tracks: Sequence[AudioTrack]) -> AudioTrack | None:
    """지금 트랙 다음 트랙. 끝이면 처음으로 돌아간다. 트랙이 둘 미만이면 None."""
    if len(tracks) < 2:
        return None
    current = next((index for index, track in enumerate(tracks) if track.selected), -1)
    return tracks[(current + 1) % len(tracks)]


class PlaybackAudio:
    """음량(0~100%)·음소거·음량 평준화. 바뀌면 True를 돌려주어 화면이 재생 상태 표시를 고른다."""

    def __init__(self, settings: Settings):
        self._settings = settings
        stored = settings.get(VOLUME_SETTING, DEFAULT_VOLUME)
        self._volume = (max(MIN_VOLUME, min(MAX_VOLUME, int(stored)))
                        if isinstance(stored, (int, float)) and not isinstance(stored, bool) else DEFAULT_VOLUME)
        self._muted = False
        self._normalization = settings.get(NORMALIZATION_SETTING, False) is True

    @property
    def volume(self) -> int:
        return self._volume

    @property
    def muted(self) -> bool:
        return self._muted

    @property
    def loudness_normalization(self) -> bool:
        return self._normalization

    def set_volume(self, volume: float) -> bool:
        """음량을 정한다. 음소거 중이면 음소거가 풀린다(음량이 그대로여도 바뀐 것이다)."""
        volume = max(MIN_VOLUME, min(MAX_VOLUME, round(volume)))
        changed = volume != self._volume or self._muted
        self._muted = False
        if volume != self._volume:
            self._volume = volume
            self._settings.set(VOLUME_SETTING, volume)
        return changed

    def change_volume(self, amount: float) -> bool:
        return self.set_volume(self._volume + amount)

    def set_muted(self, muted: bool) -> bool:
        changed, self._muted = self._muted != muted, muted
        return changed

    def toggle_mute(self) -> bool:
        return self.set_muted(not self._muted)

    def set_loudness_normalization(self, enabled: bool) -> bool:
        if enabled == self._normalization:
            return False
        self._normalization = enabled
        self._settings.set(NORMALIZATION_SETTING, enabled)
        return True

    def status(self) -> str:
        """음량·음소거의 재생 상태 표시 문구."""
        return "🔇 음소거" if self._muted else f"🔊 {self._volume}%"


class AudioTrackMemory:
    """영상마다 고른 음성 트랙과 시리즈의 마지막 선택. 라이브러리 DB에 있어 백업·복원에 따라간다.

    영상 id는 파일 내용으로 정해지므로 이름을 바꾸거나 옮겨도 기록이 따라간다.
    시리즈 값은 화마다 복사하지 않고, 직접 고른 기록이 없는 화를 틀 때 맞춰 쓴다.
    시리즈가 지워지면 그 선택도 지워진다(지운 시리즈 id를 새 시리즈가 다시 써도 옛 선택이 따라가지 않는다).
    """

    def __init__(self, connect: Callable):
        self._connect = connect
        with connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS audio_track_choices (
                    video_id INTEGER PRIMARY KEY REFERENCES videos(id),
                    track_order INTEGER NOT NULL, language TEXT, title TEXT);
                CREATE TABLE IF NOT EXISTS series_audio_track_choices (
                    series_id INTEGER PRIMARY KEY REFERENCES series(id) ON DELETE CASCADE,
                    track_order INTEGER NOT NULL, language TEXT, title TEXT);
            """)

    def remember(self, video_id: int, choice: AudioTrackChoice, series_id: int | None = None) -> None:
        values = (choice.order, choice.language, choice.title)
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO audio_track_choices VALUES (?, ?, ?, ?)", (video_id, *values))
            if series_id is not None:
                db.execute("INSERT OR REPLACE INTO series_audio_track_choices VALUES (?, ?, ?, ?)",
                           (series_id, *values))

    def preference(self, video_id: int, series_id: int | None = None) -> tuple[AudioTrackChoice | None, bool]:
        """(쓸 선택, 같은 파일의 기록인지). 직접 고른 기록이 시리즈 선택보다 먼저다."""
        with self._connect() as db:
            row = db.execute("SELECT track_order, language, title FROM audio_track_choices WHERE video_id=?",
                             (video_id,)).fetchone()
            if row is not None:
                return AudioTrackChoice(*row), True
            if series_id is not None:
                row = db.execute("SELECT track_order, language, title FROM series_audio_track_choices "
                                 "WHERE series_id=?", (series_id,)).fetchone()
                if row is not None:
                    return AudioTrackChoice(*row), False
        return None, False

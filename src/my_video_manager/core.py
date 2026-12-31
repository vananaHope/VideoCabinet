"""UI/재생 엔진과 독립된 앱 코어의 공개 경계."""

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, tzinfo
from enum import Enum
import math
import logging
import os
from pathlib import Path
import sqlite3
from threading import Lock, RLock
from typing import Callable, Iterable, Iterator, Mapping

from .library import (Library, Location, MediaInfo, MediaReader, ScanIssue, ScanIssueKind, ScanResult, Video,
                      WatchedFolder)
from .database import ThreadConnections
from .managed_paths import plain_directory, write_text_atomically
from .settings import Settings
from .audio import AudioTrack, AudioTrackChoice, AudioTrackMemory, PlaybackAudio, match_audio_track
from .highlights import Highlight, Highlights
from .highlight_repeat import HighlightLoop, HighlightRepeat
from .key_bindings import KeyBinding, KeyBindings
from .recommendation import (
    RECOMMENDATION_PERIODS, RecommendationRow, RecommendationStore, select_recommendations)
from .playback import PlaybackHub
from .line_navigation import LineMove, LineNavigation, LineRepeat
from .reel import HighlightReel, ReelEntry, ReelPlayback, ReelSettings
from .segments import Segment, SegmentKind, SegmentSkip, Segments, SegmentState, SeriesSegmentImpact
from .revisit import Revisits
from .series import Series, SeriesStore, adjacent_video
from .search import SceneSearch, Search, SearchResponse, SearchResult
from .search_preview import SearchPreview, plan as plan_search_preview
from .tags import Tag, TagUsage, Tags
from .viewing import (Viewing, ViewingRecord, ViewingRecorder, ViewingSettings, ViewingSnapshot, ViewingStatus,
                      ViewingStore, viewing_status)
from .subtitles import Subtitles, Transcriber, Transcript, SubtitleQueueEntry, transcript_srt
from .translation import (Translator, Translations, Translation, TranslationQueueEntry, SubtitleSelection,
                          translation_skip_reason)
from .subtitle_queue_kind import ONSCREEN_SUBTITLE, TRANSCRIPTION, queue_task_key
from .onscreen_subtitles import (OcrEngine, OnScreenRegionChanged, OnScreenSubtitle, OnScreenSubtitleQueueEntry,
                                 OnScreenSubtitleRegion, OnScreenSubtitles, RegionEdit, RegionOrigin, RegionRect)
from .translation_models import API_PROVIDER, GEMMA_PROVIDER, provider
from .api_key_store import ApiKeyStore
from .api_translation import ApiTranslation
from .gemma_assets import GemmaAssets
from .gemma_translation import GemmaTranslation
from .llama_server import LlamaServer
from .cli_manager import SubscriptionClis
from .openai_compatible import ConnectionCheck
from .translation_source import ONSCREEN, TRANSCRIPT, TranslationSources
from .onscreen_translation import OnScreenTranslationSource
from .onscreen_series import OnScreenSeriesImpact, OnScreenSeriesRegions
from .onscreen_playback import OnScreenTranslationRegion
from .subtitle_queue import AutoSubtitleRules, QueueOrder, SubtitleQueue, SubtitleRetryResult, SubtitleRetrySkipped
from .review import Review, ReviewLine, ReviewPlayback, SubtitleExport
from .transcript_originals import OriginalTranscriptLine, originals as transcript_originals
from .library_details import LibraryDetails
from .statistics import StatisticsReader, VideoViewingStatistics, ViewingStatistics
from .statistics import StatisticsDashboard
from .external_subtitles import ExternalSubtitleFile, ExternalSubtitleFileSummary
from .resolution import ResolutionBackfill, ResolutionResult
from .library_views import build_index, default_options, normalize_options, upgrade_options
from .storage_cleanup import (StorageCleaner, StorageCleanupCategory, StorageCleanupResult,
                              StorageCleanupSummary, parse_categories)
from .thumbnails import ThumbnailBackfill
from .scene_index import (SCENE_ACCELERATION_DEFAULT, SCENE_ACCELERATION_KEY, SCENE_ACCELERATIONS, SceneEncoder, SceneIndex,
                          SceneIndexStatus, SceneSource, SceneSourceError, SceneVideo)
from .seek_preview import PreviewFrame, SeekPreviews
from .similar_videos import SIMILAR_MIN_EXAMPLES, SimilarVideo, SimilarVideos, SuggestionOffer, rank_similar
from .subtitle_delay import STEP as SUBTITLE_DELAY_STEP, SubtitleDelays
from .duplicates import CleanupRequest, CleanupResult, CodecReading, DuplicateGroup, Duplicates, Trash
from .near_duplicate_cleanup import (NearCleanupChoice, NearCleanupPreview, NearCleanupRequest, NearCleanupResult,
                                     NearDuplicateCleaner)
from .near_duplicates import DismissalRequest, NearDuplicateFinder, NearDuplicates
from .record_merge import MergedRecords
from .random_continuous_play import RandomContinuousPlay, RandomPlayScope, ScopeLabel


class CommandType(str, Enum):
    TOGGLE_PAUSE = "toggle_pause"
    SEEK = "seek"
    CHANGE_SPEED = "change_speed"
    POINT_HIGHLIGHT = "point_highlight"
    RANGE_HIGHLIGHT = "range_highlight"
    PREVIOUS_HIGHLIGHT = "previous_highlight"
    NEXT_HIGHLIGHT = "next_highlight"
    TOGGLE_SUBTITLES = "toggle_subtitles"
    PREVIOUS_VIDEO = "previous_video"
    NEXT_VIDEO = "next_video"
    TOGGLE_SUBTITLE_LANGUAGE = "toggle_subtitle_language"
    TOGGLE_REEL_REPEAT = "toggle_reel_repeat"
    TOGGLE_FULLSCREEN = "toggle_fullscreen"
    TOGGLE_HIGHLIGHT_LIST = "toggle_highlight_list"
    EMERGENCY_HIDE = "emergency_hide"
    RANDOM_PLAY = "random_play"
    # 재생 화면 🔀 단추와 같은 명령. 기본 키는 없고 키 배치에서 지정할 수 있다.
    TOGGLE_RANDOM_CONTINUOUS = "toggle_random_continuous"
    # 재생 화면 '화면 번역' 단추와 같은 명령. 받아쓰기 쪽 자막 켜기/끄기와 따로 켜고 끈다.
    TOGGLE_ONSCREEN_TRANSLATION = "toggle_onscreen_translation"
    # 음량은 앱이 가지고 새 엔진마다 넣는다. 양은 음량 %p 차이다.
    CHANGE_VOLUME = "change_volume"
    TOGGLE_MUTE = "toggle_mute"
    CYCLE_AUDIO_TRACK = "cycle_audio_track"
    # 기본 키는 없고 키 배치에서 지정할 수 있다.
    TOGGLE_LOUDNESS_NORMALIZATION = "toggle_loudness_normalization"
    # 재생 화면의 '오프닝 건너뛰기'·'엔딩 건너뛰기' 단추와 같은 명령. 구간 안에서만 동작한다.
    SKIP_SEGMENT = "skip_segment"
    # 재생 화면의 대사 이동·대사 반복 단추와 같은 명령. 대사 줄은 받아쓰기 자막, 없으면 화면 자막이다.
    PREVIOUS_LINE = "previous_line"
    NEXT_LINE = "next_line"
    TOGGLE_LINE_REPEAT = "toggle_line_repeat"
    # 자막 시간 맞추기. 양은 초이고 mpv sub-delay와 같은 뜻이다(양수면 자막이 늦게). 값은 영상마다 기억한다.
    CHANGE_SUBTITLE_DELAY = "change_subtitle_delay"
    # 재생 메뉴의 '구간 반복'과 같은 명령. 지금(없으면 가장 가까운) 구간 하이라이트를 끝날 때마다 처음부터 다시 본다.
    TOGGLE_HIGHLIGHT_REPEAT = "toggle_highlight_repeat"
    # 이 영상의 자막 시간을 원래대로(0초) 돌린다. 기본 키는 없고 키 배치와 자막 메뉴에서 쓴다.
    RESET_SUBTITLE_DELAY = "reset_subtitle_delay"


@dataclass(frozen=True)
class Command:
    kind: CommandType
    amount: float = 0


DEFAULT_KEY_BINDINGS = {
    "Enter": Command(CommandType.TOGGLE_PAUSE),
    "Left": Command(CommandType.SEEK, -5),
    "Right": Command(CommandType.SEEK, 5),
    ",": Command(CommandType.SEEK, -3),
    "Up": Command(CommandType.CHANGE_SPEED, 0.25),
    "Down": Command(CommandType.CHANGE_SPEED, -0.25),
    "Insert": Command(CommandType.POINT_HIGHLIGHT),
    "Delete": Command(CommandType.RANGE_HIGHLIGHT),
    "Home": Command(CommandType.PREVIOUS_HIGHLIGHT),
    "End": Command(CommandType.NEXT_HIGHLIGHT),
    "/": Command(CommandType.TOGGLE_SUBTITLES),
    "PgUp": Command(CommandType.PREVIOUS_VIDEO),
    "PgDn": Command(CommandType.NEXT_VIDEO),
    ".": Command(CommandType.TOGGLE_SUBTITLE_LANGUAGE),
    "]": Command(CommandType.TOGGLE_ONSCREEN_TRANSLATION),
    "\\": Command(CommandType.TOGGLE_REEL_REPEAT),
    ";": Command(CommandType.TOGGLE_HIGHLIGHT_LIST),
    "'": Command(CommandType.TOGGLE_FULLSCREEN),
    "9": Command(CommandType.CHANGE_VOLUME, -5),
    "0": Command(CommandType.CHANGE_VOLUME, 5),
    "M": Command(CommandType.TOGGLE_MUTE),
    "A": Command(CommandType.CYCLE_AUDIO_TRACK),
    "S": Command(CommandType.SKIP_SEGMENT),
    "Ctrl+Left": Command(CommandType.PREVIOUS_LINE),
    "Ctrl+Right": Command(CommandType.NEXT_LINE),
    "Ctrl+Down": Command(CommandType.TOGGLE_LINE_REPEAT),
    "Ctrl+Up": Command(CommandType.TOGGLE_HIGHLIGHT_REPEAT),
    "Z": Command(CommandType.CHANGE_SUBTITLE_DELAY, -SUBTITLE_DELAY_STEP),
    "X": Command(CommandType.CHANGE_SUBTITLE_DELAY, SUBTITLE_DELAY_STEP),
    "Ctrl+Shift+H": Command(CommandType.EMERGENCY_HIDE),
    "Ctrl+Shift+R": Command(CommandType.RANDOM_PLAY),
}

MIN_PLAYBACK_SPEED = 0.25
MAX_PLAYBACK_SPEED = 100
# 확인 창이 본 수를 넘기지 않은 호출(검사하지 않음). None은 '아직 화면 자막이 없음'이라 기본값으로 쓸 수 없다.
UNCHECKED = object()


def playback_speed(current: float, change: float) -> float:
    return max(MIN_PLAYBACK_SPEED, min(MAX_PLAYBACK_SPEED, current + change))


def default_data_directory() -> Path:
    return Path.home() / ".my-video-manager"


@dataclass(frozen=True)
class LibrarySnapshot:
    """한 번의 목록 갱신에서 공유하는 영상·시청·태그·시리즈 조회 결과."""
    videos: tuple[Video, ...]
    statuses: dict[int, ViewingStatus]
    tags: dict[int, tuple[Tag, ...]]
    series: tuple[Series, ...]
    video_statistics: dict[int, VideoViewingStatistics] = field(default_factory=dict)
    # 영상별로 묶은 시청 기록. 추천이 이 위에서 계산하며, 전체 기록 목록은 물을 때만 만든다(#496).
    viewings: ViewingSnapshot = field(default_factory=lambda: ViewingSnapshot.of(()))

    @property
    def viewing_records(self) -> tuple[ViewingRecord, ...]:
        return self.viewings.records()


# 무작위 재생의 직전 선택만 감싸는 잠금. 검사(scan)가 쥐는 AppCore._lock과 공유하지 않는다.
_RANDOM_HISTORY_LOCK = Lock()


def _expected(value):
    return None if value is UNCHECKED else value


def _remove_opencode_go_key(data_directory: Path) -> None:
    """이전 버전이 남긴 OpenCode Go 구독 키 파일을 지운다. 지우지 못해도 시작을 막지 않고 다음 시작에 다시 한다."""
    key = data_directory / "secrets" / "opencode-go.dpapi"
    try:
        if plain_directory(key.parent):
            key.unlink(missing_ok=True)
    except OSError as error:
        logging.getLogger(__name__).warning("쓰지 않는 구독 키 파일을 지우지 못했습니다: %s", error)


class AppCore:
    # 직전에 무작위로 고른 영상 ID. 앱을 다시 켜면 잊는다.
    _last_random_video_id: int | None = None

    def __init__(
        self,
        *,
        media: MediaReader,
        clock: Callable[[], datetime],
        database: Path | None = None,
        key_bindings: Mapping[str, Command] | None = None,
        viewing_settings: ViewingSettings | None = None,
        transcriber: Transcriber | None = None,
        translator: Translator | None = None,
        translation_batch_size: int | None = None,
        reel_settings: ReelSettings | None = None,
        update_installation=None,
        random_choice: Callable[[tuple[int, ...]], int] | None = None,
        ocr_engine: OcrEngine | None = None,
        scene_encoder: SceneEncoder | None = None,
        api_keys: ApiKeyStore | None = None,
        gemma_assets: GemmaAssets | None = None,
        llama_server: LlamaServer | None = None,
        trash: Trash | None = None,
    ):
        self.database = (Path(database) if database is not None else default_data_directory() / "library.sqlite3").resolve()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._thumbnails = self.database.parent / "thumbnails"
        self._thumbnails.mkdir(exist_ok=True)
        self._media = media
        self._clock = clock
        self._random_choice = random_choice
        self._random_continuous = RandomContinuousPlay()
        # 업데이트 확인의 설치 정보 어댑터. None이면 실행 중인 앱 버전과 런타임 지문을 읽는다.
        self.update_installation = update_installation
        self._installed_update = None
        self._lock = RLock()
        self._ops_lock = Lock()
        self._active_operation: str | None = None
        self._backup_active = 0
        new_database = not self.database.exists()
        self._connections = ThreadConnections(self.database)
        try:
            if new_database:
                self._connections.enable_wal()
            self.settings = Settings(self._connect)
            self._folder_watch = None
            self._keys = KeyBindings(self.settings, DEFAULT_KEY_BINDINGS, tuple(Command(kind) for kind in CommandType))
            if key_bindings is not None:
                self._keys.replace(key_bindings, persist=False)
            self._library = Library(self._connect, media, clock, self._thumbnails, self.settings,
                                    on_registered=lambda video_id: self._auto_subtitle_rules.apply(video_id))
            # 기존 DB는 이전(과 그 직전 자동 백업)이 끝난 뒤에 바꾼다. 이전에 실패한 DB는 건드리지 않은 채로 남는다.
            self._connections.enable_wal()
            _remove_opencode_go_key(self.database.parent)

            self.playback = PlaybackHub()
            self._series = SeriesStore(self._connect)
            # 음량·음소거·음량 평준화. 음소거는 이 코어(앱 실행) 동안만 이어진다.
            self.audio = PlaybackAudio(self.settings)
            self._audio_tracks = AudioTrackMemory(self._connect)
            self._subtitle_delays = SubtitleDelays(self._connect)
            self._highlights = Highlights(self._connect, on_created=lambda db, hid:
                                          self._recommendations.record_highlight_created(db, hid))
            self._recommendations = RecommendationStore(self._connect, clock, self.settings)
            self._tags = Tags(self._connect)
            self.playback.subscribe(self._highlights)
            self._highlight_commands = {
                CommandType.POINT_HIGHLIGHT: self._highlights.add_point,
                CommandType.RANGE_HIGHLIGHT: self._highlights.toggle_range,
                CommandType.PREVIOUS_HIGHLIGHT: lambda: self._highlights.adjacent(forward=False),
                CommandType.NEXT_HIGHLIGHT: lambda: self._highlights.adjacent(forward=True),
            }
            self._viewings = ViewingStore(self._connect, clock, viewing_settings or ViewingSettings())
            self._viewing_recorder = ViewingRecorder(self._start_viewing, self._viewings.report, self._viewings.end,
                                                     self._viewings.skip, self._viewings.unskip)
            self.playback.subscribe(self._viewing_recorder)
            self._translation_sources = TranslationSources()
            self._queue_order = QueueOrder(self._connect, sources=self._translation_sources)
            # Gemma 로컬 번역. 화면은 이 객체를 직접 쓴다. 받아쓰기가 도는 동안에는 GPU를 비운다.
            self.gemma = GemmaTranslation(self.settings, self._connect,
                                          gemma_assets or GemmaAssets(self.database.parent),
                                          llama_server or LlamaServer())
            self._subtitles = Subtitles(self._connect, clock, transcriber, self.playback_location, self._queue_order,
                                        reserve_gpu=self.gemma.gpu_reserved)
            self._review = Review(self._connect, clock, self._subtitles, self.playback_location, self._queue_order)
            self._subtitles.review = self._review
            # 영역 이미지는 같은 미디어 어댑터(ffmpeg)가, 글자 읽기는 주입한 OCR 엔진이 맡는다.
            self._onscreen = OnScreenSubtitles(self._connect, clock, media, ocr_engine, self.playback_location,
                                               self._queue_order)
            self._onscreen_translation = OnScreenTranslationSource(self._connect)
            self._onscreen_series = OnScreenSeriesRegions(self._connect, clock, self._onscreen,
                                                          self._onscreen_translation.reviewed_line_count)
            self._translation_sources.register(ONSCREEN, self._onscreen_translation.lines, queue_kind=ONSCREEN_SUBTITLE,
                                               protected_lines=self._onscreen_translation.protected_lines)
            from .translation_options import TranslationOptions
            self._api_translation = ApiTranslation(self.settings, self._connect,
                                                   api_keys or ApiKeyStore(self.database.parent))
            self._translation_options = TranslationOptions(self.settings, self._connect)
            self._translations = Translations(self._connect, clock, self._subtitles, self.settings, translator,
                                              batch_size=translation_batch_size, order=self._queue_order,
                                              protected_lines=self._review.protected_lines, options=self._translation_options,
                                              sources=self._translation_sources,
                                              translators={API_PROVIDER: self._api_translation,
                                                           GEMMA_PROVIDER: self.gemma})
            # 구독 CLI의 찾기·설치·로그인. 화면은 이 객체를 직접 쓴다.
            self.subscription_clis = SubscriptionClis(self.database.parent, self.settings, clock=clock,
                                                      queue_idle=self._translations.idle)
            self._onscreen.translations = self._translations
            self._translations.enqueue_onscreen()
            self._review.translations = self._translations
            self._auto_subtitle_rules = AutoSubtitleRules(self._connect, self)
            self._subtitle_queue = SubtitleQueue(self, self._queue_order)
            self._subtitle_selection = SubtitleSelection(self._translations)
            self.playback.subscribe(self._subtitle_selection)
            self._revisits = Revisits(self._connect, clock)
            self._reel = HighlightReel(self.playback, self.videos, self.all_highlights,
                                       self._revisits, reel_settings or ReelSettings())
            self.playback.subscribe(self._reel)
            self._segments = Segments(self._connect, self.playback)
            self.playback.subscribe(self._segments)
            self._line_navigation = LineNavigation(self._transcript_spans, self._onscreen_spans,
                                                   lambda video_id: self.video(video_id).duration)
            self.playback.subscribe(self._line_navigation)
            self._highlight_loop = HighlightLoop()
            self.playback.subscribe(self._highlight_loop)
            self._search = Search(self._connect)
            self._duplicates = Duplicates(self._connect, self._thumbnails, media, trash, self._is_playing,
                                          self._library.external_subtitles.refresh)
            self._resolution = ResolutionBackfill(self._connect, media)
            self._thumbnail_backfill = ThumbnailBackfill(self._connect, media, self._thumbnails, self.settings)
            # 진행 막대 미리보기: 재생이 시작되면(영상 전환·모아보기·무작위 이어 재생 모두) 그 영상의 장면을 뒤에서 만든다.
            self._seek_previews = SeekPreviews(media, self._seek_preview_source, self.database.parent / 'previews')
            self.playback.subscribe(self._seek_previews)
            # 장면 검색: 고른 영상만 뒤에서 색인하고, 재생하는 동안은 쉰다.
            injected = dict(encoder=scene_encoder, ready=lambda directory: True) if scene_encoder is not None else {}
            self._scenes = SceneIndex(self.database.parent, media, self._scene_source,
                                      lambda: self.playback.session is not None,
                                      known=self._scene_fingerprints, library=self._scene_library,
                                      acceleration=self.scene_index_acceleration, **injected)
            self._near_duplicates = NearDuplicateFinder(self._connect, clock, self._thumbnails, self._scenes.summaries)
            self._near_duplicate_cleaner = NearDuplicateCleaner(
                self._connect, self._duplicates, self._highlights, self._near_duplicates.is_group,
                self._settle_merged_queues)
            self.playback.subscribe(self._near_duplicate_cleaner)
            self._storage_cleanup = StorageCleaner(
                self._connect, self._thumbnails, self._scenes, self._seek_previews,
                self._thumbnail_backfill.lock, self.storage_cleanup_blocker)
        except BaseException:
            self._connections.close()
            raise

    def _seek_preview_source(self, video_id: int) -> tuple[Path, str, float]:
        video = self.video(video_id)
        return self.playback_location(video_id).path, video.fingerprint, video.duration

    def _scene_source(self, video_id: int) -> SceneSource:
        video = self.video(video_id)
        try:
            path, check = self._library.verified_location(video_id)
        except ValueError as error:
            raise SceneSourceError(str(error), title=video.title) from error
        return SceneSource(path, video.fingerprint, video.duration, video.title, check)

    def _scene_library(self) -> list[SceneVideo]:
        return [SceneVideo(video.id, video.fingerprint, video.title, video.missing) for video in self.videos()]

    def _scene_fingerprints(self) -> set[str]:
        return self._library.fingerprints()

    def prune_scene_index(self) -> int:
        """라이브러리에 없는 영상의 장면을 지운다. 파일 없음·제외 상태의 영상은 되돌릴 수 있으므로 지우지 않는다.

        색인 작업이 끝날 때마다 저절로 한다. 지운 영상 수를 돌려준다.
        """
        return self._scenes.prune()

    @property
    def scene_model_ready(self) -> bool:
        """장면 검색 모델을 내려받아 두었는지. 아니면 첫 색인 때 먼저 내려받는다."""
        return self._scenes.model_ready

    def request_scene_index(self, video_ids: Iterable[int]) -> None:
        """고른 영상의 장면 색인을 뒤에서 시작한다. 이미 끝난 영상은 건너뛰고, 멈췄던 영상은 이어서 한다."""
        self._scenes.request(video_ids)

    def stop_scene_index(self) -> None:
        self._scenes.stop()

    def scene_index_status(self) -> SceneIndexStatus:
        return self._scenes.status()

    def scene_index_acceleration(self) -> str:
        """장면 색인 가속. auto(GPU 우선, 실패 시 CPU) 또는 cpu(CPU만 사용). 저장된 값이 없거나 모르는 값이면 auto다."""
        value = self.settings.get(SCENE_ACCELERATION_KEY, SCENE_ACCELERATION_DEFAULT)
        return value if value in SCENE_ACCELERATIONS else SCENE_ACCELERATION_DEFAULT

    def set_scene_index_acceleration(self, value: str) -> None:
        """장면 색인 가속을 저장한다. 색인 중이면 다음 영상이나 다음에 이어 읽을 때부터 쓴다. 저장한 장면은 그대로 둔다."""
        if value not in SCENE_ACCELERATIONS:
            raise ValueError('장면 색인 가속은 자동이나 CPU만 사용 중에서 고르세요.')
        self.settings.set(SCENE_ACCELERATION_KEY, value)

    @property
    def scene_index_version(self) -> int:
        """새 장면이 저장될 때마다 바뀐다. 검색 화면이 장면 결과를 다시 찾을지 정한다."""
        return self._scenes.version

    @property
    def scene_index_finished_count(self) -> int:
        """앱을 켠 뒤 영상의 장면 색인을 끝낸 횟수. 저장소를 읽지 않아 화면 스레드에서 자주 불러도 된다."""
        return self._scenes.finished_count

    def scene_indexed_video_count(self) -> int:
        indexed = self._scenes.indexed()
        return sum(video.fingerprint in indexed for video in self.videos())

    @property
    def scene_search_ready(self) -> bool:
        return self._scenes.query_ready

    def prepare_scene_search(self) -> None:
        """검색어 모델(약 1.1GB)을 연다. 오래 걸리므로 화면 스레드가 아닌 곳에서 부른다."""
        self._scenes.prepare_query()

    def request_scene_search(self, query: str, *, refresh: bool = False) -> None:
        """검색어와 닮은 장면과 장면 검색 상태를 뒤에서 새로 만들게 하고 바로 돌아온다. 화면은 이것만 쓴다.

        가장 새 검색어만 찾는다. 같은 검색어의 결과가 지금 색인과 모델 준비 상태 그대로면 아무것도 하지 않으므로 주기적으로
        불러도 된다. refresh면 이 호출 뒤에 라이브러리(제목, 파일 없음, 제외)를 읽어 다시 찾는다.
        결과는 scene_search_state()로 읽는다.
        """
        self._scenes.search(query, refresh=refresh)

    def scene_search_state(self) -> SceneSearch:
        """마지막으로 끝난 장면 찾기의 결과와 상태. DB·디스크를 건드리지 않는다. start는 장면 시각이다."""
        state = self._scenes.search_state()
        results = tuple(SearchResult(match.video_id, match.title, 'scene', '', start=match.seconds,
                                     missing=match.missing, score=match.score) for match in state.matches)
        return SceneSearch(state.query, results, state.truncated, state.searching, state.opening, state.error,
                           state.indexed, state.model_ready)

    def scene_search(self, query: str) -> tuple[SearchResult, ...]:
        """검색어와 닮은 장면을 부른 스레드에서 찾는다(화면 밖 용도). 검색어 모델이 아직 열리지 않았으면 빈 결과다."""
        if not self._scenes.query_ready:
            return ()
        videos = {video.id: video for video in self.videos()}
        matches = self._scenes.find(query, ((video.id, video.fingerprint) for video in videos.values()))
        return tuple(SearchResult(match.video_id, videos[match.video_id].title, 'scene', '', start=match.seconds,
                                  missing=videos[match.video_id].missing, score=match.score) for match in matches)

    def seek_preview(self, video_id: int, seconds: float) -> PreviewFrame | None:
        """진행 막대 미리보기: 이 영상의 이 시각에 가장 가까운 준비된 장면. 아직 없거나 만들 수 없으면 None."""
        return self._seek_previews.frame(video_id, seconds)

    def subscribe_seek_previews(self, listener: Callable[[int], None]) -> None:
        """새 미리보기 장면이 준비될 때마다 영상 ID로 부른다. 뒤 스레드에서 부르므로 화면은 신호로 넘긴다."""
        self._seek_previews.subscribe(listener)

    def fill_next_thumbnail(self, *, cancellation):
        return self._thumbnail_backfill.step(cancellation)

    def _update_checker(self, http=None):
        from .update_check import UpdateChecker
        return UpdateChecker(self.settings, clock=self._clock, http=http, installation=self.installed_update_info)

    def check_for_update(self, *, http=None, cancellation=None):
        """Blocking update check for a worker; optional http adapter supports offline tests.

        cancellation (update_check.CheckCancellation): once cancelled, the check stops and saves nothing.
        """
        return self._update_checker(http).check(cancellation=cancellation)

    def should_check_for_update(self) -> bool:
        """Startup decision only; does not start a thread or access the network."""
        return self._update_checker().should_check_on_startup()

    def last_update_check(self):
        return self._update_checker().last_result()

    def automatic_update_check_enabled(self) -> bool:
        return self._update_checker().automatic_enabled()

    def set_automatic_update_check_enabled(self, enabled: bool) -> None:
        self._update_checker().set_automatic_enabled(enabled)

    def update_to_announce(self):
        """알릴 업데이트 확인 결과. 이전 버전의 이력이거나 건너뛴 버전이면 None이다."""
        return self._update_checker().update_to_announce()

    def skipped_update_version(self) -> str | None:
        return self._update_checker().skipped_version()

    def skip_update_version(self, version: str) -> None:
        self._update_checker().skip_version(version)

    def clear_skipped_update_version(self) -> None:
        self._update_checker().clear_skipped_version()

    def installed_update_info(self):
        """주입한 어댑터는 매번 부른다. 기본 설치 정보는 실행 중에 바뀌지 않으므로 처음 읽은 값을 쓴다."""
        if self.update_installation is not None:
            return self.update_installation()
        if self._installed_update is None:
            from .update_check import installed_update_info
            self._installed_update = installed_update_info()
        return self._installed_update

    def download_update(self, result, *, full=False, progress=None, cancellation=None, http=None):
        """작업자 스레드용 업데이트 내려받기. result(확인 이력)의 버전만 쓰고 서명된 매니페스트를 다시 받는다.

        full=True면 패치 대신 전체 설치 파일을 받는다(패치 실패 뒤 다시 시도). 실패·취소는 결과 값으로 돌려준다.
        """
        from .update_install import download_update
        if http is None:
            from .update_http import UrllibUpdateHttp
            http = UrllibUpdateHttp()
        return download_update(self.database.parent, result, self.installed_update_info, http=http, full=full,
                               progress=progress, cancellation=cancellation)

    def busy_reasons_for_update(self):
        """설치를 위한 재시작이 지금 끊을 작업과, 재시작 뒤 이어질 대기 항목 수."""
        from .update_install import update_busy_state
        return update_busy_state(playing=self.playback.session is not None,
                                 transcriptions=self.subtitle_queue(), translations=self.translation_queue(),
                                 onscreen=self.subtitle_queue(kind=ONSCREEN_SUBTITLE))

    def prepare_update_install(self, update, *, launcher=None, relaunch=None, pid=None, ready_timeout=None):
        """검증된 설치 파일을 앱 종료 뒤 실행할 보조 프로세스에 넘긴다. 돌아오면 호출자가 앱을 종료해야 한다.

        보조 프로세스가 준비될 때까지 최대 수십 초 막으므로 작업자 스레드에서 부른다.
        실패하면 UpdateInstallError를 던지고 아무것도 설치되지 않는다. relaunch는 (프로그램, 인자) 시험용 주입이다.
        """
        import os
        import sys
        from .update_install import READY_TIMEOUT, SubprocessHelperLauncher, UpdateInstallError, start_install
        if relaunch is None:
            if not getattr(sys, 'frozen', False):
                raise UpdateInstallError('source_run')  # 소스 실행은 설치본을 고치지 않는다.
            from .backup_recovery import restart_command
            relaunch = restart_command(self.database.parent)
        start_install(self.database.parent, update, pid=os.getpid() if pid is None else pid, relaunch=relaunch,
                      started_at=self._clock(), launcher=launcher or SubprocessHelperLauncher(),
                      ready_timeout=READY_TIMEOUT if ready_timeout is None else ready_timeout)

    def last_update_install(self):
        """지난 설치 시도의 결과. 패치 실패면 retry_full로 전체 설치 파일 다시 시도를 안내한다."""
        from .update_install import last_install
        return last_install(self.database.parent, self.installed_update_info)

    def clear_update_install(self, *, keep_log=False):
        """결과를 안내한 뒤 설치 기록과 받은 설치 파일을 지운다. keep_log면 실패 진단용 installer.log를 남긴다."""
        from .update_install import clear_install
        clear_install(self.database.parent, keep_log=keep_log)

    def update_installer_log(self):
        """설치 프로그램 기록(installer.log) 위치. 파일이 없을 수 있다."""
        from .update_install import installer_log
        return installer_log(self.database.parent)

    def fill_next_resolution(self, *, cancellation) -> ResolutionResult:
        """작업자용 API. 한 영상 처리 후 반환하며 취소 시 다음 호출에서 이어진다."""
        return self._resolution.step(cancellation)

    def library_view_options(self):
        try:
            return normalize_options(upgrade_options(self.settings.get('library.view', {})))
        except (ValueError, TypeError):
            return default_options()

    def save_library_view_options(self, options):
        options = normalize_options(options)
        self.settings.set('library.view', options)
        return options

    def library_view_index(self, snapshot=None):
        return build_index(snapshot if snapshot is not None else self.library_snapshot(),
                           self.watched_folders(), self._connect)

    def library_view_ids(self, options, *, index=None):
        return (index if index is not None else self.library_view_index()).select(options, self._clock())

    def library_view(self, options, *, index=None):
        """격자에 보일 영상 ID와 그 앞에 놓일 폴더 카드."""
        return (index if index is not None else self.library_view_index()).view(options, self._clock())

    def library_folder_scope(self, options, *, index=None):
        """고른 폴더와 그 하위 폴더의 영상 가운데 조건에 맞는 것(지금 정렬 순서). 무작위 재생 "이 폴더에서"의 범위다."""
        return (index if index is not None else self.library_view_index()).folder_scope(options, self._clock())

    def library_folder_resumes(self, options, *, index=None):
        """위치로 만든 폴더마다 바로 이어 보거나 다음으로 볼 영상. 대상이 있는 폴더만 폴더 패널 순서로 담는다."""
        return (index if index is not None else self.library_view_index()).folder_resumes(options, self._clock())

    def prepare_subtitle_support(self, *, cancellation=None, progress=None, preparation=None):
        """작업자 스레드용 자막 준비 API. progress 콜백은 예외를 던지지 않아야 한다."""
        from .cuda_runtime import SubtitlePreparation
        service = preparation if preparation is not None else SubtitlePreparation(self.database.parent)
        return service.prepare(cancellation=cancellation, progress=progress)

    @property
    def translation_cli(self) -> str:
        return self._translations.cli

    def subtitle_support_status(self):
        """준비의 영속 결과와 완료 파일만 읽으며 탐지나 다운로드는 하지 않는다."""
        from .cuda_runtime import SubtitlePreparation
        return SubtitlePreparation(self.database.parent).status()

    def subtitle_preparation_notice(self):
        """첫 요청에 표시할 준비 다운로드 안내. 소스 실행과 완료된 준비는 생략한다."""
        import sys
        from .runtime_assets import preparation_download_label
        if not getattr(sys, 'frozen', False) or self.subtitle_support_status()['kind'] == 'ready':
            return ''
        return f'자막 기능 준비에 CUDA와 Whisper 모델 {preparation_download_label()}를 내려받습니다. 준비 중 취소할 수 있습니다.'

    @contextmanager
    def _backup_operation(self) -> Iterator[None]:
        with self._ops_lock:
            if self._active_operation == "storage_cleanup":
                raise ValueError("저장 공간 정리가 진행 중입니다. 정리가 끝난 뒤 다시 시도하세요.")
            self._backup_active += 1
        try:
            yield
        finally:
            with self._ops_lock:
                self._backup_active -= 1

    @staticmethod
    def _operation_blocker(operation: str | None, backup_active: int) -> str:
        if operation == "storage_cleanup":
            return "저장 공간 정리가 진행 중입니다."
        if operation == "scan":
            return "폴더 검사가 진행 중입니다. 검사가 끝난 뒤 정리하세요."
        if operation == "duplicate_cleanup":
            return "중복 정리가 진행 중입니다. 정리가 끝난 뒤 다시 시도하세요."
        if backup_active > 0:
            return "백업 작업이 진행 중입니다. 백업이 끝난 뒤 정리하세요."
        return ""

    def storage_cleanup_blocker(self) -> str:
        """저장 공간 정리를 막는 진행 중 작업 안내. 없으면 빈 문자열."""
        with self._ops_lock:
            blocker = self._operation_blocker(self._active_operation, self._backup_active)
        if blocker:
            return blocker
        if self._scenes.is_busy():
            return "장면 색인이 진행 중입니다. 색인이 끝난 뒤 정리하세요."
        return ""

    @contextmanager
    def _enter_storage_cleanup(self) -> Iterator[None]:
        if not self._lock.acquire(blocking=False):
            raise ValueError(self.storage_cleanup_blocker() or "다른 작업이 진행 중입니다. 작업이 끝난 뒤 정리하세요.")
        try:
            with self._library.location_lock():
                with self._ops_lock:
                    blocker = self._operation_blocker(self._active_operation, self._backup_active)
                    if blocker:
                        raise ValueError(blocker)
                    self._active_operation = "storage_cleanup"
                try:
                    with self._scenes.exclusive_cleanup():
                        yield
                finally:
                    with self._ops_lock:
                        self._active_operation = None
        finally:
            self._lock.release()

    def storage_cleanup_summary(self) -> StorageCleanupSummary:
        """분류별 정리 가능 용량·항목 수와 현재 잠금 이유를 집계한다."""
        return self._storage_cleanup.summary()

    def clean_storage(self, categories: Iterable[StorageCleanupCategory | str]) -> StorageCleanupResult:
        """고른 분류의 재생성 가능 캐시와 장면 색인을 정리한다. 실행 시 잠금 안에서 대상을 다시 분류한다."""
        parsed = parse_categories(categories)
        with self._enter_storage_cleanup():
            return self._storage_cleanup.clean(parsed)

    def create_backup(self, destination: Path, *, include_thumbnails=False):
        from .backup import create_backup
        with self._backup_operation():
            session = self.playback.session
            active = tuple(viewing for viewing in self.viewings(session.video_id) if viewing.ended_at is None) if session else ()
            return create_backup(self.database, destination, include_thumbnails=include_thumbnails,
                                 active_viewings=active)

    def inspect_backup(self, archive: Path):
        from .backup import inspect_backup
        with self._backup_operation():
            return inspect_backup(archive)

    def request_backup_restore(self, archive: Path):
        from .backup import request_backup_restore
        with self._backup_operation():
            result = request_backup_restore(self.database, archive)
            self.set_backup_restore_startup_result(result)
            return result

    def has_pending_backup_restore(self) -> bool:
        """창을 닫는 경로에서는 ZIP을 풀어 검증하지 않고 예약 여부만 본다."""
        from .backup import pending_backup_restore_path
        return pending_backup_restore_path(self.database).exists()

    def pending_backup_restore(self):
        from .backup import inspect_backup, pending_backup_restore_path
        pending = pending_backup_restore_path(self.database)
        return inspect_backup(pending) if pending.exists() else None

    def cancel_backup_restore(self):
        from .backup import cancel_backup_restore
        with self._backup_operation():
            cancel_backup_restore(self.database)
            self.set_backup_restore_startup_result(None)

    def set_backup_restore_startup_result(self, result):
        """시작 경로가 받은 복원 결과를 화면에서 조회할 수 있게 보관한다."""
        self._backup_restore_startup_result = result

    def backup_restore_status(self):
        """큰 ZIP을 다시 풀지 않고 이번 시작/예약의 결과와 실패 안내를 조회한다."""
        return getattr(self, "_backup_restore_startup_result", None)

    def automatic_backups(self):
        from .backup import automatic_backups
        return automatic_backups(self.database)

    def translation_settings(self):
        return self._translation_options.snapshot()

    def save_translation_settings(self, provider, selections, api=None, gemma=None):
        """번역 방식과 구독 CLI별 모델을 저장하고 안내를 돌려준다. api와 gemma는 함께 저장할 그 방식의 설정
        (save_translation_api_settings, GemmaTranslation.save의 인자)이다. 입력이 잘못되면 아무것도 저장하지 않는다."""
        changes, notice = self._translation_options.parse(provider, selections)
        if api is not None:
            self.save_translation_api_settings(**api)
        if gemma is not None:
            self.gemma.save(**gemma)
        self._translation_options.store(changes)
        return notice

    def translation_api_settings(self) -> dict:
        """범용 API 번역의 저장한 설정과 프리셋. API 키는 가린 값과 그 키를 쓰는 서버만 있다."""
        return self._api_translation.snapshot()

    def save_translation_api_settings(self, *, preset: str, base_url: str, model: str, request_interval: float = 0,
                                      batch_size: int = provider(API_PROVIDER).batch_size, api_key: str = '') -> None:
        """검증한 설정과 새 키를 함께 저장한다. 번역 방식 선택은 바꾸지 않는다. 키를 비우면 이 서버의 저장한 키를 쓴다.

        입력이 잘못되면 ValueError, 키를 암호화하거나 읽지 못하면 ApiKeyStoreError다.
        """
        self._api_translation.save(preset=preset, base_url=base_url, model=model, request_interval=request_interval,
                                   batch_size=batch_size, api_key=api_key)
        self._translations.forget_limits(API_PROVIDER)

    def delete_translation_api_key(self) -> None:
        self._api_translation.delete_key()

    def check_translation_api(self, *, base_url: str | None = None, api_key: str = '',
                              cancellation=None) -> ConnectionCheck:
        """서버의 모델 목록으로 연결을 확인한다. 최대 30초 걸리므로 작업자 스레드에서 부른다.

        status는 connected(models에 목록), api_key_rejected, models_unsupported(목록이 없거나 주소가 틀림)와
        그 밖의 오류 종류다. 주소나 키를 넘기면 저장하지 않고 그 값으로 확인한다.
        """
        return self._api_translation.check(base_url=base_url, api_key=api_key, cancellation=cancellation)

    def translation_line_providers(self, video_id, *, source=TRANSCRIPT):
        return self._translations.line_providers(video_id, source=source)

    def backup_inventory(self, *, include_automatic=True):
        """목록·예약 존재 여부만 조회한다. 실제 복원은 inspect/request에서 검증한다."""
        from .backup_catalog import backup_inventory
        return backup_inventory(self.database, include_automatic=include_automatic)

    def review_lines(self, video_id):
        return self._review.lines(video_id)

    def reviewed_line_count(self, video_id):
        return self._review.reviewed_count(video_id)

    def subtitle_regeneration_warning(self, video_id):
        return self._review.regeneration_warning(video_id)

    def transcript_line_originals(self, video_id) -> tuple[OriginalTranscriptLine, ...]:
        """검수 전 원어 자막 원문(분석용): 받아쓰기가 만든 줄이 처음 바뀌기 직전의 모습. 검수로 처음 고친 줄과 구간
        다시 만들기로 지워진 줄이 있다. transcript_originals 참고."""
        with self._connect() as db:
            return transcript_originals(db, video_id)

    def edit_transcript_line(self, video_id, line_id, text, *, overwrite_reviewed=False, keep_reviewed=False):
        self._review.edit(video_id, line_id, text, overwrite_reviewed=overwrite_reviewed, keep_reviewed=keep_reviewed)

    def edit_translation_line(self, video_id, line_id, text):
        self._review.edit(video_id, line_id, text, translated=True)

    def request_subtitle_range(self, video_id, start, end):
        return self._review.request_range(video_id, start, end)

    def subtitle_range_bounds(self, video_id, start, end):
        return self._review.range_bounds(video_id, start, end)

    def subtitle_export(self, video_id, *, translated=False, source=TRANSCRIPT) -> SubtitleExport:
        """source가 ONSCREEN이면 화면 자막(translated면 화면 번역 자막)을 내보낸다."""
        return self._review.export(video_id, translated=translated, source=source)

    def onscreen_export_available(self, video_id, *, translated=False) -> bool:
        """subtitle_export(source=ONSCREEN)가 거부하지 않을지를 내보낼 줄을 만들지 않고 답한다."""
        return self._review.onscreen_export_available(video_id, translated=translated)

    def write_subtitle_export(self, export: SubtitleExport, path: Path):
        """확인한 스냅샷을 사용자가 고른 경로에만 쓴다. Windows 인식을 위해 UTF-8 BOM과 운영체제의 줄바꿈(CRLF) 사용."""
        write_text_atomically(Path(path), export.text, encoding="utf-8-sig", newline=os.linesep)

    def review_line_position(self, video_id, line_id):
        """검수 줄(받아쓰기 원어 줄, 없으면 그 영상의 화면 자막 줄)의 시작 시각."""
        start = next((line.original.start for line in self.review_lines(video_id) if line.original.id == line_id),
                     None)
        if start is None:
            start = next((line.start for subtitle in self.onscreen_subtitles(video_id) for line in subtitle.lines
                          if line.id == line_id), None)
        if start is None:
            raise ValueError("자막 줄이 바뀌었습니다. 목록을 새로 확인하세요.")
        self.playback_location(video_id)
        return start

    def play_review_line(self, video_id, line_id, *,
                         playback_video_ids: Iterable[int] | None = None,
                         playback_source_name: str | None = None) -> ReviewPlayback:
        """같은 일반 영상이면 탐색하고, 새 재생이면 전달받은 목록(과 그 출처 이름)으로 시청을 시작한다."""
        start = min(self.review_line_position(video_id, line_id), self.video(video_id).duration)
        session = self.playback.session
        if session and session.video_id == video_id and session.record_viewing and self.reel_playback is None:
            return ReviewPlayback(video_id, start, "seek")
        self.switch_to(video_id, start=start,
                       playback_video_ids=(video_id,) if playback_video_ids is None else playback_video_ids,
                       playback_source_name=playback_source_name if playback_video_ids is not None else None)
        return ReviewPlayback(video_id, start, "play")

    def set_translation_cli(self, cli: str) -> None:
        self._translations.set_cli(cli)

    def register_translation_source(self, source, read_lines, *, queue_kind, protected_lines=None):
        """앱 코어 모듈이 현재 줄 묶음과 보호된 줄 조회를 연결하는 등록 지점."""
        self._translation_sources.register(source, read_lines, queue_kind=queue_kind,
                                           protected_lines=protected_lines)

    def request_translation(self, video_id: int, line_ids=None, *, source=TRANSCRIPT) -> TranslationQueueEntry | None:
        """전체 또는 지정한 원어 줄 ID만 번역한다. 실패/보류 재요청은 완료한 묶음을 유지한다."""
        return self._translations.request(video_id, line_ids, source=source)

    def subtitle_task(self, video_id, *, source=TRANSCRIPT):
        return self._translations.task(video_id, source=source)

    def request_refinement(self, video_id):
        return self._translations.request_refinement(video_id)

    def existing_refinement_candidates(self):
        return self._translations.existing_refinement_candidates()

    def request_existing_refinements(self):
        return self._translations.request_existing_refinements()

    def translation(self, video_id: int, *, source=TRANSCRIPT) -> Translation | None:
        return self._translations.translation(video_id, source=source)

    def translation_queue(self) -> tuple[TranslationQueueEntry, ...]:
        return self._translations.queue()

    def translation_ready(self) -> bool:
        return self._translations.ready() is not None

    def process_next_translation(self) -> TranslationQueueEntry | None:
        with self._subtitle_queue.processing():
            result = self._translations.process_next()
            self._subtitle_queue.record(result)
            return result

    def stop_translation_processing(self) -> None:
        self._translations.stop_processing()
        self.gemma.stop()  # 취소를 먼저 켰으므로 번역 스레드가 서버를 다시 켜지 않는다.

    def toggle_subtitle_language(self) -> tuple[bool, str]:
        return self._subtitle_selection.toggle()

    @property
    def playback_subtitle_language(self) -> str:
        """현재 재생에서 선택한 자막 종류. 표시 켜짐 여부는 플레이어가 소유한다."""
        return "translated" if self._subtitle_selection.translated else "original"

    def reel_entries(self, tag_id: int | None = None) -> tuple[ReelEntry, ...]:
        return self._reel.list(tag_id)

    def start_reel(self, tag_id: int | None = None,
                      highlight_id: int | None = None) -> ReelPlayback | None:
        current = self._reel.start(tag_id, highlight_id)
        self._random_continuous = RandomContinuousPlay()
        return current

    @property
    def reel_playback(self) -> ReelPlayback | None:
        return self._reel.current

    @property
    def reel_repeat(self) -> bool:
        return self._reel.repeat

    def advance_reel_if_due(self, *, eof: bool = False) -> None:
        """위치 보고가 모든 리스너에 전달된 뒤 모아보기의 다음 재생 지시를 확정한다."""
        self._execute_reel_transition(lambda: self._reel.advance_if_due(eof=eof))

    def _execute_reel_transition(self, transition) -> None:
        previous = self.reel_playback
        translated = self._subtitle_selection.translated
        chosen = self._subtitle_selection.chosen
        transition()
        current = self.reel_playback
        if previous and current and current.action == "seek" and previous.video_id == current.video_id:
            # 항목별 재생 수명주기는 닫되, 같은 영상의 자막 선택은 엔진과 함께 유지한다.
            self._subtitle_selection.translated = translated
            self._subtitle_selection.chosen = chosen

    def segments(self, video_id: int) -> tuple[Segment, ...]:
        """이 화에 적용되는 오프닝·엔딩 구간(영상 시작 기준 초로 풀어 낸 값)과 출처. 오프닝·엔딩 순이다."""
        return self._segments.list(video_id)

    def set_segment(self, video_id: int, kind: SegmentKind, start: float, end: float) -> Segment:
        """이 화의 오프닝·엔딩 구간을 정한다. 시각은 영상 시작 기준 초이고, 엔딩은 영상 끝 기준으로 저장한다.

        끝이 시작보다 앞서거나 영상 길이를 넘으면 ValueError이고 아무것도 바꾸지 않는다.
        """
        return self._segments.set(video_id, kind, start, end)

    def clear_segment(self, video_id: int, kind: SegmentKind) -> None:
        """이 화의 기록(직접 정함·이 화에는 없음)을 지운다. 시리즈에 속한 화는 시리즈 따르기로 되돌아간다."""
        self._segments.clear(video_id, kind)

    def mark_segment_absent(self, video_id: int, kind: SegmentKind) -> None:
        """이 화에는 없음: 시리즈 구간이 있어도 이 화에서는 그 종류의 단추가 나오지 않는다. 시리즈 밖이면 ValueError다."""
        self._segments.mark_absent(video_id, kind)

    def segment_states(self, video_id: int) -> tuple[SegmentState, ...]:
        """종류마다 이 화에 적용되는 구간, 출처(직접 정함·시리즈에서 옴·이 화에는 없음)와 시리즈 구간. 표시 창이 쓴다."""
        return self._segments.states(video_id)

    def series_segment_impact(self, video_id: int, changes) -> SeriesSegmentImpact:
        """지금 화에서 시리즈 구간을 바꾸면 적용되는 구간이 바뀌는 다른 화 수. changes는 종류 → (시작, 끝) 또는
        None(지우기)이고 시각은 지금 화의 시작 기준 초다. 시리즈 밖이거나 시각이 잘못되면 ValueError다."""
        return self._segments.series_impact(video_id, changes)

    def apply_series_segments(self, video_id: int, changes, *,
                              expected_impact: SeriesSegmentImpact | None = None) -> None:
        """지금 화에서 시리즈 구간을 정하거나 지운다. 시리즈 구간을 따르는 화(나중에 들어올 화 포함)가 모두 따르고,
        직접 정한 화는 그대로다. 지금 화의 그 종류는 시리즈를 따른다. 확인 창이 본 범위(expected_impact)와 지금
        범위가 다르면 SeriesSegmentsChanged를 던지고 아무것도 바꾸지 않는다."""
        self._segments.apply_series(video_id, changes, expected=expected_impact)

    def segment_skip(self) -> SegmentSkip | None:
        """지금 재생 위치에서 보일 단추. 자동 건너뛰기 직후 몇 초는 되돌리기(action="undo"), 구간 안이면 건너뛰기다.
        구간 밖, 모아보기, 기록하지 않는 재생이면 None이다."""
        return self._segments.current()

    def segment_auto_skip(self, video_id: int) -> bool:
        """이 화에 오프닝·엔딩 자동 건너뛰기가 켜져 있는지(시리즈에 속한 화는 시리즈 설정, 밖이면 영상 설정). 기본은 꺼짐."""
        return self._segments.auto_skip(video_id)

    def set_segment_auto_skip(self, video_id: int, enabled: bool) -> None:
        """이 화가 따르는 자동 건너뛰기 설정을 켜거나 끈다. 시리즈에 속한 화면 그 시리즈의 모든 화에 적용된다."""
        self._segments.set_auto_skip(video_id, enabled)

    def auto_skip_due(self) -> SegmentSkip | None:
        """위치 보고 뒤에 부른다. 자동으로 넘길 구간이면 넘어갈 자리(action="auto")를 돌려주고 건너뛴 구간을 남긴다.
        탐색은 화면이 한다. 자동 건너뛰기가 꺼졌거나, 탐색으로 들어온 구간이거나, 이번 재생에서 이미 넘기거나 되돌린 구간이면
        None이다. 재생 시작 위치가 오프닝 안이면 오프닝 끝으로 넘긴다. 긴급 탈출로 보류된 동안 화면은 부르지 않는다.
        구간 반복 중에도 None이다."""
        if self._highlight_loop.repeat is not None:
            # 구간 반복 중에는 넘기지 않는다. 넘기면 반복 구간 밖으로 나가 반복이 꺼진다(예: 오프닝을 구간으로 반복).
            self._segments.hold_auto_skip()
            return None
        skip = self._segments.auto_due()
        if skip is not None:
            self._viewing_recorder.skipped(self.playback.position, skip.end)
        return skip

    def skip_segment(self) -> SegmentSkip | None:
        """오프닝·엔딩 건너뛰기 명령. 넘어갈 자리를 돌려주고 탐색은 화면이 한다. 구간 밖이면 None이다.

        reaches_end면 영상 끝에 닿은 것과 같은 흐름(무작위 이어 재생이면 다음 영상, 아니면 마지막 장면에서 멈춤)을 탄다.
        지금 위치부터 넘어갈 자리까지를 지금 시청의 건너뛴 구간으로 남긴다(다 봄 판정에만 들어가고 시청 시간에는 들어가지
        않는다). 일반 탐색은 건너뛴 구간을 남기지 않는다.
        자동 건너뛰기 직후의 되돌리기(action="undo")면 구간 시작을 돌려주고 남긴 건너뛴 구간을 지운다. 그 구간은 이번 재생에서
        다시 자동으로 넘기지 않는다.
        """
        skip = self._segments.skip()
        if skip is None:
            return None
        if skip.action == "undo":
            self._viewing_recorder.unskipped(skip.start, self.playback.position)
        else:
            self._viewing_recorder.skipped(self.playback.position, skip.end)
        return skip

    def _transcript_spans(self, video_id):
        """받아쓰기 줄이 화면에 보이는 시각. 자막 시간을 맞췄으면 그만큼 옮긴 자리라 대사 이동이 보이는 자막을 따른다."""
        transcript = self._subtitles.transcript(video_id)
        if not transcript:
            return ()
        delay = self._subtitle_delays.get(video_id)
        return ((line.start + delay, line.end + delay) for line in transcript.lines)

    def _onscreen_spans(self, video_id):
        return ((line.start, line.end) for subtitle in self._onscreen.subtitles(video_id) for line in subtitle.lines)

    def subtitle_delay(self, video_id: int) -> float:
        """이 영상에서 맞춘 자막 시간(초, mpv sub-delay). 맞춘 적이 없으면 0이다."""
        return self._subtitle_delays.get(video_id)

    def execute_subtitle_delay_command(self, video_id: int, command: Command) -> float:
        """자막 시간 맞추기 명령을 이 영상에 저장하고 새 값을 돌려준다. 엔진에 넣는 것은 화면이 한다."""
        if command.kind == CommandType.CHANGE_SUBTITLE_DELAY:
            return self._subtitle_delays.set(video_id, self._subtitle_delays.get(video_id) + command.amount)
        if command.kind == CommandType.RESET_SUBTITLE_DELAY:
            return self._subtitle_delays.set(video_id, 0)
        raise ValueError("자막 시간 명령이 아닙니다.")

    def is_line_command(self, command: Command) -> bool:
        return command.kind in (CommandType.PREVIOUS_LINE, CommandType.NEXT_LINE, CommandType.TOGGLE_LINE_REPEAT)

    def execute_line_command(self, command: Command) -> LineMove:
        """대사 이동·대사 반복 명령. 탐색할 목표 시각(없으면 None)과 재생 상태 표시 문구를 돌려준다. 탐색은 화면이 한다.

        이전 대사는 하이라이트 이동과 같은 1초 규칙, 다음 대사는 지금 위치 뒤에 시작하는 첫 대사이고, 목표는 대사 시작에서
        짧은 앞 여유를 뺀 시각이다. 반복 중 이동하면 반복 대상도 옮긴다. 모아보기에서는 아무것도 하지 않는다.
        """
        if not self.is_line_command(command):
            raise ValueError("대사 명령이 아닙니다.")
        if self.reel_playback is not None:
            return LineMove(None, "모아보기에서는 대사 이동을 쓸 수 없습니다")
        if command.kind == CommandType.TOGGLE_LINE_REPEAT:
            move = self._line_navigation.toggle_repeat()
            if self._line_navigation.repeat is not None:
                self._highlight_loop.stop()  # 두 반복은 함께 켜지지 않는다.
            return move
        return self._line_navigation.move(forward=command.kind == CommandType.NEXT_LINE)

    def line_repeat_due(self, *, eof: bool = False) -> LineMove | None:
        """위치 보고 뒤(모아보기 전환 확인과 같은 자리)에 부른다. 반복 중 대사 끝이나 영상 끝(eof)에 닿았으면 반복 구간
        시작을 돌려준다(영상 끝 흐름보다 먼저다). 탐색으로 반복 구간을 벗어나 반복이 꺼졌으면 target 없이 꺼짐 문구를 돌려준다.
        긴급 탈출로 보류된 동안 화면은 부르지 않는다."""
        return self._line_navigation.due(eof=eof)

    @property
    def line_repeat(self) -> LineRepeat | None:
        """켜진 대사 반복(대상 대사 번호·전체 대사 수). 꺼졌으면 None이다. 재생 세션이 끝나면 꺼진다."""
        return self._line_navigation.repeat

    def toggle_highlight_repeat(self) -> LineMove:
        """구간 반복 켜기/끄기. 탐색할 시각(지금 위치가 대상 구간 밖이면 구간 시작, 아니면 None)과 재생 상태 표시 문구를
        돌려준다. 탐색은 화면이 한다. 대상은 지금 위치가 든 구간 하이라이트, 없으면 가장 가까운 구간 하이라이트다. 켜면 대사 반복은
        꺼진다. 모아보기에서는 아무것도 하지 않는다(모아보기 반복이 그 일을 한다)."""
        session = self.playback.session
        if session is None:
            raise ValueError("재생 중인 영상이 없습니다.")
        if self.reel_playback is not None:
            return LineMove(None, "모아보기에서는 모아보기 반복을 씁니다")
        move = self._highlight_loop.toggle(self._highlights.list(session.video_id))
        if self._highlight_loop.repeat is not None:
            self._line_navigation.stop_repeat()  # 두 반복은 함께 켜지지 않는다.
        return move

    def highlight_repeat_due(self, *, eof: bool = False) -> LineMove | None:
        """대사 반복 확인(line_repeat_due)과 같은 자리에서 부른다. 반복 중 구간 끝이나 영상 끝(eof)에 닿았으면 구간 시작을,
        탐색으로 구간을 벗어나 반복이 꺼졌으면 target 없이 꺼짐 문구를 돌려준다."""
        return self._highlight_loop.due(eof=eof)

    @property
    def highlight_repeat(self) -> HighlightRepeat | None:
        """켜진 구간 반복(대상 하이라이트·번호·구간). 꺼졌으면 None이다. 재생 세션이 끝나면 꺼진다."""
        return self._highlight_loop.repeat

    def playback_has_lines(self) -> bool:
        """지금 재생 중인 영상에 대사 줄(받아쓰기 자막 줄, 없으면 화면 자막 줄)이 있는지."""
        session = self.playback.session
        return session is not None and self._line_navigation.has_lines(session.video_id)

    def last_highlight_revisited_at(self, highlight_id: int) -> datetime | None:
        return self._revisits.last_for_highlight(highlight_id)

    def last_video_revisited_at(self, video_id: int) -> datetime | None:
        """해당 영상의 남아 있는 하이라이트 중 가장 최근 복습 시각. 미복습은 None."""
        return self._revisits.last_for_video(video_id)

    def search(self, query: str) -> SearchResponse:
        return self._search.find(query, self.videos())

    def still_found(self, query: str, results: Iterable[SearchResult]) -> tuple[SearchResult, ...]:
        return self._search.still_found(query, self.videos(), tuple(results))

    def search_preview(self, result: SearchResult) -> SearchPreview:
        resume_point = self.viewing_status(result.video_id).resume_point if result.start is None else None
        return plan_search_preview(result, duration=self.video(result.video_id).duration, resume_point=resume_point)

    def prepare_search(self) -> None:
        self._search.prepare()

    @property
    def search_index_ready(self) -> bool:
        return self._search.ready

    def library_snapshot(self) -> LibrarySnapshot:
        videos = self.videos()
        visible = {v.id for v in videos}
        series = tuple(replace(s, video_ids=tuple(vid for vid in s.video_ids if vid in visible))
                       for s in self._series.list())
        viewing_summary = self._viewings.summary()
        return LibrarySnapshot(videos, viewing_summary.statuses, self.video_tags_map(), series,
                               viewing_summary.statistics, viewing_summary.viewings)

    def library_details(self, video_id: int) -> LibraryDetails:
        """선택한 영상 하나의 상세 요약. 파일 없음·제외 여부와 무관하게 기록을 읽는다."""
        self.video(video_id)
        with self._connect() as db:
            db.execute("BEGIN")
            original = self._subtitles.summary(video_id, connection=db)
            translated = self._translations.summary(video_id, connection=db)
            return LibraryDetails(original.has_transcript, original.spoken_language, original.line_count,
                                  translated.translated_lines, original.queue_state, translated.queue_state,
                                  self._highlights.count(video_id, connection=db), original.no_speech,
                                  translation_skip_reason(original))

    def subtitled_video_ids(self) -> frozenset[int]:
        return self._subtitles.subtitled_video_ids()

    def highlight_tags_map(self, video_id: int) -> dict[int, tuple[Tag, ...]]:
        return self._tags.highlight_tags_map(video_id)

    def recommendations(self, *, snapshot: LibrarySnapshot | None = None) -> tuple[RecommendationRow, ...]:
        """추천 줄 목록. 빈 줄은 없고 영상 하나는 한 줄에만 나온다."""
        snapshot = self.library_snapshot() if snapshot is None else snapshot
        return select_recommendations(
            snapshot.videos, snapshot.statuses, snapshot.tags, snapshot.series,
            self._recommendations.dismissed_ids(), self._recommendations.revisit_times(), now=self._clock(),
            viewings=snapshot.viewings, viewing_settings=self._viewings.settings,
            unwatched_days=self._recommendations.days("unwatched"), revisit_days=self._recommendations.days("revisit"),
            continue_watching_days=self._recommendations.days("continue_watching"),
            new_arrivals_days=self._recommendations.days("new_arrivals"),
            rewatch_days=self._recommendations.days("rewatch"))

    def recommendation_period_definitions(self):
        """설정 화면이 기간 이름·기본값·허용 범위를 그릴 수 있게 정의를 내보낸다."""
        return RECOMMENDATION_PERIODS

    def recommendation_period_days(self) -> dict[str, float]:
        """다섯 기간의 현재 일수. 저장값이 없으면 정의된 기본값이다."""
        return {period.criterion: self._recommendations.days(period.criterion)
                for period in RECOMMENDATION_PERIODS}

    def recommendation_period(self, criterion: str) -> float:
        """기간 하나의 현재 일수. 저장값이 잘못됐으면 그 기간만 예외로 알린다."""
        return self._recommendations.days(criterion)

    def set_recommendation_period_days(self, criterion: str, days: float) -> None:
        """기간 하나를 검증해 저장한다. 잘못된 값은 예외로 거부하고 저장하지 않는다."""
        self._recommendations.set_days(criterion, days)

    def reset_recommendation_period_days(self, criterion: str) -> None:
        """기간 하나를 기본값으로 되돌린다."""
        self._recommendations.reset_days(criterion)

    def dismiss_video(self, video_id: int) -> None:
        self._recommendations.set_dismissed(video_id, True)

    def restore_dismissed_video(self, video_id: int) -> None:
        self._recommendations.set_dismissed(video_id, False)

    def dismissed_videos(self) -> tuple[Video, ...]:
        ids = self._recommendations.dismissed_ids()
        if not ids:
            # 폴더 탭은 앱을 켤 때마다 읽는다. 관심 없음 영상이 없으면 라이브러리 전체를 읽지 않는다(#267).
            return ()
        return tuple(v for v in self.videos() + self.excluded_videos() if v.id in ids)

    def request_subtitles(self, video_id: int, spoken_language: str | None = None) -> SubtitleQueueEntry:
        self.playback_location(video_id)
        return self._subtitles.request(video_id, spoken_language)

    def request_automatic_subtitles(self, video_id, spoken_language=None):
        return self._subtitles.request(video_id, spoken_language, automatic=True)

    def auto_subtitle_rules(self):
        return self._auto_subtitle_rules.list()

    def auto_subtitle_candidates(self, *, folder=None, tag_id=None):
        return self._auto_subtitle_rules.candidates(folder=folder, tag_id=tag_id)

    def set_auto_subtitle_rule(self, *, folder=None, tag_id=None, spoken_language=None, include_existing=False):
        return self._auto_subtitle_rules.set(folder=folder, tag_id=tag_id, spoken_language=spoken_language,
                                            include_existing=include_existing)

    def remove_auto_subtitle_rule(self, rule_id):
        self._auto_subtitle_rules.remove(rule_id)

    def subtitle_queue_items(self):
        return self._subtitle_queue.items()

    def remove_from_subtitle_queue(self, video_id, *, kind=TRANSCRIPTION):
        if kind == ONSCREEN_SUBTITLE:
            self._onscreen.remove(video_id)
        else:
            self._subtitles.remove(video_id, kind=kind)
        source = self._translation_sources.for_queue_kind(kind)
        if source is not None:
            self._translations.remove(video_id, source=source)
        self._subtitle_queue.hide(video_id, kind=kind)

    def promote_subtitle(self, video_id, *, kind=TRANSCRIPTION):
        if not any(queue_task_key(e) == (video_id, kind)
                   for e in (*self.subtitle_queue(kind=kind), *self.translation_queue())):
            raise ValueError("대기열에 없는 영상입니다.")
        self._queue_order.promote(video_id, kind=kind)

    def retry_failed_subtitles(self, *, kind=TRANSCRIPTION):
        failed = [e for e in self.subtitle_queue(kind=kind) if e.state == "failed"]
        translated = [e for e in self.translation_queue() if e.state == "failed" and e.queue_kind == kind]
        retried, skipped = set(), []
        retry = self._onscreen.retry_failed if kind == ONSCREEN_SUBTITLE else self._subtitles.retry_failed
        for entries, request in ((failed, lambda e: retry(e.id)),
                                 (translated, lambda e: self.request_translation(e.video_id, source=e.source))):
            for entry in entries:
                try:
                    request(entry)
                    retried.add(queue_task_key(entry))
                except (ValueError, OSError, RuntimeError) as error:
                    skipped.append(SubtitleRetrySkipped(entry.video_id, str(error), queue_task_key(entry)[1]))
        return SubtitleRetryResult(len(retried), tuple(skipped))

    def resume_subtitle_processing(self):
        self._subtitles.resume_processing()
        self._onscreen.resume_processing()
        self._translations.resume_processing()

    def take_subtitle_queue_completion(self):
        return self._subtitle_queue.take_completion()

    def acknowledge_tray_notice(self) -> bool:
        if self.settings.get("subtitle_queue.tray_notice_shown", False):
            return False
        self.settings.set("subtitle_queue.tray_notice_shown", True)
        return True

    def subtitle_queue(self, *, kind=TRANSCRIPTION) -> tuple[SubtitleQueueEntry | OnScreenSubtitleQueueEntry, ...]:
        """작업 종류 하나의 대기열. kind=None이면 모든 종류를 처리 순서대로 돌려준다."""
        if kind == TRANSCRIPTION:
            return self._subtitles.queue()
        if kind == ONSCREEN_SUBTITLE:
            return self._onscreen.queue()
        if kind is None:
            return self._queue_order.sort((*self._subtitles.queue(), *self._onscreen.queue()))
        return ()  # 처리 모듈이 없는 종류는 대기열 행도 없다.

    def process_next_subtitle(self) -> SubtitleQueueEntry | None:
        with self._subtitle_queue.processing():
            result = self._subtitles.process_next()
            if result and result.state == "completed":
                self._translations.enqueue_eligible()
                # 후속 번역 등록 뒤에 정리해야 받아쓰기에서 받은 순서가 이어진다.
                with self._connect() as db:
                    self._queue_order.finish(db, result.video_id)
            self._subtitle_queue.record(result)
            return result

    def stop_subtitle_processing(self) -> None:
        self._subtitles.stop_processing()

    def onscreen_subtitle_regions(self, video_id: int) -> tuple[OnScreenSubtitleRegion, ...]:
        return self._onscreen.regions(video_id)

    def onscreen_language_available(self, language: str) -> bool:
        """읽을 언어의 언어 팩을 OCR 엔진이 쓸 수 있는지. 영역을 정하기 전에 확인한다."""
        return self._onscreen.language_available(language)

    def set_onscreen_subtitle_regions(self, video_id: int,
                                      regions: Iterable[tuple[RegionRect, str]]) -> OnScreenSubtitleQueueEntry:
        """영상의 화면 자막 영역을 바꾸고 화면 자막 만들기를 직접 요청한다.

        읽을 언어의 언어 팩이 없으면 OcrLanguageUnavailable을 던지고 아무것도 바꾸지 않는다.
        """
        self.playback_location(video_id)
        return self._onscreen.set_regions(video_id, regions)

    def add_onscreen_subtitle_region(self, video_id: int, rect: RegionRect, language: str, *, series=False,
                                     expected_series_impact=UNCHECKED) -> OnScreenSubtitleQueueEntry:
        """영상에 화면 자막 영역 하나를 더하고 그 영역만 읽도록 직접 요청한다. 다른 영역은 그대로다.

        series=False면 이 화만 바꾼다. 시리즈에서 온 화였으면 이 화의 영역 묶음은 직접 정함이 된다.
        series=True면 시리즈 전체에 적용한다(시리즈에 속한 영상만). 이 화가 시리즈에서 왔으면 시리즈 영역에 이 영역을
        더해 시리즈에서 온 다른 화도 이 영역만 더 읽는다. 아니면 이 화의 영역 묶음 전체가 시리즈 영역이 되고(이전 시리즈
        영역은 통째로 바뀐다) 이 화는 시리즈에서 옴이 된다. 어느 쪽이든 시리즈에서 온 화와 영역이 없는 화가 시리즈 영역과
        같아지고 자동 대상으로 대기열에 들어간다. 직접 정한 다른 화는 바뀌지 않는다.
        expected_series_impact는 확인 창이 보인 onscreen_subtitle_region_series_impact 값이다. 바꾸는 순간 그 값과
        다르면 OnScreenSeriesChanged를 던지고 아무것도 바꾸지 않는다.

        읽을 언어의 언어 팩이 없으면 OcrLanguageUnavailable을 던지고 아무것도 바꾸지 않는다.
        """
        self.playback_location(video_id)
        if series:
            return self._onscreen_series.add(video_id, rect, language, expected=_expected(expected_series_impact))
        return self._onscreen.add_region(video_id, rect, language)

    def update_onscreen_subtitle_region(self, region_id: int, rect: RegionRect, language: str, *, mode: RegionEdit,
                                        series=False, expected_reviewed_line_count=UNCHECKED,
                                        expected_series_impact=UNCHECKED) -> OnScreenSubtitleQueueEntry | None:
        """영역 하나를 고치기 방식(mode)대로 고친다.

        RegionEdit.REBUILD는 자리·크기·읽을 언어를 고치고 그 영역의 화면 자막과 화면 번역 자막(검수로 고친 줄 포함)만
        지우고 다시 읽도록 직접 요청한다. 읽기가 끝나면 그 영역의 줄만 다시 번역된다.
        RegionEdit.MOVE는 다시 읽지 않고 사각형만 바꾼다. 그 영역의 줄·화면 번역 자막·검수 기록이 그대로이고 대기열에
        아무것도 넣지 않는다(None을 돌려준다). RegionEdit.REREAD는 사각형을 바꾸고 그 영역만 영상 전체를 다시 읽도록
        직접 요청한다. 다시 읽는 동안 기존 줄과 화면 번역 자막은 그대로 보이고, 끝나면 글자가 같고 시각이 겹치는 줄과
        검수로 고친 줄은 번역과 함께 지키고 새 줄만 번역한다. 그 영역의 구간 다시 생성 요청은 다시 읽기가 대신한다.
        MOVE·REREAD는 읽은 적이 없거나 읽을 언어가 바뀐 영역이면 아무것도 바꾸지 않고 ValueError를 던진다.

        series=False면 이 화만 고친다. 시리즈에서 온 화였으면 이 화의 영역 묶음은 직접 정함이 되어 이후 시리즈 영역
        변경을 따르지 않는다. expected_reviewed_line_count는 확인 창이 보인 onscreen_subtitle_region_reviewed_line_count
        값이다. 바꾸는 순간 그 값과 다르면 OnScreenRegionChanged를 던지고 아무것도 바꾸지 않는다.
        series=True면 시리즈 전체에 적용한다. 시리즈에서 온 영역이면 시리즈 영역을 고치고 시리즈에서 온 화마다 그 영역의
        복사본에 같은 방식을 적용한다(다시 읽을 때 다른 화는 자동 대상). 직접 정한 화의 영역이면 그 방식대로 고친 뒤 이 화의
        영역 묶음이 시리즈 영역이 된다(add_onscreen_subtitle_region의 series=True와 같다). expected_series_impact는
        onscreen_subtitle_region_series_impact(..., mode=mode) 값이다.
        """
        mode = RegionEdit(mode)
        video_id = self._onscreen.region(region_id).video_id
        self.playback_location(video_id)
        if series:
            return self._onscreen_series.update(region_id, rect, language, video_id=video_id, mode=mode,
                                                expected=_expected(expected_series_impact))
        return self._onscreen.update_region(region_id, rect, language, mode,
                                            guard=self._reviewed_guard(region_id, expected_reviewed_line_count))

    def delete_onscreen_subtitle_region(self, region_id: int, *, expected_reviewed_line_count=UNCHECKED,
                                        expected_series_impact=UNCHECKED) -> None:
        """영역 하나와 그 화면 자막·화면 번역 자막·검수 기록을 지운다. 다른 영역은 그대로다.
        expected_reviewed_line_count는 update_onscreen_subtitle_region과 같다.

        시리즈에서 온 영역이면 시리즈 영역을 지우고, 시리즈에서 온 모든 화에서 그 영역을 지운다. 직접 정한 화는 그대로다.
        이때의 확인은 expected_series_impact(onscreen_subtitle_region_series_impact(..., delete=True) 값)로 한다."""
        region = self._onscreen.region(region_id)
        if region.origin == RegionOrigin.SERIES:
            self._onscreen_series.delete(region_id, video_id=region.video_id,
                                         expected=_expected(expected_series_impact))
            return
        self._onscreen.delete_region(region_id, guard=self._reviewed_guard(region_id, expected_reviewed_line_count))

    def onscreen_subtitle_region_series_impact(self, video_id: int, region_id: int | None = None, *,
                                               delete=False, mode=RegionEdit.REBUILD) -> OnScreenSeriesImpact:
        """지금 화(video_id)에서 시리즈 전체에 적용하면 바뀌는 범위: 영역이 바뀌는 다른 화 수, 지금 화를 포함해 사라질
        검수로 고친 줄 수의 합, 기존 시리즈 영역을 고치거나 지우거나 바꾸는지(확인 창을 거친다).

        region_id가 없으면 새 영역, 있으면 그 영역을 고치기 방식(mode)대로 고치기, delete면 시리즈에서 온 그 영역 지우기다.
        사라질 검수 줄은 고친 영역에서는 처음부터 다시 만들기일 때만 센다. 직접 정한 화의 묶음으로 시리즈 영역을 바꾸면
        시리즈에서 온 다른 화의 이전 영역은 어느 방식이든 사라져 센다. 시리즈에 속하지 않은 영상이면 ValueError다."""
        return self._onscreen_series.impact(video_id, region_id, delete=delete, mode=RegionEdit(mode))

    def _reviewed_guard(self, region_id, expected):
        if expected is UNCHECKED:
            return None

        def guard(db):
            current = self._onscreen_translation.reviewed_line_count(region_id, connection=db)
            if current != expected:
                raise OnScreenRegionChanged(current)
        return guard

    def onscreen_subtitle_region_reviewed_line_count(self, region_id: int) -> int | None:
        """영역의 현재 화면 자막에서 검수로 고친 줄 수. 고치거나 지우면 사라질 수를 확인 창에 보인다.

        아직 화면 자막이 없는 영역(읽기를 기다리는 중)은 None이다. 읽은 글자가 없어 줄이 0개여도 0이다.
        """
        return self._onscreen_translation.reviewed_line_count(region_id)

    def onscreen_subtitles(self, video_id: int) -> tuple[OnScreenSubtitle, ...]:
        return self._onscreen.subtitles(video_id)

    def onscreen_translation_regions(self, video_id: int) -> tuple[OnScreenTranslationRegion, ...] | None:
        """재생할 화면 번역 자막: 화면 자막 영역마다 그 영역의 화면 번역 줄. 화면 번역이 완성되지 않았으면 None.

        화면 번역 줄 id는 화면 자막 줄 id와 같아 영역 줄로 잇는다. 줄이 없는 영역도 영역 목록에 남는다.
        """
        translation = self.translation(video_id, source=ONSCREEN)
        if translation is None:
            return None
        translated = {line.id: line for line in translation.lines}
        return tuple(OnScreenTranslationRegion(subtitle.region.rect, tuple(
            translated[line.id] for line in subtitle.lines if line.id in translated))
            for subtitle in self.onscreen_subtitles(video_id))

    def onscreen_translation_skip_reason(self, video_id: int) -> str | None:
        """모든 영역의 읽기가 끝났는데 영상 전체에 줄이 없을 때의 번역 미등록 사유."""
        return self._onscreen_translation.skip_reason(video_id)

    def edit_onscreen_translation_line(self, line_id: str, text: str) -> None:
        """화면 번역 한 줄을 저장하고 재번역·진행 중 응답으로부터 보호한다."""
        self._onscreen_translation.edit(line_id, text, self._translations)

    def onscreen_translation_reviewed_lines(self, video_id: int) -> frozenset[str]:
        return self._onscreen_translation.reviewed_lines(video_id)

    def request_onscreen_subtitle_range(self, region_id: int, start: float, end: float) -> OnScreenSubtitleQueueEntry:
        """화면 자막 영역 하나의 구간(영상 시각 초)을 그 영역의 줄 경계까지 넓혀 다시 읽도록 직접 요청한다.
        읽기가 끝나면 구간 안의 줄만 새 줄로 바뀌고 새 줄만 번역한다. 읽기가 실패하거나 취소되면 원래 줄이 남는다."""
        return self._onscreen.request_range(region_id, start, end)

    def onscreen_subtitle_range_bounds(self, region_id: int, start: float, end: float) -> tuple[float, float]:
        """request_onscreen_subtitle_range가 실제로 다시 읽을 구간. 잘못된 구간은 ValueError다."""
        return self._onscreen.range_bounds(region_id, start, end)

    def onscreen_review_lines(self, region_id: int) -> tuple[ReviewLine, ...]:
        """영역 하나의 화면 자막 줄과 화면 번역, 원문 검수됨·직접 수정 상태. 아직 읽지 않은 영역은 빈 목록이다."""
        return self._onscreen_translation.review_lines(region_id)

    def edit_onscreen_subtitle_line(self, line_id: str, text: str, *, overwrite_reviewed=False) -> None:
        """화면 자막 원문 한 줄을 고치고 그 줄의 화면 번역만 다시 번역한다. 그 영상의 화면 자막 읽기가
        대기·읽는 중이면 막는다. 직접 고친 화면 번역이 있으면 overwrite_reviewed 없이는
        ReviewConfirmationRequired를 던진다."""
        self._onscreen_translation.edit_original(line_id, text, self._translations,
                                                 overwrite_reviewed=overwrite_reviewed)

    def process_next_onscreen_subtitle(self) -> OnScreenSubtitleQueueEntry | None:
        """작업자 스레드용. 받아쓰기 작업자와 따로 돌아 서로를 기다리지 않는다."""
        with self._subtitle_queue.processing():
            result = self._onscreen.process_next()
            if result and result.state == "completed":
                with self._connect() as db:
                    self._queue_order.finish(db, result.video_id, kind=ONSCREEN_SUBTITLE)
            self._subtitle_queue.record(result)
            return result

    def stop_onscreen_subtitle_processing(self) -> None:
        self._onscreen.stop_processing()

    def transcript(self, video_id: int) -> Transcript | None:
        return self._subtitles.transcript(video_id)

    def has_transcript(self, video_id: int) -> bool:
        return self._subtitles.has_transcript(video_id)

    def playback_subtitle(self, video_id: int) -> Path | None:
        self._subtitle_selection.select_default()
        transcript = self.transcript(video_id)
        translated = self._subtitle_selection.video_id == video_id and self._subtitle_selection.translated
        if translated:
            translation = self.translation(video_id)
            if translation is not None:
                transcript = translation
            else:
                self._subtitle_selection.translated = False
                translated = False
        return self._write_playback_subtitle(video_id, transcript, translated)

    def preview_subtitle(self, video_id: int) -> Path | None:
        translation = self.translation(video_id) if self._subtitle_selection.prefers_translated(video_id) else None
        return self._write_playback_subtitle(video_id, translation or self.transcript(video_id), translation is not None)

    def _write_playback_subtitle(self, video_id, transcript, translated):
        if transcript is None or not transcript.lines:
            return None
        directory = self.database.parent / "playback-subtitles"
        directory.mkdir(exist_ok=True)
        path = directory / f"{video_id}{'-ko' if translated else ''}.srt"
        path.write_text(transcript_srt(transcript), encoding="utf-8")
        return path

    def _connect(self):
        return self._connections()

    def close(self) -> None:
        """켜 둔 번역 서버를 끄고 열어 둔 DB 연결을 모두 닫는다. 백업 복원처럼 DB 파일을 바꿔야 할 때 먼저 부른다."""
        self.gemma.stop()
        self._seek_previews.shutdown()
        self._scenes.shutdown()
        self._connections.close()

    def set_key_bindings(self, bindings: Mapping[str, Command]) -> None:
        self._keys.replace(bindings)

    def key_bindings(self) -> tuple[KeyBinding, ...]:
        return self._keys.rows()

    def save_key_bindings(self, bindings: Mapping[Command, tuple[str, ...]]) -> None:
        self._keys.save(bindings)

    def reset_key_bindings(self, command: Command | None = None) -> None:
        self._keys.reset(command)

    def command_for_key(self, key: str) -> Command | None:
        return self._keys.command_for_key(key)

    def highlights(self, video_id: int) -> tuple[Highlight, ...]:
        return self._highlights.list(video_id)

    def all_highlights(self, tag_id: int | None = None) -> tuple[Highlight, ...]:
        return self._highlights.list_all() if tag_id is None else self.highlights_for_tag(tag_id)

    def tags(self, prefix: str = "") -> tuple[Tag, ...]:
        """정규화된 이름의 접두어로 자동 완성한다. 빈 접두어는 모든 태그다."""
        return self._tags.list(prefix)

    def tag_usage(self) -> tuple[TagUsage, ...]:
        """태그 고르기용 목록. 붙은 영상 수가 많은 순이며 제외 영상과 하이라이트는 세지 않는다."""
        return self._tags.usage()

    def create_tag(self, name: str) -> Tag:
        return self._tags.create(name)

    def rename_tag(self, tag_id: int, name: str) -> Tag:
        return self._tags.rename(tag_id, name)

    def delete_tag(self, tag_id: int) -> None:
        self._tags.delete(tag_id)

    def video_tags(self, video_id: int) -> tuple[Tag, ...]:
        return self._tags.attached("video", video_id)

    def video_tags_map(self) -> dict[int, tuple[Tag, ...]]:
        return self._tags.video_tags_map()

    def highlight_tags(self, highlight_id: int) -> tuple[Tag, ...]:
        return self._tags.attached("highlight", highlight_id)

    def add_video_tag(self, video_id: int, name: str) -> Tag:
        attached = {tag.id for tag in self.video_tags(video_id)}
        tag = self._tags.attach("video", video_id, name)
        if tag.id not in attached:
            self._auto_subtitle_rules.apply(video_id, tag_id=tag.id)
        return tag

    def add_highlight_tag(self, highlight_id: int, name: str) -> Tag:
        return self._tags.attach("highlight", highlight_id, name)

    def remove_video_tag(self, video_id: int, tag_id: int) -> None:
        self._tags.detach("video", video_id, tag_id)

    def remove_highlight_tag(self, highlight_id: int, tag_id: int) -> None:
        self._tags.detach("highlight", highlight_id, tag_id)

    def videos_for_tag(self, tag_id: int) -> tuple[Video, ...]:
        """영상 자체에 붙인 태그로 조회한다. 하이라이트 태그는 포함하지 않는다."""
        ids = self._tags.video_ids(tag_id)
        return tuple(video for video in self.videos() if video.id in ids)

    def similar_videos(self, tag_id: int, *, progress: Callable[[int, int], None] = lambda done, total: None,
                       cancelled: Callable[[], bool] = lambda: False) -> SimilarVideos | None:
        """이 태그가 붙은 영상과 화면이 비슷한, 아직 태그가 없는 영상. 오래 걸릴 수 있어 화면 스레드가 아닌 곳에서 부른다.

        장면 색인이 끝난 영상만 보며 파일 없음 영상은 들고 제외 영상과 이 태그에서 제안 거절한 영상은 빠진다. 하이라이트 태그는 보지 않는다.
        처음에는 장면 요약을 만들며 progress(끝낸 수, 전체)를 부른다. cancelled()가 참이 되면 None이다. 없는 태그면 ValueError.
        """
        tagged = self._tags.video_ids(tag_id)
        videos = self.videos()
        summaries = self._scenes.summaries((video.fingerprint for video in videos), progress=progress,
                                           cancelled=cancelled)
        if cancelled():
            return None
        indexed = [video for video in videos if video.fingerprint in summaries]
        examples = frozenset(video.fingerprint for video in indexed if video.id in tagged)
        if len(examples) < SIMILAR_MIN_EXAMPLES:
            return SimilarVideos(tag_id, examples, len(indexed), ())
        dismissed = self._tags.dismissed_fingerprints(tag_id)
        candidates = {video.id: video for video in indexed
                      if video.id not in tagged and video.fingerprint not in dismissed}
        ranked = rank_similar((summaries[fingerprint] for fingerprint in examples),
                              ((video.id, summaries[video.fingerprint]) for video in candidates.values()))
        return SimilarVideos(tag_id, examples, len(indexed), tuple(
            SimilarVideo(video.id, video.title, video.duration, video.thumbnail, video.missing, score)
            for video, score in ((candidates[video_id], score) for video_id, score in ranked)))

    def suggestion_offer(self, tag_ids: Iterable[int], *,
                         cancelled: Callable[[], bool] = lambda: False) -> SuggestionOffer | None:
        """태그들을 차례로 보고 배너로 알릴 첫 제안. 없거나 취소했으면 None이다. similar_videos처럼 오래 걸릴 수 있다.

        예시가 SIMILAR_MIN_EXAMPLES편 이상이고 후보가 있어야 한다. close_suggestion_offer로 닫은 뒤 새 예시가 없는 태그와 없는 태그는 건너뛴다.
        """
        tags = {tag.id: tag for tag in self.tags()}
        for tag in (tags[tag_id] for tag_id in tag_ids if tag_id in tags):
            # 첫 영상에 태그를 붙일 때마다 라이브러리와 장면 요약을 읽지 않게 붙은 영상 수부터 본다.
            if len(self._tags.video_ids(tag.id)) < SIMILAR_MIN_EXAMPLES:
                continue
            result = self.similar_videos(tag.id, cancelled=cancelled)
            if result is None:
                return None
            count = len(result.candidates())
            if count and not result.examples <= self._tags.closed_offer_examples(tag.id):
                return SuggestionOffer(tag, count, result.examples)
        return None

    def close_suggestion_offer(self, offer: SuggestionOffer) -> None:
        """배너를 닫았다. 이 태그에 offer.examples에 없던 예시가 생길 때까지 suggestion_offer가 이 태그를 내지 않는다. 없는 태그면 ValueError."""
        self._tags.close_offer(offer.tag.id, offer.examples)

    def dismiss_suggestion(self, tag_id: int, video_id: int) -> None:
        """이 태그의 비슷한 영상 제안에 이 영상을 다시 내지 않는다(제안 거절). 여러 번 불러도 같다. 없는 태그나 영상이면 ValueError.

        영상의 내용으로 기억해 파일을 옮기거나 이름을 바꿔도 남고, add_video_tag로 그 태그를 직접 붙이면 풀린다.
        """
        self._tags.dismiss_suggestion(tag_id, video_id)

    def attach_tag_to_videos(self, tag_id: int, video_ids: Iterable[int]) -> tuple[int, ...]:
        """여러 영상에 태그를 한 번에 붙이고 이번에 새로 붙은 영상 ID만 돌려준다.

        이미 붙은 영상, 없는 영상, 제외 영상은 건너뛴다. 자동 자막 규칙은 부르지 않고 제안 거절도 풀지 않는다. 없는 태그면 ValueError.
        """
        return self._tags.attach_videos(tag_id, video_ids)

    def detach_tag_from_videos(self, tag_id: int, video_ids: Iterable[int]) -> tuple[int, ...]:
        """일괄 부착을 되돌린다. attach_tag_to_videos가 돌려준 영상에서 태그를 떼고 실제로 뗀 영상 ID만 돌려준다.

        그 사이 이미 뗀 영상과 지운 태그는 건너뛰어 여러 번 불러도 결과가 같다.
        """
        return self._tags.detach_videos(tag_id, video_ids)

    def highlights_for_tag(self, tag_id: int) -> tuple[Highlight, ...]:
        return self._highlights.list_by_ids(self._tags.highlight_ids(tag_id))

    def update_highlight(self, highlight_id: int, *, start: float, end: float | None,
                         note: str) -> Highlight:
        return self._highlights.update(highlight_id, start=start, end=end, note=note)

    def delete_highlight(self, highlight_id: int) -> None:
        self._highlights.delete(highlight_id)

    def save_preview_highlight_unless_saved(self, preview: SearchPreview) -> Highlight | None:
        return self._highlights.add_range_unless_saved(preview.video_id, preview.highlight_start, preview.highlight_end)

    def delete_highlight_if_unchanged(self, highlight: Highlight) -> bool:
        return self._highlights.delete_if_unchanged(highlight)

    @property
    def open_highlight_start(self) -> float | None:
        return self._highlights.open_start

    def is_highlight_command(self, command: Command) -> bool:
        return (command.kind in self._highlight_commands
                or command.kind == CommandType.TOGGLE_REEL_REPEAT)

    def execute_highlight_command(self, command: Command) -> float | None:
        """하이라이트 명령을 적용하고, 탐색할 때만 목표 시각을 반환한다."""
        if command.kind == CommandType.TOGGLE_REEL_REPEAT:
            self._reel.toggle_repeat()
            return None
        if self.reel_playback is not None and command.kind in (
                CommandType.PREVIOUS_HIGHLIGHT, CommandType.NEXT_HIGHLIGHT):
            self._execute_reel_transition(
                lambda: self._reel.adjacent(forward=command.kind == CommandType.NEXT_HIGHLIGHT))
            return None
        handler = self._highlight_commands.get(command.kind)
        if handler is None:
            raise ValueError("하이라이트 명령이 아닙니다.")
        result = handler()
        return None if isinstance(result, Highlight) else result

    def add_watched_folder(self, path: Path) -> WatchedFolder:
        folder = self._library.add_watched_folder(path)
        self._update_folder_watch()
        return folder

    def watched_folders(self) -> tuple[WatchedFolder, ...]:
        return self._library.watched_folders()

    def remove_watched_folder(self, path: Path) -> None:
        self._library.remove_watched_folder(path)
        self._update_folder_watch()
        self._regroup()

    def create_folder_watch(self, on_batch_ready, *, watcher=None, **options):
        """감시 컨트롤러를 한 번 만든다. start/stop과 콜백 스레드 연결은 호출자 소유.

        콜백은 tuple[Path, ...]를 기존 검사 실행기에 enqueue해야 한다.
        실행기는 AppCore.scan(folders=folders)를 한 번 호출한다.
        clock/scheduler/snapshot 등은 FolderWatch에 주입할 수 있다.
        """
        from .folder_watch import FolderWatch
        if self._folder_watch is not None:
            raise RuntimeError("폴더 감시 컨트롤러가 이미 있습니다.")
        if watcher is None:
            from .folder_watch_adapter import WatchdogFolderWatcher
            watcher = WatchdogFolderWatcher()
        self._folder_watch = FolderWatch(
            self.settings, (folder.path for folder in self.watched_folders()),
            on_batch_ready, watcher=watcher, **options)
        return self._folder_watch

    def _update_folder_watch(self):
        if self._folder_watch is not None:
            try:
                self._folder_watch.set_folders(folder.path for folder in self.watched_folders())
            except Exception as error:
                # 영속 폴더 변경은 이미 성공했다. 감시 실패가 regroup/UI 응답을 막지 않는다.
                logging.getLogger(__name__).warning("감시 대상 갱신 실패: %s", error)

    def automatic_detection_enabled(self) -> bool:
        from .folder_watch import automatic_detection_enabled
        return automatic_detection_enabled(self.settings)

    def set_automatic_detection_enabled(self, enabled: bool) -> None:
        from .folder_watch import AUTOMATIC_DETECTION_KEY
        if not isinstance(enabled, bool):
            raise TypeError("자동 감지 설정은 bool이어야 합니다.")
        if self._folder_watch is None:
            self.settings.set(AUTOMATIC_DETECTION_KEY, enabled)
        else:
            self._folder_watch.set_enabled(enabled)

    def add_file(self, path: Path) -> ScanResult:
        result = self._library.add_file(path)
        self._thumbnail_backfill.retry_unavailable()
        self._regroup()
        return result

    def external_subtitles(self, video_id: int) -> tuple[ExternalSubtitleFile, ...]:
        """영상 옆에서 가져온 파일의 언어별 줄과 읽기 경고를 반환한다."""
        return self._library.external_subtitles.files(video_id)

    def external_subtitle_summaries(self, video_id: int) -> tuple[ExternalSubtitleFileSummary, ...]:
        """상세 화면에서 쓸 파일 이름·언어·줄 수·경고를 반환한다."""
        return self._library.external_subtitles.summaries(video_id)

    def reconnect_video(self, video_id: int, path: Path) -> None:
        self._library.reconnect_video(video_id, path)
        self._thumbnail_backfill.retry_unavailable()
        self._regroup()

    def rename_video(self, video_id: int, title: str) -> None:
        self._library.rename_video(video_id, title)

    def exclude_video(self, video_id: int) -> None:
        self._onscreen.cancel_reading(video_id)
        self._library.set_excluded(video_id, True)
        self._leave_onscreen_queue(video_id)

    def restore_video(self, video_id: int) -> None:
        self._library.set_excluded(video_id, False)
        self._thumbnail_backfill.retry_unavailable()

    def excluded_videos(self) -> tuple[Video, ...]:
        return self._library.videos(excluded=True)

    def duplicate_video_count(self) -> int:
        """복사본이 있는 영상(제외 영상은 뺌)의 수. duplicate_groups()의 길이와 같다."""
        return self._duplicates.count()

    def duplicate_groups(self) -> tuple[DuplicateGroup, ...]:
        """복사본이 있는 영상마다 위치와 비교할 정보를 묶는다. 확보할 수 있는 용량이 큰 순서다. 파일은 읽지 않는다."""
        return self._duplicates.groups(self.viewing_status_map(), self._translations.translated_video_ids)

    def near_duplicates(self, *, cancelled: Callable[[], bool] = lambda: False) -> NearDuplicates | None:
        """유사 중복 후보를 확보할 수 있는 용량이 큰 순서로 찾는다. 오래 걸릴 수 있어 화면 스레드가 아닌 곳에서 부른다.

        장면 색인이 끝난 영상만 보며 제외 영상과 파일 없음 영상은 뺀다. cancelled()가 참이 되면 None이다.
        """
        return self._near_duplicates.find(self.viewing_status_map(), self._translations.translated_video_ids, cancelled)

    def dismiss_near_duplicates(self, request: DismissalRequest) -> None:
        """다른 영상이라고 한 쌍을 저장해 유사 중복 후보로 다시 내지 않는다. 검사를 기다리지 않는다.

        영상의 내용으로 기억해 파일을 옮기거나 이름을 바꿔도 남는다. 없는 영상이 있으면 아무것도 저장하지 않고 ValueError.
        """
        self._near_duplicates.dismiss(request)

    def restore_near_duplicates(self, dismissed_at: str) -> None:
        """한 번의 무시(Dismissal.dismissed_at)를 해제한다. 그런 무시가 없으면 ValueError."""
        self._near_duplicates.restore(dismissed_at)

    def read_duplicate_codecs(self, *video_ids: int, cancellation) -> Iterator[CodecReading]:
        """이 영상들의 파일마다 코덱을 지금 파일에서 읽는다. 돌려준 반복자는 화면 스레드가 아닌 곳에서 돌린다.

        취소하면 남은 파일을 읽지 않고 끝난다. 바뀌지 않은 파일은 앞서 읽은 결과를 쓴다. 비교할 파일이 둘이 안 되면 ValueError.
        """
        return self._duplicates.read_codecs(video_ids, cancellation)

    def _is_playing(self, video_id: int) -> bool:
        session = self.playback.session
        return session is not None and session.video_id == video_id

    def clean_duplicates(self, request: CleanupRequest) -> CleanupResult:
        """확인받은 복사본을 휴지통으로 옮긴다. 파일을 읽고 옮기므로 화면 스레드가 아닌 곳에서 부른다.

        검사 중이거나 재생 중이거나 그룹·끊길 자막이 확인한 것과 다르면 아무것도 옮기지 않고 ValueError를 낸다. 파일마다의 실패는 결과에 담는다.
        """
        with self._between_scans():
            result = self._duplicates.clean(request)
            if result.moved:
                self._follow_moved_files(request.video_id)
            return result

    def preview_near_duplicate_cleanup(self, choice: NearCleanupChoice) -> NearCleanupPreview:
        """원본만 남기면 옮길 파일과 원본에 합칠 기록. 실제 정리와 같은 합치기를 해 보고 되돌리므로 바뀌는 것은 없다.

        제외했거나 파일 없음인 영상이 있으면 ValueError. DB 쓰기를 기다릴 수 있어 화면 스레드가 아닌 곳에서 부른다.
        """
        return self._near_duplicate_cleaner.preview(choice)

    def clean_near_duplicates(self, request: NearCleanupRequest) -> NearCleanupResult:
        """유사 중복 그룹에서 원본만 남긴다. 파일을 읽고 옮기므로 화면 스레드가 아닌 곳에서 부른다.

        버릴 영상마다 파일을 모두 휴지통으로 옮겼을 때만 그 기록을 원본에 합치고 제외한다. 검사 중이거나, 그룹의 영상이
        재생 중이거나, 원본의 파일을 쓸 수 없거나, 미리 본 것(NearCleanupPreview.token)과 다르면 파일을 옮기거나 기록을 합치지 않고 ValueError를 낸다.
        확인한 뒤 디스크의 외부 자막이 달라져 거절할 때만 그 자막 연결을 새로 읽은 대로 남긴다.
        """
        with self._between_scans():
            before_memberships = self._onscreen_series.memberships(), self._segments.memberships()
            result = self._near_duplicate_cleaner.clean(
                request, lambda video_id, records: self._follow_merge(video_id, request.choice.keep, records))
            if any(discard.files.moved for discard in result.discards):
                self._follow_moved_files(*request.choice.video_ids, before_memberships=before_memberships)
            return result

    @contextmanager
    def _between_scans(self) -> Iterator[None]:
        if not self._lock.acquire(blocking=False):
            raise ValueError("검사 중입니다. 검사가 끝난 뒤 정리하세요.")
        try:
            with self._ops_lock:
                previous = self._active_operation
                self._active_operation = "duplicate_cleanup"
            try:
                with self._library.location_lock():
                    yield
            finally:
                with self._ops_lock:
                    self._active_operation = previous
        finally:
            self._lock.release()

    def _settle_merged_queues(self, db, source: int, target: int, records: MergedRecords) -> None:
        self._subtitles.drop_request(db, source)
        if copied := records.copied(TRANSCRIPT):
            self._subtitles.drop_request(db, target)
            self._translations.continue_copied(db, target, TRANSCRIPT, copied.targets, copied.target_providers)
        if copied := records.copied(ONSCREEN):
            self._onscreen.settle_copied(db, target, self._clock().isoformat())
            self._translations.continue_copied(db, target, ONSCREEN, copied.targets, copied.target_providers)
            self._translations.request(target, automatic=True, connection=db, source=ONSCREEN)

    def _follow_merge(self, source: int, target: int, records: MergedRecords) -> None:
        try:
            for video_id in (source, target) if records.copied(TRANSCRIPT) else (source,):
                self._subtitles.remove(video_id)
                self._subtitle_queue.forget(video_id)
            if records.copied(TRANSCRIPT):
                self._translations.enqueue_eligible()
            if records.copied(ONSCREEN):
                self._onscreen.cancel_reading(target)
                self._subtitle_queue.forget(target, kind=ONSCREEN_SUBTITLE)
            self._leave_onscreen_queue(source)
        except sqlite3.Error:
            logging.getLogger(__name__).exception("합친 영상의 자막 대기열을 맞추지 못했습니다")

    def _leave_onscreen_queue(self, video_id: int) -> None:
        if self._onscreen.remove(video_id):
            self._subtitle_queue.forget(video_id, kind=ONSCREEN_SUBTITLE)

    def _follow_moved_files(self, *video_ids: int, before_memberships=None) -> None:
        try:
            for video_id in video_ids:
                self._duplicates.refresh_subtitles(video_id)
            self._regroup(before_memberships=before_memberships, membership_video_ids=video_ids)
        except (OSError, ValueError, sqlite3.Error):
            logging.getLogger(__name__).exception("정리한 영상의 자막 연결과 시리즈를 맞추지 못했습니다")

    @property
    def minimum_duration(self) -> float:
        return self._library.minimum_duration

    def set_minimum_duration(self, seconds: float) -> None:
        self._library.set_minimum_duration(seconds)

    def series(self) -> tuple[Series, ...]:
        """제외 영상은 감추고 파일 없음 영상은 포함한 표시·편집용 구성이다."""
        visible = {video.id for video in self.videos()}
        return tuple(replace(series, video_ids=tuple(vid for vid in series.video_ids if vid in visible))
                     for series in self._series.list())

    def audio_track_chooser(self, video_id: int) -> Callable[[tuple[AudioTrack, ...]], AudioTrack | None]:
        """파일을 연 뒤 엔진이 부를 음성 트랙 고르기. 직접 고른 기록, 없으면 시리즈 마지막 선택을 맞춘다.

        DB는 지금 읽어 두므로 돌려준 함수는 재생 엔진 스레드에서 불러도 된다.
        """
        series = self.series_for_video(video_id)
        choice, same_file = self._audio_tracks.preference(video_id, series.id if series else None)
        return lambda tracks: match_audio_track(tracks, choice, same_file=same_file)

    def remember_audio_track(self, video_id: int, track: AudioTrack) -> None:
        """고른 음성 트랙을 영상에 기억한다. 시리즈의 화이면 시리즈 마지막 선택도 함께 바꾼다."""
        series = self.series_for_video(video_id)
        self._audio_tracks.remember(video_id, AudioTrackChoice.of(track), series.id if series else None)

    def series_for_video(self, video_id: int) -> Series | None:
        return next((series for series in self.series() if video_id in series.video_ids), None)

    def create_series(self, name: str, video_ids: tuple[int, ...] = ()) -> Series:
        return self._edit_series(None, name, video_ids)

    def update_series(self, series_id: int, *, name: str, video_ids: tuple[int, ...]) -> Series:
        return self._edit_series(series_id, name, video_ids)

    def _edit_series(self, series_id, name, video_ids):
        excluded = {video.id for video in self.excluded_videos()}
        if excluded.intersection(video_ids):
            raise ValueError("제외된 영상은 되돌린 뒤 시리즈를 편집하세요.")
        before, segments = self._onscreen_series.memberships(), self._segments.memberships()
        edited = self._series.edit(series_id, name, video_ids, preserved_video_ids=excluded)
        self._onscreen_series.follow_membership(before)
        self._segments.follow_membership(segments)
        return next(series for series in self.series() if series.id == edited.id)

    def _regroup(self, *, before_memberships=None, membership_video_ids=()):
        """자동 묶기. 소속이 바뀌면 화면 자막 영역을 맞춘다: 시리즈에서 빠진 화는 직접 정함이 되고, 새로 들어온 화
        가운데 영역이 없는 화는 시리즈 영역을 받는다. 오프닝·엔딩 구간도 같다: 빠진 화는 받던 시리즈 구간을 직접
        정함으로 남긴다."""
        before, segments = self._onscreen_series.memberships(), self._segments.memberships()
        if before_memberships is not None:
            scoped = set(membership_video_ids)
            prior_onscreen, prior_segments = before_memberships
            before = (frozenset(pair for pair in before if pair[1] not in scoped)
                      | frozenset(pair for pair in prior_onscreen if pair[1] in scoped))
            segments = ({vid: value for vid, value in segments.items() if vid not in scoped}
                        | {vid: value for vid, value in prior_segments.items() if vid in scoped})
        self._series.regroup(self.videos() + self.excluded_videos())
        self._onscreen_series.follow_membership(before)
        self._segments.follow_membership(segments)

    def adjacent_video(self, video_id: int, visible_video_ids: tuple[int, ...], *, forward: bool) -> int | None:
        """시리즈 순서를 우선하고, 시리즈 밖에서는 재생을 시작한 목록 순서를 쓴다."""
        # 현재 재생 영상이 뒤늦게 제외돼도 원래 시리즈의 경계를 벗어나지 않는다.
        series = self._series.for_video(video_id)
        order = series.video_ids if series else tuple(visible_video_ids)
        playable = {video.id for video in self.videos() if not video.missing}
        order = tuple(vid for vid in order if vid == video_id or vid in playable)
        return adjacent_video(video_id, order, forward=forward)

    def execute_video_command(self, command: Command, visible_video_ids: tuple[int, ...]) -> int | None:
        """모아보기에서는 영상별 첫 하이라이트로, 일반 재생에서는 이전·다음 영상으로."""
        if command.kind not in (CommandType.PREVIOUS_VIDEO, CommandType.NEXT_VIDEO):
            raise ValueError("영상 이동 명령이 아닙니다.")
        forward = command.kind == CommandType.NEXT_VIDEO
        if self.reel_playback is not None:
            self._execute_reel_transition(lambda: self._reel.adjacent_video(forward=forward))
            return None
        if self.playback.session is None:
            return None
        state = self._random_continuous
        if state.enabled:
            from .random_play import is_candidate
            scope = state.scope
            videos = self.videos()
            candidates = self._random_video_candidates(
                video_ids=scope.video_ids if scope.kind == "list" else None,
                tag_ids=scope.tag_ids if scope.kind == "tags" else None, videos=videos)
            target, picked = state.move(forward=forward, candidates=candidates,
                                        playable={v.id for v in videos if is_candidate(v)},
                                        choice=self._random_choice)
            if picked:
                with _RANDOM_HISTORY_LOCK:
                    self._last_random_video_id = target
            return target
        order = state.source_ids if state.source_ids is not None else visible_video_ids
        return self.adjacent_video(self.playback.session.video_id, order, forward=forward)

    @property
    def random_continuous_enabled(self) -> bool:
        return self._random_continuous.enabled

    @property
    def random_continuous_scope(self) -> RandomPlayScope | None:
        """현재 범위의 불변 값. 꺼져 있으면 None이다."""
        return self._random_continuous.scope

    @property
    def playback_video_ids(self) -> tuple[int, ...]:
        """재생을 시작한 목록의 스냅숏. 범위 선택 화면에서도 이 목록을 쓴다."""
        return self._random_continuous.source_ids or ()

    @property
    def playback_source_name(self) -> str | None:
        """재생을 시작한 목록의 출처 이름(예: 현재 결과, 검색 결과). 진입점이 넘기지 않았으면 None."""
        return self._random_continuous.source_name

    def random_continuous_scope_label(self) -> ScopeLabel | None:
        """조작 줄에 보일 범위 이름(짧은 이름·툴팁 설명 포함). 꺼져 있으면 None이다. 지워진 태그는 이름에서 뺀다."""
        scope = self.random_continuous_scope
        if scope is None:
            return None
        from .random_continuous_play import scope_label
        names = {tag.id: tag.name for tag in self.tags()} if scope.kind == "tags" else {}
        return scope_label(scope, source_name=self.playback_source_name,
                           tag_names=tuple(names[tag_id] for tag_id in scope.tag_ids if tag_id in names))

    def random_scope_video_count(self, scope: RandomPlayScope) -> int:
        """범위의 무작위 재생 후보 수. 범위 고르기 화면이 후보 0인 범위를 막는 데 쓴다."""
        if not isinstance(scope, RandomPlayScope):
            raise ValueError("무작위 재생 범위가 올바르지 않습니다.")
        return self.random_video_count(video_ids=scope.video_ids if scope.kind == "list" else None,
                                       tag_ids=scope.tag_ids if scope.kind == "tags" else None)

    def set_random_continuous_enabled(self, enabled: bool) -> None:
        state = self._random_continuous
        if not enabled:
            state.disable()
        elif not state.enabled:
            session = self.playback.session
            if session is None or not session.record_viewing or self.reel_playback is not None:
                raise ValueError("일반 영상을 재생하는 동안에만 무작위 이어 재생을 켤 수 있습니다.")
            source = state.source_ids if state.source_ids is not None else (session.video_id,)
            state.enable(session.video_id, RandomPlayScope("list", source))

    def set_random_continuous_scope(self, scope: RandomPlayScope) -> None:
        """지금 영상·이동 기록·나온 영상은 유지하고 다음 선택 범위만 바꾼다."""
        if not self.random_continuous_enabled:
            raise ValueError("무작위 이어 재생을 먼저 켜세요.")
        if not isinstance(scope, RandomPlayScope):
            raise ValueError("무작위 재생 범위가 올바르지 않습니다.")
        self._random_continuous.scope = scope

    def take_random_continuous_notice(self) -> str | None:
        notice, self._random_continuous.notice = self._random_continuous.notice, None
        return notice

    def advance_random_if_due(self, session, *, eof: bool = False) -> int | None:
        """위치 보고 뒤 호출한다. 지난 영상의 EOF는 새 세션에 적용하지 않는다."""
        if eof and self.random_continuous_enabled and self.playback.session is session:
            return self.execute_video_command(Command(CommandType.NEXT_VIDEO), self.playback_video_ids)
        return None

    def end_playback(self) -> None:
        """목록 복귀·종료: 시청을 마감하고 일시적인 이어 재생 상태를 버린다."""
        self.playback.end()
        self._seek_previews.stop()
        self._random_continuous = RandomContinuousPlay()

    def scan(self, *, folders: Iterable[Path] | None = None) -> ScanResult:
        """감시 폴더 전체 또는 지정한 하위 폴더를 검사한다. 범위 밖 입력은 건너뛴다.

        `folders`에는 `watched_folders()`가 돌려준 경로 아래 폴더의 `Path` 목록을
        넘긴다. 밖이거나 감시 해제된 경로는 건너뛰고 로그만 남긴다. 단일 `str`이나
        `PathLike`를 그대로 넘기면 `TypeError`다.
        인자가 없으면 직접 추가한 위치도 확인한다. 빈 목록은 아무것도 검사하지 않는다.
        전체/지정 폴더 검사는 자동 자막 규칙 적용과 후처리까지 순서대로 실행한다.
        """
        with self._lock:
            with self._ops_lock:
                previous = self._active_operation
                self._active_operation = "scan"
            try:
                rules = self._auto_subtitle_rules.list()
                result = self._library.scan(
                    folders=folders, on_registered=lambda video_id: self._auto_subtitle_rules.apply(video_id, rules=rules))
                if folders is None or result.reconnected:
                    self._thumbnail_backfill.retry_unavailable()
                self._regroup()
                return result
            finally:
                with self._ops_lock:
                    self._active_operation = previous


    def videos(self) -> tuple[Video, ...]:
        return self._library.videos()

    def _random_video_candidates(
        self, *, video_ids: Iterable[int] | None = None, tag_ids: Iterable[int] | None = None,
        videos: tuple[Video, ...] | None = None,
    ) -> tuple[int, ...]:
        if video_ids is not None and tag_ids is not None:
            raise ValueError("영상 범위와 태그 범위 중 하나만 지정하세요.")
        selected_ids = None if video_ids is None else set(video_ids)
        if tag_ids is not None:
            selected_tags = set(tag_ids)
            selected_ids = {
                video_id for video_id, tags in self.video_tags_map().items()
                if any(tag.id in selected_tags for tag in tags)
            }
        from .random_play import is_candidate

        return tuple(
            video.id for video in (self.videos() if videos is None else videos)
            if is_candidate(video) and (selected_ids is None or video.id in selected_ids)
        )

    def random_video_count(
        self, *, video_ids: Iterable[int] | None = None, tag_ids: Iterable[int] | None = None,
    ) -> int:
        """무작위 선택 범위의 후보 수. 직전 선택은 빼지 않으며 선택 이력도 바꾸지 않는다.

        인자를 생략하면 전체, 빈 ID 목록이면 빈 범위다. 두 범위의 동시 지정은 거절한다.
        태그는 영상에 붙은 것만 OR로 센다. 없는 ID와 중복 ID는 무시한다.
        상태를 바꾸지 않으므로 검사(scan)가 쥔 잠금을 잡지 않는다.
        """
        return len(self._random_video_candidates(video_ids=video_ids, tag_ids=tag_ids))

    def random_tag_candidates(self, snapshot: LibrarySnapshot | None = None) -> dict[int, frozenset[int]]:
        """태그 ID별 무작위 재생 후보 영상 ID. 후보가 없는 태그는 싣지 않는다.

        고른 태그들의 random_video_count(tag_ids=...)는 이 집합들의 합집합 크기와 같다.
        snapshot(library_snapshot 결과)을 주면 DB를 다시 읽지 않고 그 조회 결과로 계산한다.
        태그를 바꿀 때마다 후보 수를 다시 묻지 않도록 태그 고르기 창이 한 번 받아 쓴다.
        """
        from .random_play import tag_candidates

        if snapshot is None:
            return tag_candidates(self.videos(), self.video_tags_map())
        return tag_candidates(snapshot.videos, snapshot.tags)

    def pick_random_video(
        self, *, video_ids: Iterable[int] | None = None, tag_ids: Iterable[int] | None = None,
        choice: Callable[[tuple[int, ...]], int] | None = None,
    ) -> int | None:
        """재생 없이 영상 ID만 고른다. 범위는 random_video_count와 같다.

        choice는 후보 ID 튜플에서 하나를 반환하는 난수 어댑터(random.Random.choice 등)다.
        기본은 random.choice이며 직전 선택은 이 AppCore에서 범위와 관계없이 기억한다.
        빈 범위는 None을 반환하고 직전 선택을 유지한다. 후보 하나는 반복할 수 있다.
        후보 계산은 검사(scan)가 쥔 잠금 밖에서 하고, 직전 선택만 별도 잠금으로 감싼다.
        """
        from .random_play import choose_video_id

        candidates = self._random_video_candidates(video_ids=video_ids, tag_ids=tag_ids)
        with _RANDOM_HISTORY_LOCK:
            selected = choose_video_id(
                candidates, previous_video_id=self._last_random_video_id,
                choice=self._random_choice if choice is None else choice,
            )
            if selected is not None:
                self._last_random_video_id = selected
            return selected

    def video(self, video_id: int) -> Video:
        return self._library.video(video_id)

    def playback_location(self, video_id: int) -> Location:
        return self._library.playback_location(video_id)

    def _start_viewing(self, video_id: int, position: float) -> Viewing:
        with self._connect() as db:
            row = db.execute("SELECT duration FROM videos WHERE id=?", (video_id,)).fetchone()
        if row is None:
            raise ValueError("영상이 없습니다.")
        return self._viewings.start(video_id, row[0], position)

    def save_viewings(self) -> None:
        self._viewings.save_due()

    def viewings(self, video_id: int) -> tuple[Viewing, ...]:
        return self._viewings.list(video_id)

    def viewing_status(self, video_id: int) -> ViewingStatus:
        return viewing_status(self.viewings(video_id), self._viewings.settings)

    def viewing_status_map(self) -> dict[int, ViewingStatus]:
        return self._viewings.status_map()

    def viewing_statistics(self, days: int, *, tz: tzinfo | None = None) -> ViewingStatistics:
        """ViewingStatistics 반환. 오늘 포함 7·30·90·365일, 기본은 시스템 로컬 시간대.

        테스트에서는 datetime.tzinfo를 tz로 주입한다. 날짜/시각은 ISO 문자열,
        시청 시간은 초이며 dataclasses.asdict 결과를 JSON으로 직렬화할 수 있다.
        """
        return StatisticsReader(self._connect, self._clock, self._viewings).period(days, tz=tz)

    def video_viewing_statistics(self) -> dict[int, VideoViewingStatistics]:
        """영상 ID → VideoViewingStatistics. 제외·파일 없음·시청 없는 영상도 포함한다.

        전체 기간을 일괄 조회하며 마지막 시청 시각에는 틀어보기도 포함한다.
        """
        return StatisticsReader(self._connect, self._clock, self._viewings).video_map()

    def statistics_dashboard(self, days: int, *, tz: tzinfo | None = None) -> StatisticsDashboard:
        """기간 통계·요일/시간대 활동과 현재 라이브러리 총량을 한 스냅샷으로 조회한다."""
        return StatisticsReader(self._connect, self._clock, self._viewings).dashboard(days, tz=tz)

    def resume_start(self, video_id: int) -> float:
        point = self.viewing_status(video_id).resume_point
        return max(0, point - self._viewings.settings.resume_rewind) if point is not None else 0

    def switch_to(self, video_id: int, *, start: float | None = None,
                  playback_video_ids: Iterable[int] | None = None,
                  random_scope: RandomPlayScope | None = None,
                  playback_source_name: str | None = None) -> float:
        """시청·열린 구간을 닫고 지정 장면 또는 이어볼 위치에서 시작한다.

        새 목록에서 시작할 때 playback_video_ids를 넘긴다. random_scope도 넘기면
        해당 범위의 무작위 이어 재생으로 시작한다. 둘 다 생략한 영상 이동은 현재 상태를 유지한다.
        playback_source_name은 새 목록의 출처 이름이며 범위 이름에 쓴다.
        """
        if random_scope is not None and not isinstance(random_scope, RandomPlayScope):
            raise ValueError("무작위 재생 범위가 올바르지 않습니다.")
        source = None if playback_video_ids is None else tuple(dict.fromkeys(playback_video_ids))
        self.playback_location(video_id)
        if start is not None:
            video = next(v for v in self.videos() if v.id == video_id)
            if not math.isfinite(start) or not 0 <= start <= video.duration:
                raise ValueError("시각은 0초 이상 영상 길이 이하여야 합니다.")
        self.playback.end()
        start = self.resume_start(video_id) if start is None else start
        self.playback.start(video_id, start)
        if playback_video_ids is not None or random_scope is not None:
            self._random_continuous = RandomContinuousPlay(source_ids=source if source is not None else (video_id,),
                                                           source_name=playback_source_name)
        if random_scope is not None:
            self._random_continuous.enable(video_id, random_scope)
        else:
            self._random_continuous.record(video_id)
        return start

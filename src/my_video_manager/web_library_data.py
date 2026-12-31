"""Qt 없는 웹 경계. TypedDict가 frontend/src/bridge-types.ts의 원본이다."""

from dataclasses import asdict
from typing import TypedDict
from urllib.parse import urlsplit

from .web_contract_types import GenerationData
from .web_external_subtitle_data import subtitle_file_data
from .translation_kind import translation_task
from .core import CommandType
from .key_display import display_keys
from .library_views import LibraryViewOptions, LibraryFolder, LibraryFolderCard, LibraryFolderResume, LibraryChip, matches_title_tags


class TagData(TypedDict):
    id: int
    name: str


class TagUsageData(TypedDict):
    """태그 고르기 목록 항목. key는 코어가 정규화한 검색용 이름이다."""
    id: int
    name: str
    key: str
    videoCount: int


class TagCandidatesData(TypedDict):
    """무작위 재생 태그 고르기용. 코어 규칙으로 거른 그 태그의 후보 영상 ID다."""
    id: int
    videoIds: list[int]


class VideoData(TypedDict):
    id: int
    title: str
    duration: float
    thumbnail: str | None
    missing: bool
    locationCount: int
    finished: bool
    abandoned: bool
    favorite: bool
    resumePoint: float | None
    stoppedPercent: float | None
    tags: list[TagData]
    series: str
    viewingCount: int
    watchedSeconds: float
    lastViewedAt: str | None
    # 수정한 날짜(ISO 시각). 파일 없음이거나 수정 시각을 모르면 없다. missing으로 둘을 구별한다.
    modifiedAt: str | None
    hasSubtitles: bool


class HighlightData(TypedDict):
    id: int
    start: float
    end: float | None
    note: str
    tags: list[TagData]


class ExternalSubtitleTrackData(TypedDict):
    language: str | None
    languageLabel: str
    languageClass: str
    lineCount: int


class ExternalSubtitleFileData(TypedDict):
    id: int
    name: str
    folderLabel: str | None
    warning: str | None
    subtitles: list[ExternalSubtitleTrackData]


class DetailsData(TypedDict):
    has_transcript: bool
    spoken_language: str | None
    original_lines: int
    translated_lines: int
    taskLabel: str
    subtitleLabel: str
    subtitle_state: str | None
    translation_state: str | None
    highlight_count: int
    no_speech: bool
    translation_skip_reason: str | None
    externalSubtitles: list[ExternalSubtitleFileData]


class LibraryKeyBindingsData(TypedDict):
    """라이브러리 화면에 보이는 현재 키 배치. randomPlay는 키가 없으면 빈 문자열이다."""
    randomPlay: str
    highlightGuidance: str


class SuggestionOfferData(TypedDict):
    """비슷한 영상 제안 배너. count는 제안 창에 보일 후보 수다."""
    tag: int
    name: str
    count: int


class LibraryData(GenerationData):
    # 카드 데이터는 일부만 담는다(#267). 스냅숏은 첫 화면의 카드, 밀어 보내는 갱신은 웹에 아직 알리지 않은 바뀐 카드다.
    # 나머지는 웹이 화면을 그린 뒤 videos 슬롯으로 나눠 받는다. staleIds는 바뀌었지만 담지 못한 카드로, 웹이 다시 받는다.
    videos: list[VideoData]
    staleIds: list[int]
    videoCount: int
    tags: list[TagUsageData]
    visibleIds: list[int]
    # 격자에서 영상 앞에 놓이는 폴더 카드. 영상 목록과 같은 응답에 담아, 새 폴더의 카드와 옛 폴더의 영상이 섞여 보이지 않게 한다.
    folderCards: list[LibraryFolderCard]
    folderResumes: list[LibraryFolderResume]
    # 고른 것은 영상 하나이거나 폴더 카드 하나다. 폴더 카드를 골랐으면 selectedId는 없고 selectedFolder가 그 폴더 ID다.
    selectedId: int | None
    selectedFolder: str | None
    preserveSelection: bool
    scanning: bool
    options: LibraryViewOptions
    folders: list[LibraryFolder]
    chips: list[LibraryChip]
    keyBindings: LibraryKeyBindingsData
    # 비슷한 영상 제안 배너. 알릴 것이 없으면 None이고, 뒤에서 찾은 결과는 librarySuggestionChanged로 따로 온다.
    suggestion: SuggestionOfferData | None


class LibraryVideosData(GenerationData):
    """videos 슬롯의 응답. 요청한 ID 중 라이브러리에 있는 영상의 카드만 담는다.
    세대는 스냅숏·밀어 보내는 갱신과 같은 차례다. 웹은 카드마다 더 새 세대의 내용만 반영한다."""
    videos: list[VideoData]


class LibraryEntryData(TypedDict):
    """웹이 처음 그리기 전에 받는 라이브러리 보기 조건(#267). 자리 표시를 저장된 카드 크기·칩·폴더 패널·폴더 위치 줄로 그린다."""
    options: LibraryViewOptions
    chips: list[LibraryChip]
    # 고른 폴더까지의 길(폴더 위치 줄). 첫 데이터 전이라 영상 수는 채우지 않는다.
    trail: list[LibraryFolder]


class VideoFoldersData(TypedDict):
    """videoFolders 슬롯의 응답. "폴더에서 보기"가 갈 수 있는 곳으로, 그 영상이 바로 든 폴더를 폴더 패널 순서로 담는다.
    위치가 여럿이면 여럿이다. 감시 폴더 밖의 위치는 직접 추가, 위치가 없으면 파일 없음 묶음이다."""
    folders: list[LibraryFolder]


def thumbnail_url(video_id, thumbnail) -> str | None:
    """영상 썸네일의 웹 주소. 썸네일이 없으면 None이다. thumbnail_video_id가 이 주소만 받는다."""
    if not thumbnail or not thumbnail.name:
        return None
    # 숫자 host는 Chromium이 IP로 정규화하므로 고정 host 아래에 ID를 둔다.
    return f"mvm-thumb://video/{video_id}" + ('?v=640' if thumbnail.name.endswith('.640.jpg') else '')


def snapshot_data(snapshot, subtitled_ids=frozenset()) -> list[VideoData]:
    series = {vid: f"{s.name} · {i + 1}/{len(s.video_ids)}"
              for s in snapshot.series for i, vid in enumerate(s.video_ids)}
    result = []
    for video in snapshot.videos:
        status = snapshot.statuses[video.id]
        statistics = snapshot.video_statistics.get(video.id)
        modified = video.modified_at
        result.append(VideoData(
            id=video.id, title=video.title, duration=video.duration,
            thumbnail=thumbnail_url(video.id, video.thumbnail),
            missing=video.missing, locationCount=len(video.locations),
            finished=status.finished, abandoned=status.abandoned, favorite=status.favorite,
            resumePoint=status.resume_point, stoppedPercent=status.stopped_percent,
            tags=[TagData(id=t.id, name=t.name) for t in snapshot.tags.get(video.id, ())],
            series=series.get(video.id, ""),
            viewingCount=statistics.viewing_count if statistics else 0,
            watchedSeconds=statistics.watched_seconds if statistics else 0,
            lastViewedAt=statistics.last_viewed_at if statistics else None,
            modifiedAt=modified.isoformat() if modified else None,
            hasSubtitles=video.id in subtitled_ids,
        ))
    return result


def tag_usage_data(usage) -> list[TagUsageData]:
    return [TagUsageData(id=u.tag.id, name=u.tag.name, key=u.key, videoCount=u.video_count) for u in usage]


def tag_candidates_data(candidates) -> list[TagCandidatesData]:
    return [TagCandidatesData(id=tag_id, videoIds=sorted(ids)) for tag_id, ids in sorted(candidates.items())]


def key_bindings_data(bindings) -> LibraryKeyBindingsData:
    """무작위 재생 ▾ 메뉴·툴팁과 상세 하이라이트 빈 화면에 쓸 키를 현재 키 배치에서 만든다."""
    keys = {row.command.kind: display_keys(row.keys) if row.keys else '' for row in bindings}
    marks = [key for key in (keys.get(CommandType.POINT_HIGHLIGHT), keys.get(CommandType.RANGE_HIGHLIGHT)) if key]
    guidance = (f'재생 중 {" 또는 ".join(marks)}로 기억할 장면을 남기세요.' if marks
                else '키 배치에서 하이라이트 키를 정하면 재생 중 기억할 장면을 남길 수 있습니다.')
    return LibraryKeyBindingsData(randomPlay=keys.get(CommandType.RANDOM_PLAY, ''), highlightGuidance=guidance)


def highlights_data(core, video_id) -> list[HighlightData]:
    tags = core.highlight_tags_map(video_id)
    return [HighlightData(id=h.id, start=h.start, end=h.end,
                          note=h.note.text if h.note else '',
                          tags=[TagData(id=t.id, name=t.name) for t in tags.get(h.id, ())])
            for h in core.highlights(video_id)]


def filter_ids(videos: list[VideoData], query: str, tag_id: int | None) -> list[int]:
    query = query.strip().casefold()
    return [v['id'] for v in videos if matches_title_tags(v['title'].casefold(),
            {t['id'] for t in v['tags']}, query, {tag_id} if tag_id is not None else set())]


def details_data(details, external_subtitles=()) -> DetailsData:
    task = translation_task(details.spoken_language)
    return DetailsData(**asdict(details), taskLabel=task.label, subtitleLabel=task.subtitle_label,
                       externalSubtitles=[subtitle_file_data(file) for file in external_subtitles])


def thumbnail_video_id(url: str) -> int | None:
    """ID만 받는다. URL 경로·포트·인증·쿼리·인코딩으로 파일을 지정할 수 없다."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    identifier = parsed.path.removeprefix('/')
    if (parsed.scheme != 'mvm-thumb' or parsed.netloc != 'video'
            or len(identifier) > 10 or not identifier.isascii() or not identifier.isdecimal()
            or parsed.query not in ('', 'v=640') or parsed.fragment):
        return None
    video_id = int(identifier)
    return video_id if 0 < video_id < 2**31 else None

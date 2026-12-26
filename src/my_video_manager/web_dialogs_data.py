"""대화상자에 필요한 값만 전달하는 웹 계약. 도메인 객체는 노출하지 않는다."""
from typing import TypedDict
from .web_library_data import TagCandidatesData, TagUsageData, thumbnail_url
from .web_translation_data import (TranslationApiCheckData, TranslationApiDraftData, TranslationApiSettingsData,
                                   TranslationCliData, TranslationGemmaData, TranslationGemmaDraftData,
                                   TranslationSelectionData, TranslationSettingsData)


class DialogRow(TypedDict):
    id: str
    title: str
    detail: str
    status: str
    start: float
    end: float | None


class SegmentValuesData(TypedDict):
    """구간 표시 창의 입력 한 종류. 시작·끝은 영상 시작 기준 초이고 빈 문자열이면 비운 칸이다.
    follow는 시리즈에 속한 화에서 이 종류가 시리즈 구간을 따르는지다(이 화만 저장할 때 그 화의 기록을 지운다)."""
    kind: str
    start: str
    end: str
    follow: bool


class SegmentRowData(TypedDict):
    """구간 표시 창이 종류마다 보이는 이름과 지금 적용된 구간의 출처(없으면 빈 문자열).
    series_start·series_end는 기록이 없을 때 쓰는 구간(챕터 구간, 없으면 시리즈 구간)을 이 화의 시각으로 푼 값이다(되돌리기가
    채운다. 없으면 빈 문자열)."""
    kind: str
    label: str
    origin: str
    series_start: str
    series_end: str
    # 기록을 지우고 따를 구간이 있을 때(시리즈에 속하거나 챕터 구간이 있음) 되돌리기 단추 이름. 없으면 빈 문자열이다.
    follow_label: str


class SuggestedVideoData(TypedDict):
    """비슷한 영상 제안의 후보 한 편. thumbnail은 라이브러리 카드와 같은 썸네일 주소다."""
    id: str
    title: str
    duration: float
    thumbnail: str | None
    missing: bool


class SuggestionsData(TypedDict):
    """비슷한 영상 제안. pending이면 뒤에서 찾는 중이고 progress가 그 문구다(찾는 동안 videos는 지난 결과에서 붙이거나 거절한 영상만 뺀 목록).
    empty는 지난 결과에 보일 후보가 없을 때의 안내(예시 부족·후보 없음), rule_note는 그 태그에 자동 자막 규칙이 있을 때의 한 줄이다.
    folder는 라이브러리에서 고른 폴더 이름(없으면 빈 문자열), folder_only는 후보를 그 폴더와 하위 폴더로 좁혔는지다."""
    pending: bool
    progress: str
    videos: list[SuggestedVideoData]
    empty: str
    rule_note: str
    folder: str
    folder_only: bool


class DialogValues(TypedDict):
    name: str
    text: str
    start: float
    end: float
    range: bool
    choice: str
    members: list[str]
    selections: list[TranslationSelectionData]
    # 화면 자막 영역의 "시리즈 전체에 적용" 선택지. 오프닝·엔딩 구간 표시 창에서는 적용 범위(켜면 시리즈 전체)다.
    series: bool
    # 오프닝·엔딩 구간 표시 창의 종류별 시작·끝과 자동 건너뛰기(시리즈에 속한 화는 시리즈 설정, 밖이면 영상 설정).
    segments: list[SegmentValuesData]
    auto_skip: bool
    # 번역 대화상자의 범용 API 입력.
    api: TranslationApiDraftData | None
    # 번역 대화상자의 Gemma 로컬 입력.
    gemma: TranslationGemmaDraftData | None


class DialogData(TypedDict):
    id: str
    kind: str
    title: str
    description: str
    rows: list[DialogRow]
    # 태그 편집에서 고를 수 있는 등록 태그 전체(붙은 영상 수가 많은 순). 붙은 태그는 rows이고 화면이 목록에서 뺀다.
    tags: list[TagUsageData]
    # 무작위 이어 재생 범위 고르기의 태그별 후보 영상 ID. 화면은 고른 태그의 합집합 크기만 센다.
    tag_candidates: list[TagCandidatesData]
    available: list[DialogRow]
    # 검수 화면이 더 보여 줄 SRT 저장(화면 자막·화면 번역 자막). id는 작업 이름, title은 단추 이름이다.
    exports: list[DialogRow]
    choices: list[DialogRow]
    values: DialogValues
    maximum: float
    locked: bool
    warning: str
    confirmation: str
    confirm_title: str
    confirm_destructive: bool
    translation: TranslationSettingsData | None
    translation_api: TranslationApiSettingsData | None
    # 이 창에서 연결을 확인한 적이 없으면 None이다.
    translation_api_check: TranslationApiCheckData | None
    # 번역 대화상자의 구독 CLI마다 하나. 다른 창에서는 비어 있다.
    translation_clis: list[TranslationCliData]
    # 번역 대화상자에서만 있다.
    translation_gemma: TranslationGemmaData | None
    information: str
    task_kind: str
    task_label: str
    subtitle_label: str
    short_label: str
    keep_reviewed: bool
    # 화면 자막 영역의 "시리즈 전체에 적용" 선택지 이름(시리즈에 속하지 않은 영상이면 빈 문자열이라 보이지 않는다)과
    # 선택지 아래 한 줄 안내. 오프닝·엔딩 구간 표시 창에서는 적용 범위 "시리즈 전체" 선택지 이름과 그 안내다.
    series_label: str
    series_note: str
    # 화면 자막 영역 고치기에서 선택지를 켰을 때 information 대신 보이는 시리즈 범위 안내(확인 창과 같은 문구·숫자).
    series_information: str
    # 자리만 바꾸기·다시 읽기를 고를 수 있을 때(move_language) 선택지를 켜면 대신 보이는 시리즈 범위 안내.
    series_move_information: str
    # 화면 자막 영역 고치기에서 자리만 바꾸기·다시 읽기를 고를 수 있는 읽을 언어(그 영역의 지금 언어). 읽은 적이 없는 영역이나
    # 새 영역이면 빈 문자열이다. 고른 언어가 이 값일 때만 두 단추가 보이고, 시리즈 전체에 적용이 꺼졌으면 move_information,
    # 켜졌으면 series_move_information이 보인다.
    move_language: str
    move_information: str
    # 오프닝·엔딩 구간 표시 창: 종류별 행과 "지금 위치" 단추가 쓸 지금 재생 위치(초). maximum은 영상 길이다.
    segments: list[SegmentRowData]
    position: float
    # 오프닝·엔딩 구간 표시 창의 자동 건너뛰기 선택지 이름(적용 범위 포함)과 그 아래 안내.
    auto_skip_label: str
    auto_skip_note: str
    # 비슷한 영상 제안 창에만 있다.
    suggestions: SuggestionsData | None


class TagUndoData(TypedDict):
    """방금 한 일괄 태그 부착의 되돌리기 안내. 되돌릴 수 있는 동안만 있다."""
    id: str
    message: str


class DialogSnapshot(TypedDict):
    dialog: DialogData | None
    # 태그 대화상자가 열려 있으면 그 안에, 대화상자가 없으면 셸 안내에 보인다.
    tag_undo: TagUndoData | None


def row(identifier, title, detail='', status='', start=0, end=None):
    return dict(id=str(identifier), title=title, detail=detail, status=status, start=start, end=end)


def suggested_video(video) -> SuggestedVideoData:
    return SuggestedVideoData(id=str(video.video_id), title=video.title, duration=video.duration,
                              thumbnail=thumbnail_url(video.video_id, video.thumbnail), missing=video.missing)


def values(**updates):
    return {**dict(name='', text='', start=0.0, end=0.0, range=False, choice='', members=[], selections=[], series=False,
                 segments=[], auto_skip=False, api=None, gemma=None), **updates}

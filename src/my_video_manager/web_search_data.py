"""검색 결과의 원문과 정규화 일치 구간을 웹에 전달한다."""
from typing import TypedDict

from .web_contract_types import GenerationData

from .scene_index import SCENE_RESULT_LIMIT, SceneIndexStatus
from .search import SOURCE_LABELS, SceneSearch
from .search_matching import match_spans
from .web_external_subtitle_data import language_label


class SearchTextData(TypedDict):
    text: str
    matched: bool


class SearchResultData(TypedDict):
    key: str
    videoId: int
    group: str  # 'text' 또는 'scene'
    score: float | None
    title: list[SearchTextData]
    source: str
    language: str | None
    languageLabel: str | None
    text: list[SearchTextData]
    start: float | None
    missing: bool


class SceneStatusData(TypedDict):
    line: str
    device: str  # 색인 중일 때 실제로 도는 장치('GPU' / 'CPU'). 그 밖에는 빈 글자
    deviceNotice: str  # 자동인데 GPU를 쓸 수 없어 CPU로 색인할 때의 안내
    failure: str
    running: bool
    indexed: int
    preparing: bool
    truncated: bool
    limit: int


class SearchData(GenerationData):
    query: str
    results: list[SearchResultData]
    resultsToken: int
    selectedIndex: int
    state: str
    truncated: bool
    error: str
    limit: int
    scenes: SceneStatusData


def matched_parts(text, query) -> list[SearchTextData]:
    parts, previous = [], 0
    for start, end in match_spans(text, query):
        parts.append(dict(text=text[previous:start], matched=False))
        parts.append(dict(text=text[start:end], matched=True))
        previous = end
    parts.append(dict(text=text[previous:], matched=False))
    return parts


def result_key(result) -> str:
    return f'{result.video_id}:{result.source}:{result.start}'


def result_data(result, query) -> SearchResultData:
    return dict(key=result_key(result), videoId=result.video_id, group='scene' if result.source == 'scene' else 'text',
                score=result.score, title=matched_parts(result.title, query),
                source=SOURCE_LABELS[result.source], text=matched_parts(result.text, query),
                language=result.language,
                languageLabel=language_label(result.language) if result.source == 'external' else None,
                start=result.start, missing=result.missing)


SCENE_DEVICE_LABELS = {'gpu': 'GPU', 'cpu': 'CPU'}
SCENE_GPU_FAILED_NOTICE = 'GPU를 쓸 수 없어 CPU로 진행 중'


def scene_status_data(status: SceneIndexStatus, scene: SceneSearch, *, preparing: bool, error: str) -> SceneStatusData:
    """검색 화면 아래의 장면 색인 한 줄. 진행 중이면 멈추기 단추를 함께 보인다."""
    remaining = f' · 남은 영상 {status.queued}개' if status.queued else ''
    if status.phase == 'checking':
        line = f'장면 색인을 시작하는 중…{remaining}'
    elif status.phase == 'download':
        line = f'장면 검색 모델 받는 중 {status.fraction:.0%}{remaining}'
    elif status.phase == 'waiting':
        line = f"재생하는 동안 장면 색인을 쉽니다: '{status.title}'{remaining}"
    elif status.phase == 'indexing':
        line = f"장면 색인 중: '{status.title}' {status.fraction:.0%}{remaining}"
    elif status.phase == 'error':
        line = status.message
    elif error:
        line = error
    elif preparing and scene.opening:
        line = '장면 검색 준비 중… 처음 한 번 몇 초 걸립니다.'
    else:
        line = f'장면 색인한 영상 {scene.indexed}개' if scene.indexed else ''
    indexing = status.phase == 'indexing'
    device = SCENE_DEVICE_LABELS.get(status.device, '') if indexing else ''
    notice = SCENE_GPU_FAILED_NOTICE if indexing and status.gpu_failed else ''
    return dict(line=line, device=device, deviceNotice=notice, failure=scene_failure_line(status.failures), running=status.running,
                indexed=scene.indexed, preparing=preparing, truncated=scene.truncated, limit=SCENE_RESULT_LIMIT)


def scene_failure_line(failures) -> str:
    if not failures:
        return ''
    last = failures[-1]
    name = f"'{last.title}'" if last.title else f'영상 {last.video_id}'
    return (f"장면을 색인하지 못한 영상 {len(failures)}개 · {name}: {last.message} · "
            "영상 메뉴의 '장면 색인 만들기'로 다시 시도할 수 있습니다.")

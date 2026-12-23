"""검색 결과의 원문과 정규화 일치 구간을 웹에 전달한다."""
from typing import TypedDict

from .web_contract_types import GenerationData

from .scene_index import SCENE_RESULT_LIMIT
from .search import SOURCE_LABELS
from .search_matching import match_spans
from .web_external_subtitle_data import language_label


class SearchTextData(TypedDict):
    text: str
    matched: bool


class SearchResultData(TypedDict):
    key: str  # 영상·출처·시각. 선택·재생 요청이 그 자리의 결과가 맞는지 확인하는 데 쓴다.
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
    failure: str
    running: bool
    indexed: int
    preparing: bool  # 지금 검색어의 장면을 아직 찾는 중(검색어 모델을 여는 중 포함)
    truncated: bool  # 닮은 장면이 limit보다 많아 잘랐다
    limit: int


class SearchData(GenerationData):
    query: str
    results: list[SearchResultData]
    resultsToken: int  # 결과 목록이 바뀔 때만 바뀐다. 선택·재생 요청에 함께 보낸다.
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


def scene_status_data(status, scene, *, preparing: bool, error: str) -> SceneStatusData:
    """검색 화면 아래의 장면 색인 한 줄. 진행 중이면 멈추기 단추를 함께 보인다.

    status는 색인 진행(SceneIndexStatus), scene은 뒤에서 끝난 장면 찾기의 상태(SceneSearch)다.
    """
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
        # 그냥 찾는 중인 것은 화면이 preparing으로 기다림 표시를 한다. 오래 걸리는 까닭이 있을 때만 여기에 적는다.
        line = '장면 검색 준비 중… 처음 한 번 몇 초 걸립니다.'
    else:
        line = f'장면 색인한 영상 {scene.indexed}개' if scene.indexed else ''
    return dict(line=line, failure=scene_failure_line(status.failures), running=status.running, indexed=scene.indexed,
                preparing=preparing, truncated=scene.truncated, limit=SCENE_RESULT_LIMIT)


def scene_failure_line(failures) -> str:
    """색인하지 못한 영상 수와 가장 최근 실패의 제목·까닭. 다시 색인을 요청하면 그 영상의 실패는 지워진다."""
    if not failures:
        return ''
    last = failures[-1]
    name = f"'{last.title}'" if last.title else f'영상 {last.video_id}'
    return (f"장면을 색인하지 못한 영상 {len(failures)}개 · {name}: {last.message} · "
            "영상 메뉴의 '장면 색인 만들기'로 다시 시도할 수 있습니다.")

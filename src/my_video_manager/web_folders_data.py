"""폴더 관리 화면의 공개 JSON 데이터."""
from typing import TypedDict

from .web_contract_types import GenerationData

from .external_subtitles import WARNING_PREFIX
from .library import ScanIssueKind
from .near_duplicate_cleanup import DiscardState
from .record_merge import RecordKind

# 따로 닫을 수 있는 검사 안내 묶음. summary는 등록 요약·알림 또는 검사 실패 문구다.
SCAN_NOTICE_GROUPS = ('failures', 'subtitleWarnings', 'summary')

class RestorableVideoData(TypedDict):
    id: int
    title: str
    missing: bool
    excluded: bool


class ScanIssueData(TypedDict):
    path: str
    message: str


class ScanReportData(TypedDict):
    """검사 안내. 안내는 코어가 정한 종류별로 나눠 넘긴다(실패는 오류, 외부 자막은 경고, 알림은 정보).

    revision은 보고가 바뀔 때마다 오르며, 닫기 요청이 그사이 온 새 결과를 닫지 않게 한다.
    dismissible은 끝난 검사의 결과라 묶음마다 닫을 수 있다는 뜻이다. 닫은 묶음은 비워서(요약은 빈 문구) 넘긴다.
    """
    revision: int
    dismissible: bool
    message: str
    failed: bool
    failures: list[ScanIssueData]
    subtitleWarnings: list[ScanIssueData]
    notes: list[ScanIssueData]


class CleanupVideoData(TypedDict):
    title: str
    message: str
    moved: list[str]
    failures: list[ScanIssueData]
    unrecorded: list[ScanIssueData]


class CleanupReportData(TypedDict):
    revision: int
    message: str
    moved: int
    movedBytes: int
    failures: list[ScanIssueData]
    videos: list[CleanupVideoData]
    error: str


class FoldersData(GenerationData):
    folders: list[str]
    excluded: list[RestorableVideoData]
    dismissed: list[RestorableVideoData]
    minimum: float
    scanning: bool
    report: ScanReportData
    automaticDetection: bool
    unwatched: list[str]
    watchStartFailed: bool
    duplicateCount: int
    libraryChange: int
    cleaning: bool
    cleanup: CleanupReportData | None


def scan_report_data(report, revision) -> ScanReportData:
    groups = {kind: [] for kind in ScanIssueKind}
    # 코어가 같은 경로의 같은 안내를 두 번 낼 수 있다(순회 오류와 저장된 위치 오류). 화면에는 한 번만 보이고 개수도 맞춘다.
    for kind, path, message in dict.fromkeys((issue.kind, str(issue.path), issue.message) for issue in report.issues):
        # 외부 자막 경고 목록 제목이 종류를 말하므로 상세 절과 같이 접두어를 뺀다.
        if kind is ScanIssueKind.SUBTITLE:
            message = message.removeprefix(WARNING_PREFIX)
        groups[kind].append(ScanIssueData(path=path, message=message))
    shown = {group: group not in report.dismissed for group in SCAN_NOTICE_GROUPS}
    return ScanReportData(
        revision=revision, dismissible=report.finished, failed=report.failed,
        message=report.message if shown['summary'] else '', notes=groups[ScanIssueKind.NOTE] if shown['summary'] else [],
        failures=groups[ScanIssueKind.FAILURE] if shown['failures'] else [],
        subtitleWarnings=groups[ScanIssueKind.SUBTITLE] if shown['subtitleWarnings'] else [])


def cleanup_report_data(report, revision) -> CleanupReportData:
    return CleanupReportData(
        revision=revision, message=report.message, moved=report.moved, movedBytes=report.moved_bytes, error=report.error,
        failures=_failures_data(report.failures),
        videos=[_cleanup_video_data(discard) for discard in report.discards
                if discard.state != DiscardState.MERGED or discard.changes])


def _cleanup_video_data(discard) -> CleanupVideoData:
    merged = discard.state == DiscardState.MERGED
    return CleanupVideoData(
        title=discard.title, message=_merged_differently(discard) if merged else _unmerged_message(discard),
        moved=[] if merged else [str(path) for path in discard.files.moved],
        failures=_failures_data(discard.files.failures), unrecorded=_failures_data(discard.files.unrecorded))


_RECORD_KINDS = {
    RecordKind.TAGS: ("태그", "개"), RecordKind.NEW_HIGHLIGHTS: ("새 하이라이트", "개"),
    RecordKind.ENRICHED_HIGHLIGHTS: ("보강한 하이라이트", "개"), RecordKind.VIEWINGS: ("시청 기록", "개"),
    RecordKind.TRANSCRIPT: ("원어 자막", "줄"), RecordKind.TRANSCRIPT_TRANSLATION: ("원어 자막의 번역", "줄"),
    RecordKind.ONSCREEN: ("화면 자막", "줄"), RecordKind.ONSCREEN_TRANSLATION: ("화면 자막의 번역", "줄"),
    RecordKind.SUBTITLE_SETTINGS: ("자막 싱크·용어집", "개")}


def _changes_text(changes) -> str:
    def text(change):
        label, unit = _RECORD_KINDS[change.kind]
        if change.expected == change.merged:
            return f"{label} 내용"
        return f"{label} {change.expected}{unit} → {change.merged}{unit}"
    return ", ".join(map(text, changes))


def _merged_differently(discard) -> str:
    return ("파일을 옮기는 동안 기록이 바뀌어 확인한 것과 다르게 합쳤습니다. 원본에 있던 기록은 지우지 않았습니다. "
            f"달라진 것: {_changes_text(discard.changes)}")


def _failures_data(failures) -> list[ScanIssueData]:
    return [ScanIssueData(path=str(failure.path), message=failure.reason) for failure in failures]


def _unmerged_message(discard) -> str:
    if discard.state == DiscardState.FILES_LEFT:
        first = "다시 검사하고 까닭을 해결한 뒤" if discard.files.unrecorded else "까닭을 해결한 뒤"
        return ("옮기지 못한 파일이 있어 합치지 않았습니다. 기록은 이 영상에 그대로 있습니다. "
                f"{first} 목록에서 다시 정리하면 남은 파일부터 이어서 옮깁니다.")
    if discard.state == DiscardState.NOT_MERGED:
        return (f"파일은 모두 옮겼지만 기록을 원본에 합치지 못했습니다({discard.error}). 기록은 이 영상에 그대로 있습니다. "
                "휴지통에서 파일을 되돌리고 다시 검사한 뒤 정리하세요.")
    changed = f" 달라진 것: {_changes_text(discard.changes)}" if discard.changes else ""
    return f"이 영상의 파일은 옮기지 않았습니다. {discard.error}{changed}"

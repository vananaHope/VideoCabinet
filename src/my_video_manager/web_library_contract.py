"""라이브러리 페이지 브리지 계약과 작업 목록."""

from types import MappingProxyType

from . import web_library_data
from .library_views import (CHOICES, FILTER_DEFAULTS, FOLDER_GROUPS, FOLDER_PANEL_WIDTH, FOLDER_RESUME_KINDS, LibraryViewOptions, default_options,
                            LibraryFolder, LibraryFolderCard, LibraryFolderResume, LibraryChipRange, LibraryChip)
from .web_contract_types import Argument, BridgeContract, Constant, TypeAlias

MENU_ACTIONS = MappingProxyType({
    'play': '재생', 'tags': '태그 편집', 'subtitles': '자막 만들기 / 원어 지정',
    'review': '자막 검수 / SRT 내보내기', 'scenes': '장면 색인 만들기', 'series': '시리즈 편집',
    'rename': '제목 변경', 'reconnect': '파일 다시 연결', 'exclude': '제외',
})
SCAN_LOCKED_ACTIONS = ('rename', 'reconnect', 'exclude')
# 폴더 메뉴(폴더 패널의 행, 격자의 폴더 카드)의 작업. 위치로 만든 폴더에만 있다. 직접 추가·파일 없음은 디스크의 폴더가 아니다.
FOLDER_ACTIONS = MappingProxyType({'open': 'Windows 탐색기에서 열기', 'copy': '위치 복사', 'rescan': '이 폴더 다시 검사'})

LIBRARY = BridgeContract(name='library', interface='LibraryBridge', slots={
    'ready': (), 'snapshot': (), 'videos': (Argument('ids', str, 'string'),),
    'filter': (Argument('query', str, 'string'), Argument('tag', int, 'number')),
    'view': (Argument('options', str, 'string'),),
    'select': (Argument('id', int, 'number'),), 'selectFolder': (Argument('folder', str, 'string'),), 'clearSelection': (), 'details': (Argument('id', int, 'number'),),
    'action': (Argument('name', str, 'Action'), Argument('id', int, 'number')),
    'folderAction': (Argument('name', str, 'LibraryFolderAction'), Argument('folder', str, 'string')),
    'resumeFolder': (Argument('folder', str, 'string'), Argument('video', int, 'number'), Argument('kind', str, 'LibraryFolderResumeKind')),
    'videoFolders': (Argument('id', int, 'number'),),
    'highlights': (Argument('videoId', int, 'number'),),
    'playHighlight': (Argument('videoId', int, 'number'), Argument('highlightId', int, 'number')),
    'editHighlight': (Argument('videoId', int, 'number'), Argument('highlightId', int, 'number')),
    'suggestSimilar': (Argument('tag', int, 'number'),), 'closeSuggestion': (Argument('tag', int, 'number'),),
    'randomPlay': (), 'randomPlayAll': (), 'randomTagCandidates': (), 'randomPlayTags': (Argument('tagIds', str, 'string'),),
}, signals={
    'thumbnailsChanged': str, 'libraryChanged': str, 'libraryDetailsChanged': int,
    'libraryFocusRequested': str, 'libraryError': str, 'libraryKeyBindingsChanged': str,
    'librarySuggestionChanged': str,
}, aliases=(TypeAlias('Action', tuple(MENU_ACTIONS)), TypeAlias('LibraryFolderAction', tuple(FOLDER_ACTIONS)),
            TypeAlias('LibraryFolderResumeKind', tuple(FOLDER_RESUME_KINDS))), constants=(
    Constant('actions', tuple(MENU_ACTIONS.items())),
    Constant('libraryFolderActions', tuple(FOLDER_ACTIONS.items())),
    Constant('scanLockedActions', SCAN_LOCKED_ACTIONS, 'readonly Action[]'),
    Constant('libraryChoices', CHOICES),
    Constant('libraryFilterDefaults', FILTER_DEFAULTS),
    # 첫 데이터가 오기 전 툴바를 같은 자리에 그릴 때 쓰는 기본 보기 조건(#260).
    Constant('libraryViewDefaults', default_options(), 'LibraryViewOptions'),
    Constant('folderPanelWidth', FOLDER_PANEL_WIDTH),
    # 위치로 만든 폴더가 아닌 묶음(폴더 ID → 이름). 하위 폴더가 없어 폴더 카드와 "하위 폴더 포함"이 없다.
    Constant('folderGroups', FOLDER_GROUPS),
    Constant('folderResumeKinds', FOLDER_RESUME_KINDS),
), data_types=(web_library_data.TagData, web_library_data.TagUsageData, web_library_data.TagCandidatesData, web_library_data.VideoData,
               LibraryViewOptions, LibraryFolder, LibraryFolderCard, LibraryFolderResume, LibraryChipRange, LibraryChip,
               web_library_data.ExternalSubtitleTrackData, web_library_data.ExternalSubtitleFileData,
               web_library_data.DetailsData, web_library_data.HighlightData, web_library_data.LibraryKeyBindingsData, web_library_data.SuggestionOfferData,
               web_library_data.LibraryData, web_library_data.LibraryVideosData, web_library_data.LibraryEntryData,
               web_library_data.VideoFoldersData))

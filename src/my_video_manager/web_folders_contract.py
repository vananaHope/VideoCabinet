"""폴더 관리 페이지 브리지 계약."""

from . import web_duplicates_data, web_folders_data, web_near_duplicates_data
from .web_contract_types import Argument, BridgeContract, TypeAlias

FOLDERS = BridgeContract(name='folders', interface='FoldersBridge', slots={
    'ready': (), 'snapshot': (),
    'action': (Argument('name', str, 'FolderAction'), Argument('target', str, 'string')),
    'setMinimum': (Argument('seconds', float, 'number'),),
    'dismissReport': (Argument('revision', int, 'number'), Argument('group', str, 'ScanNoticeGroup')),
    'duplicates': (),
    'expandDuplicate': (Argument('videoId', int, 'number'),), 'collapseDuplicate': (),
    'cleanDuplicate': (Argument('request', str, 'string'),),
    'dismissCleanup': (Argument('revision', int, 'number'),),
    'findNearDuplicates': (Argument('libraryChange', int, 'number'),), 'stopNearDuplicates': (),
    'expandNearDuplicate': (Argument('videoIds', str, 'string'),),
    'dismissNearDuplicates': (Argument('request', str, 'string'),),
    'restoreNearDuplicates': (Argument('dismissedAt', str, 'string'),),
    'previewNearCleanup': (Argument('choice', str, 'string'),), 'stopNearCleanupPreview': (),
    'cleanNearDuplicates': (Argument('request', str, 'string'),),
}, signals={'foldersChanged': str, 'foldersFocusRequested': str, 'foldersError': str, 'foldersCodecRead': str,
            'foldersNearDuplicatesFound': str, 'foldersNearDuplicatesSearching': bool,
            'foldersNearCleanupPreviewed': str},
    aliases=(TypeAlias('FolderAction', ('addFolder', 'removeFolder', 'scan', 'addFile',
                                       'restoreExcluded', 'restoreDismissed', 'manageTags')),
             TypeAlias('ScanNoticeGroup', web_folders_data.SCAN_NOTICE_GROUPS)),
    data_types=(web_folders_data.RestorableVideoData, web_folders_data.ScanIssueData,
                web_folders_data.ScanReportData, web_folders_data.CleanupVideoData,
                web_folders_data.CleanupReportData, web_folders_data.FoldersData,
                web_duplicates_data.FileLocationData, web_duplicates_data.DuplicateLocationData,
                web_duplicates_data.ComparedVideoData, web_duplicates_data.DuplicateGroupData,
                web_duplicates_data.DuplicatesData, web_duplicates_data.DuplicateCodecData,
                web_duplicates_data.DuplicateCleanupRequest, web_near_duplicates_data.NearDuplicateVideoData,
                web_near_duplicates_data.NearDuplicateGroupData, web_near_duplicates_data.DismissalData,
                web_near_duplicates_data.NearDuplicatesData, web_near_duplicates_data.NearDuplicateSearchData,
                web_near_duplicates_data.NearDuplicateDismissalRequest, web_near_duplicates_data.NearCleanupChoiceData,
                web_near_duplicates_data.NearCleanupRequestData, web_near_duplicates_data.MergedSubtitlesData,
                web_near_duplicates_data.MergedSeriesData,
                web_near_duplicates_data.NearCleanupPreviewData, web_near_duplicates_data.NearCleanupAnswerData))

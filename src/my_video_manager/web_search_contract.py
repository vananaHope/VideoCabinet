"""검색 페이지 브리지 계약."""

from . import web_search_data
from .web_contract_types import Argument, BridgeContract

PREVIEW_BOX = tuple(Argument(name, float, 'number') for name in ('left', 'top', 'width', 'height'))

SEARCH = BridgeContract(name='search', interface='SearchBridge', slots={
    'ready': (), 'snapshot': (), 'find': (Argument('query', str, 'string'),),
    'select': (Argument('key', str, 'string'),),
    'play': (Argument('key', str, 'string'),),
    'stopScenes': (),
    'preview': (Argument('run', int, 'number'), Argument('key', str, 'string'), *PREVIEW_BOX), 'placePreview': PREVIEW_BOX, 'stopPreview': (),
    'highlightPreview': (),
}, signals={'changed': str, 'focusRequested': str, 'error': str, 'previewClosed': int},
    data_types=(web_search_data.SearchTextData, web_search_data.SearchResultData, web_search_data.SceneStatusData,
                web_search_data.SearchData))

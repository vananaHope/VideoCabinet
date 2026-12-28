"""웹 셸 공통 브리지 계약."""

from . import web_shell_data, web_update_data
from .app_version import DISPLAY_NAME
from .web_contract_types import Argument, BridgeContract, Constant, GenerationData, TypeAlias
from .web_tabs import TABS

SHELL = BridgeContract(
    name='shell', interface='ShellBridge',
    slots={'ready': (), 'shellSnapshot': (), 'navigate': (Argument('tab', str, 'Tab'),),
           'returnReady': (Argument('token', int, 'number'),),
           'returnFailed': (Argument('token', int, 'number'),),
           'updateSnapshot': (),
           'updateChoice': (Argument('name', str, 'UpdateChoice'), Argument('version', str, 'string')),
           'updateAction': (Argument('name', str, 'UpdateAction'),), 'keyGuide': (),
           'undoHighlight': (Argument('id', str, 'string'),)},
    signals={'shellChanged': str, 'shellStatusChanged': str, 'shellFocusRequested': str,
             'shellPrepareReturn': int,
             'shellUpdateChanged': str, 'shellUpdateInstallChanged': str, 'shellKeyGuideRequested': str,
             'shellHighlightUndoChanged': str},
    aliases=(TypeAlias('Tab', tuple(name for name, _ in TABS)),
             TypeAlias('UpdateChoice', ('update', 'later', 'skip', 'unskip')),
             TypeAlias('UpdateAction', ('cancel', 'install', 'later', 'retry', 'dismiss'))),
    constants=(Constant('tabs', TABS), Constant('appName', DISPLAY_NAME)),
    # 페이지 상태 메시지의 공용 세대는 셸 계약에 한 번만 내보낸다(#265).
    data_types=(GenerationData, web_shell_data.HighlightUndoData, web_shell_data.ShellData, web_shell_data.ShellEntryData, web_shell_data.KeyGuideEntryData, web_shell_data.KeyGuideData,
                web_update_data.UpdateNoticeData, web_update_data.UpdateInstallResultData,
                web_update_data.UpdateInstallData, web_update_data.ShellUpdateData),
)

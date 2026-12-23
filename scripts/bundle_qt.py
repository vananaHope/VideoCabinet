"""Windows 설치판에서 직접 쓰는 Qt 바인딩과 SVG 플러그인."""

QT_MODULES = (
    'QtCore', 'QtGui', 'QtNetwork', 'QtQuickWidgets', 'QtSvg', 'QtWebChannel',
    'QtWebEngineCore', 'QtWebEngineWidgets', 'QtWidgets',
)
QT_BINARIES = tuple(path for module in QT_MODULES for path in (
    f'PySide6/{module}.pyd', f'PySide6/Qt6{module[2:]}.dll',
)) + (
    'PySide6/plugins/imageformats/qsvg.dll',
    'PySide6/plugins/iconengines/qsvgicon.dll',
)

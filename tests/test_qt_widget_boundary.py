"""단일 웹 셸(ADR-0004) 경계: Qt 위젯 클래스를 직접 정의·생성하는 모듈은 허용 목록뿐이다."""
import ast
from pathlib import Path

from PySide6 import QtWidgets

SOURCE = Path(__file__).resolve().parents[1] / "src" / "my_video_manager"
WIDGET_MODULES = {"PySide6.QtWidgets", "PySide6.QtWebEngineWidgets", "PySide6.QtQuickWidgets"}

ALLOWED = {
    "ui.py": "셸 창",
    "web_shell.py": "WebEngine 호스트",
    "web_page.py": "웹 페이지 컨트롤러의 QObject 소유권",
    "web_dialogs_host.py": "웹 대화상자 창",
    "playback_page.py": "재생",
    "playback_help.py": "재생",
    "highlight_ui.py": "재생",
    "segment_ui.py": "재생",
    "audio_controls.py": "재생",
    "onscreen_region_ui.py": "재생",
    "tray.py": "트레이",
    "__main__.py": "공용 경고",
    "backup_recovery.py": "공용 경고",
    "subtitle_controls.py": "공용 경고",
    "web_reel_page.py": "공용 경고",
    "library_operations.py": "파일 선택·공용 경고",
    "library_controls.py": "파일 선택",
    "web_backup.py": "파일 선택",
}


def is_widget(module, name):
    if module != "PySide6.QtWidgets":
        return True
    value = getattr(QtWidgets, name, None)
    return isinstance(value, type) and issubclass(value, QtWidgets.QWidget)


def widget_uses(tree):
    names, modules = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in WIDGET_MODULES:
            names |= {alias.asname or alias.name for alias in node.names if is_widget(node.module, alias.name)}
        elif isinstance(node, ast.ImportFrom) and node.module == "PySide6":
            modules |= {alias.asname or alias.name for alias in node.names if f"PySide6.{alias.name}" in WIDGET_MODULES}
        elif isinstance(node, ast.Import):
            modules |= {alias.asname or alias.name for alias in node.names if alias.name in WIDGET_MODULES}

    def widget(expression):
        if isinstance(expression, ast.Name) and expression.id in names:
            return expression.id
        if isinstance(expression, ast.Attribute):
            owner = expression.value
            if isinstance(owner, ast.Name) and owner.id in modules:
                return expression.attr
            return widget(owner)
        return None

    for node in ast.walk(tree):
        bases = node.bases if isinstance(node, ast.ClassDef) else [node.func] if isinstance(node, ast.Call) else []
        for base in bases:
            name = widget(base)
            if name:
                yield node.lineno, name


def test_qt_widgets_are_confined_to_allowed_modules():
    found = {}
    for source in sorted(SOURCE.rglob("*.py")):
        uses = list(widget_uses(ast.parse(source.read_text(encoding="utf-8-sig"))))
        if uses:
            found[source.relative_to(SOURCE).as_posix()] = uses
    unexpected = {module: uses for module, uses in found.items() if module not in ALLOWED}
    assert not unexpected, (
        "화면은 단일 웹 셸(ADR-0004)이다. 아래 모듈이 Qt 위젯 클래스를 직접 정의·생성한다(모듈: [(줄, 클래스)]): "
        f"{unexpected}. 화면이면 frontend/의 React 페이지·웹 대화상자로 만든다. 재생·트레이·공용 경고·파일 선택이라면 "
        "tests/test_qt_widget_boundary.py의 ALLOWED에 범주와 함께 더한다.")
    stale = sorted(set(ALLOWED) - set(found))
    assert not stale, f"ALLOWED의 {stale}는 이제 Qt 위젯을 쓰지 않는다. tests/test_qt_widget_boundary.py의 ALLOWED에서 뺀다."

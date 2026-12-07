"""단일 웹 셸(ADR-0004) 경계: Qt 위젯 클래스를 직접 정의·생성하는 모듈은 허용 목록뿐이다."""
import ast
import importlib
from pathlib import Path
from textwrap import dedent

from PySide6.QtWidgets import QWidget

SOURCE = Path(__file__).resolve().parents[1] / "src" / "my_video_manager"
WIDGET_MODULES = ("PySide6.QtWidgets", "PySide6.QtWebEngineWidgets", "PySide6.QtQuickWidgets")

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


def widget_class(dotted):
    """`PySide6.QtWidgets.QDialog.exec` 같은 완전 수식 이름이 가리키는 Qt 위젯 클래스 이름. 위젯이 아니면 None."""
    for module in WIDGET_MODULES:
        if dotted.startswith(module + "."):
            name = dotted[len(module) + 1:].split(".")[0]
            value = getattr(importlib.import_module(module), name, None)
            return name if isinstance(value, type) and issubclass(value, QWidget) else None
    return None


def widget_uses(tree):
    bindings = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bindings[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    bindings[root] = root
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                bindings[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def dotted(expression):
        if isinstance(expression, ast.Name):
            return bindings.get(expression.id)
        if isinstance(expression, ast.Attribute):
            owner = dotted(expression.value)
            return owner and f"{owner}.{expression.attr}"
        return None

    for node in ast.walk(tree):
        targets = node.bases if isinstance(node, ast.ClassDef) else [node.func] if isinstance(node, ast.Call) else []
        for target in targets:
            name = widget_class(dotted(target) or "")
            if name:
                yield node.lineno, name


def uses(source):
    return list(widget_uses(ast.parse(dedent(source))))


def test_fully_qualified_and_aliased_widgets_are_found():
    assert uses("""
        import PySide6.QtWidgets
        class Search(PySide6.QtWidgets.QDialog): pass
        PySide6.QtWidgets.QDialog()
        """) == [(3, "QDialog"), (4, "QDialog")]
    assert uses("""
        from PySide6.QtWidgets import QDialog as D
        class Search(D): pass
        """) == [(3, "QDialog")]
    assert uses("""
        import PySide6.QtWidgets as qtw
        from PySide6 import QtWidgets as widgets
        qtw.QMessageBox.warning(None, "x", "y")
        widgets.QLabel()
        """) == [(4, "QMessageBox"), (5, "QLabel")]


def test_non_widget_qt_classes_and_checks_are_not_widget_uses():
    assert uses("""
        from PySide6 import QtWidgets
        from PySide6 import QtWidgets as qtw
        from PySide6.QtWidgets import QApplication, QWidget
        QtWidgets.QVBoxLayout()
        qtw.QVBoxLayout()
        QApplication.instance()
        isinstance(object(), QWidget)
        """) == []


def test_qt_widgets_are_confined_to_allowed_modules():
    found = {}
    for source in sorted(SOURCE.rglob("*.py")):
        module_uses = list(widget_uses(ast.parse(source.read_text(encoding="utf-8-sig"))))
        if module_uses:
            found[source.relative_to(SOURCE).as_posix()] = module_uses
    unexpected = {module: module_uses for module, module_uses in found.items() if module not in ALLOWED}
    assert not unexpected, (
        "화면은 단일 웹 셸(ADR-0004)이다. 아래 모듈이 Qt 위젯 클래스를 직접 정의·생성한다(모듈: [(줄, 클래스)]): "
        f"{unexpected}. 화면이면 frontend/의 React 페이지·웹 대화상자로 만든다. 재생·트레이·공용 경고·파일 선택이라면 "
        "tests/test_qt_widget_boundary.py의 ALLOWED에 범주와 함께 더한다.")
    stale = sorted(set(ALLOWED) - set(found))
    assert not stale, f"ALLOWED의 {stale}는 이제 Qt 위젯을 쓰지 않는다. tests/test_qt_widget_boundary.py의 ALLOWED에서 뺀다."

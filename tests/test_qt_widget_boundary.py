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


class WidgetUses(ast.NodeVisitor):
    """어휘 스코프를 따라 이름을 완전 수식 이름으로 풀고, Qt 위젯 클래스를 상속·호출하는 줄을 모은다.

    스코프 값은 이름 → 완전 수식 이름(Qt와 무관한 바인딩이면 None)이다. 함수 본문은 바깥 스코프가 끝난 뒤
    그 최종 상태를 복사해 따로 돌고(호출 시점의 전역을 보므로), 클래스 본문의 이름은 메서드로 이어지지 않는다.
    """

    def __init__(self):
        self.found = []
        self.scope = {}
        self.closure = self.scope
        self.pending = []

    def run(self, tree):
        self.visit(tree)
        while self.pending:
            function, outer = self.pending.pop(0)
            self.scope = self.closure = dict(outer)
            self.bind_arguments(function.args)
            for statement in function.body:
                self.visit(statement)
        return self.found

    def dotted(self, expression):
        if isinstance(expression, ast.Name):
            return self.scope.get(expression.id)
        if isinstance(expression, ast.Attribute):
            owner = self.dotted(expression.value)
            return owner and f"{owner}.{expression.attr}"
        return None

    def record(self, node, target):
        name = widget_class(self.dotted(target) or "")
        if name:
            self.found.append((node.lineno, name))

    def bind(self, target, value=None):
        if isinstance(target, ast.Name):
            self.scope[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self.bind(element)
        elif isinstance(target, ast.Starred):
            self.bind(target.value)

    def bind_arguments(self, arguments):
        for argument in arguments.posonlyargs + arguments.args + arguments.kwonlyargs + [arguments.vararg, arguments.kwarg]:
            if argument is not None:
                self.scope[argument.arg] = None

    def visit_Import(self, node):
        for alias in node.names:
            if alias.asname:
                self.scope[alias.asname] = alias.name
            else:
                root = alias.name.split(".")[0]
                self.scope[root] = root

    def visit_ImportFrom(self, node):
        for alias in node.names:
            module = node.module if node.level == 0 else None
            self.scope[alias.asname or alias.name] = module and f"{module}.{alias.name}"

    def visit_Assign(self, node):
        self.visit(node.value)
        for target in node.targets:
            self.visit(target)
            self.bind(target, self.dotted(node.value))

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            self.bind(node.target, self.dotted(node.value))

    def visit_AugAssign(self, node):
        self.visit(node.value)
        self.bind(node.target)

    def visit_NamedExpr(self, node):
        self.visit(node.value)
        self.bind(node.target, self.dotted(node.value))

    def visit_For(self, node):
        self.visit(node.iter)
        self.bind(node.target)
        for statement in node.body + node.orelse:
            self.visit(statement)

    visit_AsyncFor = visit_For

    def visit_withitem(self, node):
        self.visit(node.context_expr)
        if node.optional_vars is not None:
            self.bind(node.optional_vars)

    def visit_ExceptHandler(self, node):
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self.scope[node.name] = None
        for statement in node.body:
            self.visit(statement)

    def visit_Delete(self, node):
        for target in node.targets:
            self.bind(target)

    def visit_Call(self, node):
        self.record(node, node.func)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        for expression in node.decorator_list + node.args.defaults + [d for d in node.args.kw_defaults if d]:
            self.visit(expression)
        self.scope[node.name] = None
        self.pending.append((node, self.closure))

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        for expression in node.args.defaults + [d for d in node.args.kw_defaults if d]:
            self.visit(expression)
        saved = self.scope
        self.scope = dict(saved)
        self.bind_arguments(node.args)
        self.visit(node.body)
        self.scope = saved

    def visit_ClassDef(self, node):
        for expression in node.decorator_list + node.bases + [keyword.value for keyword in node.keywords]:
            self.visit(expression)
        for base in node.bases:
            self.record(node, base)
        saved = self.scope
        self.scope = dict(saved)
        for statement in node.body:
            self.visit(statement)
        self.scope = saved
        self.scope[node.name] = None

    def visit_comprehension_scope(self, node):
        saved = self.scope
        self.scope = dict(saved)
        for generator in node.generators:
            self.visit(generator.iter)
            self.bind(generator.target)
            for condition in generator.ifs:
                self.visit(condition)
        for field in ("elt", "key", "value"):
            if getattr(node, field, None) is not None:
                self.visit(getattr(node, field))
        self.scope = saved

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_comprehension_scope


def widget_uses(tree):
    return WidgetUses().run(tree)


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


def test_bindings_follow_lexical_scopes():
    assert uses("""
        def dialog():
            from PySide6.QtWidgets import QDialog as D
            return D()
        def path():
            from pathlib import Path as D
            return D()
        """) == [(4, "QDialog")]
    assert sorted(uses("""
        from PySide6.QtWidgets import QDialog as D
        def f(D, *args, key=None, **options): return D()
        def g(*D): return D()
        def h(x, /, *, D): return D()
        lambda D: D()
        [D() for D in ()]
        class Holder:
            D = int
            def method(self): return D()
        D()
        """)) == [(10, "QDialog"), (11, "QDialog")]
    assert uses("""
        from PySide6.QtWidgets import QDialog
        D = QDialog
        def later(): return D()
        D = int
        """) == []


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

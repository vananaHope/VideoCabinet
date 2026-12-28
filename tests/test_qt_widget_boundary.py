"""단일 웹 셸(ADR-0004) 경계: Qt 위젯 클래스를 직접 정의·생성하는 모듈은 허용 목록뿐이다."""
import ast
import importlib
from pathlib import Path
from textwrap import dedent

from PySide6.QtWidgets import QWidget

SOURCE = Path(__file__).resolve().parents[1] / "src" / "my_video_manager"
WIDGET_MODULES = ("PySide6.QtWidgets", "PySide6.QtWebEngineWidgets", "PySide6.QtQuickWidgets")
WIDGET_PATH_DEPTH = 3
LOOP_PASS_LIMIT = 100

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
    "web_search_preview.py": "재생",
    "tray.py": "트레이",
    "__main__.py": "공용 경고",
    "backup_recovery.py": "공용 경고",
    "subtitle_controls.py": "공용 경고",
    "web_reel_page.py": "공용 경고",
    "library_operations.py": "파일 선택·공용 경고",
    "library_controls.py": "파일 선택",
    "web_backup.py": "파일 선택",
}


def attribute_path(owner, attr):
    """`owner.attr`를 Qt 경로로 넓힌다. PySide6 밖이면 None, 위젯 클래스 이름 뒤로는 더 늘리지 않는다."""
    if owner != "PySide6" and not owner.startswith("PySide6."):
        return None
    return owner if owner.count(".") + 1 >= WIDGET_PATH_DEPTH else f"{owner}.{attr}"


def widget_class(dotted):
    """`PySide6.QtWidgets.QDialog.exec` 같은 완전 수식 이름이 가리키는 Qt 위젯 클래스 이름. 위젯이 아니면 None."""
    for module in WIDGET_MODULES:
        if dotted.startswith(module + "."):
            name = dotted[len(module) + 1:].split(".")[0]
            value = getattr(importlib.import_module(module), name, None)
            return name if isinstance(value, type) and issubclass(value, QWidget) else None
    return None


NOTHING = frozenset()


def merged(*scopes):
    """여러 흐름의 스코프를 이름마다 가능한 대상의 합집합으로 합친다."""
    result = {}
    for scope in scopes:
        for name, targets in scope.items():
            result[name] = result.get(name, NOTHING) | targets
    return result


class WidgetUses(ast.NodeVisitor):
    """어휘 스코프와 분기를 따라 이름을 완전 수식 이름으로 풀고, Qt 위젯 클래스를 상속·호출하는 줄을 모은다.

    스코프 값은 이름 → 그 자리에서 가능한 완전 수식 이름들의 집합(Qt와 무관하면 빈 집합)이다. 분기·반복·try는
    갈래마다 스코프를 복사해 돌고 끝에서 합친다. 함수·lambda 본문은 바깥 스코프가 끝난 뒤 그 최종 상태를 복사해
    따로 돌고(호출 시점의 전역을 보므로), 클래스 본문의 이름은 그 안의 함수·lambda·컴프리헨션·클래스로 이어지지 않는다.
    """

    def __init__(self):
        self.found = set()
        self.scope = self.function_scope = self.closure = {}
        self.frame = 0
        self.frames = 0
        self.walrus = None
        self.observers = []
        self.pending = []
        self.queued = set()

    def run(self, tree):
        self.visit(tree)
        while self.pending:
            function, outer = self.pending.pop(0)
            self.enter_frame(dict(outer))
            self.bind_arguments(function.args)
            self.visit_all(function.body if isinstance(function.body, list) else [function.body])
        return sorted(self.found)

    def enter_frame(self, scope):
        self.scope = self.function_scope = self.closure = scope
        self.frames += 1
        self.frame = self.frames

    def visit_all(self, statements):
        for statement in statements:
            self.visit(statement)

    def dotted(self, expression):
        if isinstance(expression, ast.Name):
            return self.scope.get(expression.id, NOTHING)
        if isinstance(expression, ast.Attribute):
            paths = (attribute_path(owner, expression.attr) for owner in self.dotted(expression.value))
            return frozenset(path for path in paths if path)
        if isinstance(expression, ast.IfExp):
            return self.dotted(expression.body) | self.dotted(expression.orelse)
        if isinstance(expression, ast.BoolOp):
            return frozenset().union(*map(self.dotted, expression.values))
        if isinstance(expression, ast.NamedExpr):
            return self.dotted(expression.value)
        return NOTHING

    def record(self, node, target):
        for dotted in self.dotted(target):
            name = widget_class(dotted)
            if name:
                self.found.add((node.lineno, name))

    def assign(self, name, targets=NOTHING, scope=None, frame=None):
        scope, frame = (self.scope, self.frame) if scope is None else (scope, frame)
        scope[name] = targets
        for observed_frame, seen in self.observers:
            if observed_frame == frame:
                seen[name] = seen.get(name, NOTHING) | targets

    def bind(self, target, targets=NOTHING):
        if isinstance(target, ast.Name):
            self.assign(target.id, targets)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self.bind(element)
        elif isinstance(target, ast.Starred):
            self.bind(target.value)

    def bind_arguments(self, arguments):
        for argument in arguments.posonlyargs + arguments.args + arguments.kwonlyargs + [arguments.vararg, arguments.kwarg]:
            if argument is not None:
                self.assign(argument.arg)

    def branch(self, start, action):
        """start 스코프의 사본에서 action을 돌려 (끝 스코프, 도중에 이 스코프의 이름에 묶인 모든 대상)을 돌려준다."""
        saved, outer = self.scope, self.function_scope
        self.scope = dict(start)
        if outer is saved:
            self.function_scope = self.scope
        seen = {}
        self.observers.append((self.frame, seen))
        try:
            action()
            return self.scope, seen
        finally:
            self.observers.pop()
            self.scope, self.function_scope = saved, outer

    def commit(self, scope):
        self.scope.clear()
        self.scope.update(scope)

    def visit_Import(self, node):
        for alias in node.names:
            if alias.asname:
                self.assign(alias.asname, frozenset({alias.name}))
            else:
                root = alias.name.split(".")[0]
                self.assign(root, frozenset({root}))

    def visit_ImportFrom(self, node):
        for alias in node.names:
            module = node.module if node.level == 0 else None
            self.assign(alias.asname or alias.name, frozenset({f"{module}.{alias.name}"}) if module else NOTHING)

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
        targets = self.dotted(node.value)
        self.assign(node.target.id, targets)
        if self.walrus is not None:
            scope, frame = self.walrus
            self.assign(node.target.id, scope.get(node.target.id, NOTHING) | targets, scope, frame)

    def visit_ExceptHandler(self, node):
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self.assign(node.name)
        self.visit_all(node.body)
        if node.name:
            self.assign(node.name)

    def visit_Delete(self, node):
        for target in node.targets:
            self.bind(target)

    def visit_Call(self, node):
        self.record(node, node.func)
        self.generic_visit(node)

    def visit_If(self, node):
        self.visit(node.test)
        body, _ = self.branch(self.scope, lambda: self.visit_all(node.body))
        orelse, _ = self.branch(self.scope, lambda: self.visit_all(node.orelse))
        self.commit(merged(body, orelse))

    def visit_IfExp(self, node):
        self.visit(node.test)
        body, _ = self.branch(self.scope, lambda: self.visit(node.body))
        orelse, _ = self.branch(self.scope, lambda: self.visit(node.orelse))
        self.commit(merged(body, orelse))

    def visit_BoolOp(self, node):
        self.visit(node.values[0])
        for value in node.values[1:]:
            end, _ = self.branch(self.scope, lambda value=value: self.visit(value))
            self.commit(merged(self.scope, end))

    def loop(self, start, node):
        """반복 본문은 0번 이상 돈다: 본문 어디서 묶인 대상이든 다음 바퀴의 시작에 닿을 때까지 넓힌다."""
        entry = dict(self.scope)
        for _ in range(LOOP_PASS_LIMIT):
            _, seen = self.branch(entry, lambda: (start(), self.visit_all(node.body)))
            widened = merged(entry, seen)
            if widened == entry:
                break
            entry = widened
        else:
            raise AssertionError(f"반복문 분석이 {LOOP_PASS_LIMIT}바퀴 안에 고정점에 닿지 않았다(줄 {node.lineno}).")
        orelse, _ = self.branch(entry, lambda: self.visit_all(node.orelse))
        self.commit(merged(entry, orelse))

    def visit_For(self, node):
        self.visit(node.iter)
        self.loop(lambda: (self.visit(node.target), self.bind(node.target)), node)

    visit_AsyncFor = visit_For

    def visit_While(self, node):
        self.loop(lambda: self.visit(node.test), node)

    def visit_Try(self, node):
        """except·finally는 try 본문 어디서든 들어올 수 있다: 본문 도중에 묶인 모든 대상이 닿는다."""
        entry = dict(self.scope)
        body, raised = self.branch(entry, lambda: self.visit_all(node.body))
        caught = merged(entry, raised)
        ends = [self.branch(body, lambda: self.visit_all(node.orelse))]
        ends += [self.branch(caught, lambda handler=handler: self.visit(handler)) for handler in node.handlers]
        completed = merged(*(end for end, _ in ends))
        if node.finalbody:
            completed, _ = self.branch(merged(caught, completed, *(seen for _, seen in ends)),
                                       lambda: self.visit_all(node.finalbody))
        self.commit(completed)

    visit_TryStar = visit_Try

    def visit_With(self, node):
        """문맥 관리자가 예외를 삼키면 본문 도중의 상태로 빠져나온다."""
        entry = dict(self.scope)
        _, seen = self.branch(entry, lambda: (self.visit_all(node.items), self.visit_all(node.body)))
        self.commit(merged(entry, seen))

    visit_AsyncWith = visit_With

    def visit_Match(self, node):
        self.visit(node.subject)
        entry = dict(self.scope)
        ends = [entry]
        for case in node.cases:
            end, _ = self.branch(entry, lambda case=case: (
                self.visit(case.pattern), case.guard and self.visit(case.guard), self.visit_all(case.body)))
            ends.append(end)
        self.commit(merged(*ends))

    def visit_capture(self, node):
        self.generic_visit(node)
        name = getattr(node, "name", None) or getattr(node, "rest", None)
        if name:
            self.assign(name)

    visit_MatchAs = visit_MatchStar = visit_MatchMapping = visit_capture

    def visit_withitem(self, node):
        self.visit(node.context_expr)
        if node.optional_vars is not None:
            self.bind(node.optional_vars)

    def defer(self, node):
        if node not in self.queued:
            self.queued.add(node)
            self.pending.append((node, self.closure))

    def visit_FunctionDef(self, node):
        self.visit_all(node.decorator_list + node.args.defaults + [d for d in node.args.kw_defaults if d])
        self.assign(node.name)
        self.defer(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        self.visit_all(node.args.defaults + [d for d in node.args.kw_defaults if d])
        self.defer(node)

    def visit_ClassDef(self, node):
        self.visit_all(node.decorator_list + node.bases + [keyword.value for keyword in node.keywords])
        for base in node.bases:
            self.record(node, base)
        saved, frame = self.scope, self.frame
        self.scope = dict(self.function_scope)
        self.frames += 1
        self.frame = self.frames
        self.visit_all(node.body)
        self.scope, self.frame = saved, frame
        self.assign(node.name)

    def visit_comprehension_scope(self, node):
        """첫 반복 대상만 바깥(클래스 본문이면 클래스) 스코프에서 평가하고, 나머지는 클래스를 건너뛴 스코프에서 돈다."""
        first = node.generators[0]
        self.visit(first.iter)
        saved = (self.scope, self.function_scope, self.closure, self.frame, self.walrus)
        if self.walrus is None:
            self.walrus = (self.function_scope, self.frame if self.scope is self.function_scope else None)
        self.enter_frame(dict(self.function_scope))
        for generator in node.generators:
            if generator is not first:
                self.visit(generator.iter)
            self.bind(generator.target)
            self.visit_all(generator.ifs)
        for field in ("elt", "key", "value"):
            if getattr(node, field, None) is not None:
                self.visit(getattr(node, field))
        self.scope, self.function_scope, self.closure, self.frame, self.walrus = saved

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


def test_a_name_bound_differently_on_branches_keeps_every_target():
    header = "from PySide6.QtWidgets import QDialog\n"
    found = {
        "if": "if cond:\n    factory = QDialog\nelse:\n    factory = int\nfactory()\n",
        "조건식": "factory = QDialog if cond else int\nfactory()\n",
        "and": "factory = QDialog\ncond and (factory := int)\nfactory()\n",
        "try 도중": "try:\n    factory = QDialog\n    load()\n    factory = int\nexcept OSError:\n    factory()\n",
        "finally": "factory = int\ntry:\n    factory = QDialog\n    load()\n    factory = int\nfinally:\n    factory()\n",
        "for 다음 바퀴": "factory = int\nfor _ in items:\n    factory()\n    factory = QDialog\n",
        "for 0바퀴": "factory = QDialog\nfor _ in items:\n    factory = int\nfactory()\n",
        "while": "factory = int\nwhile cond:\n    factory()\n    factory = QDialog\n",
        "with 예외 삼킴": "factory = QDialog\nwith suppress(OSError):\n    load()\n    factory = int\nfactory()\n",
        "match": "match value:\n    case 1:\n        factory = QDialog\n    case _:\n        factory = int\nfactory()\n",
        "match 불일치": "factory = QDialog\nmatch value:\n    case 1:\n        factory = int\nfactory()\n",
        "함수 안 if": "def build():\n    if cond:\n        factory = QDialog\n    else:\n        factory = int\n    return factory()\n",
    }
    for name, source in found.items():
        assert [found_name for _, found_name in uses(header + source)] == ["QDialog"], name
    assert uses(header + "if cond:\n    factory = int\nelse:\n    factory = str\nfactory()\n") == []
    assert uses(header + "factory = QDialog\nfactory = int\nfactory()\n") == []
    assert uses(header + "try:\n    load()\nexcept OSError:\n    factory = int\n    factory()\n") == []
    assert uses(header + "for factory in items:\n    factory()\n") == []


def test_attribute_chains_walked_in_a_loop_stay_finite():
    assert uses("from logging import root as logger\nwhile logger:\n    logger = logger.parent\n") == []
    assert uses("""
        from PySide6.QtWidgets import QDialog as node
        while node:
            node = node.parent.parent
        node()
        """) == [(5, "QDialog")]


def test_functions_and_comprehensions_in_a_class_body_skip_class_names():
    assert uses("""
        from PySide6.QtWidgets import QDialog
        class C:
            QDialog = int
            fn = lambda: QDialog()
        """) == [(5, "QDialog")]
    assert uses("""
        from PySide6.QtWidgets import QDialog
        class C:
            QDialog = int
            dialogs = [QDialog() for _ in range(1)]
            async def make(self): return QDialog()
        """) == [(5, "QDialog"), (6, "QDialog")]
    assert uses("""
        from PySide6.QtWidgets import QDialog
        class C:
            QDialog = int
            sizes = [size for size in QDialog()]
            later = QDialog()
        """) == []
    assert uses("""
        from PySide6.QtWidgets import QDialog
        class Outer:
            QDialog = int
            class Inner:
                made = QDialog()
        """) == [(6, "QDialog")]
    assert uses("""
        from PySide6.QtWidgets import QDialog
        def build():
            QDialog = int
            return lambda: QDialog()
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

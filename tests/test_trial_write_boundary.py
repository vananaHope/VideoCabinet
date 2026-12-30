"""ADR-0014 경계: 기록이 바뀌었는지는 읽어서 견준다. 쓰기 잠금을 쥐고 해 본 뒤 되돌리는 곳은 기준선뿐이다."""
import ast
from collections import defaultdict
from pathlib import Path
import re
from textwrap import dedent
from typing import NamedTuple

SOURCE = Path(__file__).resolve().parents[1] / "src" / "my_video_manager"
WRITE_LOCK = re.compile(r"(?:^|;)\s*BEGIN\s+(?:IMMEDIATE|EXCLUSIVE)\b")
UNDO = re.compile(r"(?:^|;)\s*(?:ROLLBACK|SAVEPOINT)\b")

BASELINE = {
    ("library.py", "migrate_library"): (2, "마이그레이션이 실패하면 되돌림"),
    ("near_duplicate_cleanup.py", "NearDuplicateCleaner.preview"): (2, "확인 창에 보일 합칠 건수를 셈"),
    ("near_duplicate_cleanup.py", "_undone"): (1, "읽기와 건수 세기를 끝냄"),
}


class Mark(NamedTuple):
    line: int
    shape: str


def trial_writes(source) -> dict[str, list[Mark]]:
    trials, own_locks = defaultdict(list), defaultdict(list)

    def visit(node, scope, executing):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = (*scope, node.name)
        function = ".".join(scope) or "<module>"
        if isinstance(node, ast.Call):
            method = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            executing = method in ("execute", "executescript")
            if method == "rollback" and not node.args and not node.keywords:
                trials[function].append(Mark(node.lineno, "rollback()"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            sql = node.value.upper() if executing else node.value
            if UNDO.search(sql):
                trials[function].append(Mark(node.lineno, "되돌리는 SQL"))
            if WRITE_LOCK.search(sql):
                if executing:
                    own_locks[function].append(Mark(node.lineno, "쓰기 잠금"))
                else:
                    trials[function].append(Mark(node.lineno, "도우미에 넘긴 쓰기 잠금"))
        for child in ast.iter_child_nodes(node):
            visit(child, scope, executing)

    visit(ast.parse(source), (), False)
    return {function: sorted(marks + own_locks[function]) for function, marks in trials.items()}


def shapes(source):
    return {function: [mark.shape for mark in marks] for function, marks in trial_writes(dedent(source)).items()}


def test_trial_merges_that_were_removed_before_are_found():
    assert shapes("""
        class Cleaner:
            def _trial_merges(self, db, video_id):
                db.execute("SAVEPOINT one_video")
                try:
                    return merge_records(db, video_id)
                finally:
                    db.execute("ROLLBACK TO one_video")
            def _confirmed(self, request):
                with self._connect() as db, _undone(db, "BEGIN IMMEDIATE"):
                    return _group(db, request.choice)
        def _undone(db):
            db.execute("begin immediate")
            try:
                yield
            finally:
                db.rollback()
        """) == {"Cleaner._trial_merges": ["되돌리는 SQL", "되돌리는 SQL"],
                 "Cleaner._confirmed": ["도우미에 넘긴 쓰기 잠금"],
                 "_undone": ["쓰기 잠금", "rollback()"]}


def test_reads_and_commits_are_not_trial_merges():
    assert shapes("""
        def read(connect):
            with connect() as db, _undone(db, "BEGIN"):
                return merge_inputs(source_records(db, 2, {}), target_records(db, 1))
        def merge(connect, deadline):
            with connect() as db:
                deadline.retry(lambda: db.execute("BEGIN IMMEDIATE"))
        def go_back(clis, action):
            return clis.rollback("codex") if action == "rollback" else None
        """) == {}


def test_trial_merges_stay_within_the_baseline():
    found = {(path.relative_to(SOURCE).as_posix(), function): marks for path in sorted(SOURCE.rglob("*.py"))
             for function, marks in trial_writes(path.read_text(encoding="utf-8-sig")).items()}
    allowed = {place: count for place, (count, _) in BASELINE.items()}
    grown = [f"src/my_video_manager/{module}:{mark.line} {function}: {mark.shape}"
             for (module, function), marks in found.items() if len(marks) > allowed.get((module, function), 0)
             for mark in marks]
    assert not grown, "\n".join((
        "쓰기 잠금을 쥐고 해 본 뒤 되돌리는 코드가 기준선보다 늘었다.", *grown,
        "합칠 기록이 바뀌었는지는 BEGIN으로 연 읽기에서 record_inputs.py의 source_records()·target_records()로 읽어 "
        "merge_inputs()로 견준다. 쓰기 잠금은 커밋하는 NearDuplicateCleaner._merge에서만 쥔다.",
        "확인과 이동 사이의 틈을 막으려는 것이라면 docs/adr/0014-safe-trash-and-exclude-for-duplicate-cleanup.md의 "
        "'경계'가 받아들인 틈인지 먼저 본다.",
        "합치기와 상관없는 되돌리기라면 tests/test_trial_write_boundary.py의 BASELINE에 수와 까닭을 더한다."))
    shrunk = {place: len(found.get(place, ())) for place, count in allowed.items() if len(found.get(place, ())) < count}
    assert not shrunk, f"되돌리는 코드가 줄었다. tests/test_trial_write_boundary.py의 BASELINE을 지금 수로 낮춘다: {shrunk}"

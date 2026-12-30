"""ADR-0014 경계: 기록이 바뀌었는지는 읽어서 견준다. 쓰기 잠금을 쥐고 해 본 뒤 되돌리는 곳은 기준선뿐이다."""
import ast
from collections import defaultdict
from pathlib import Path
import re
from textwrap import dedent
from typing import NamedTuple

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src" / "my_video_manager"
WRITE_LOCK = re.compile(r"(?:^|;)\s*BEGIN\s+(?:IMMEDIATE|EXCLUSIVE)\b", re.IGNORECASE)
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
            if UNDO.search(node.value.upper() if executing else node.value):
                trials[function].append(Mark(node.lineno, "되돌리는 SQL"))
            if WRITE_LOCK.search(node.value):
                if executing:
                    own_locks[function].append(Mark(node.lineno, "쓰기 잠금"))
                else:
                    trials[function].append(Mark(node.lineno, "execute 밖에 쓴 쓰기 잠금 SQL"))
        for child in ast.iter_child_nodes(node):
            visit(child, scope, executing)

    visit(ast.parse(source), (), False)
    return {function: sorted(marks + own_locks[function]) for function, marks in trials.items()}


def grown(found, allowed):
    return [f"src/my_video_manager/{module}:{mark.line} {function}: {mark.shape}"
            for (module, function), marks in found.items() if len(marks) > allowed.get((module, function), 0)
            for mark in marks]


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
                 "Cleaner._confirmed": ["execute 밖에 쓴 쓰기 잠금 SQL"],
                 "_undone": ["쓰기 잠금", "rollback()"]}


@pytest.mark.parametrize("sql", ["begin immediate", "BeGiN EXCLUSIVE"])
def test_a_write_lock_outside_execute_is_found_in_any_letter_case(sql):
    assert shapes(f"""
        LOCK = "{sql}"
        def read(db):
            with _undone(db, "{sql}"):
                return _group(db)
        """) == {"<module>": ["execute 밖에 쓴 쓰기 잠금 SQL"], "read": ["execute 밖에 쓴 쓰기 잠금 SQL"]}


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


def test_only_more_than_the_baseline_is_reported():
    marks = [Mark(1, "rollback()"), Mark(2, "rollback()")]
    lines = ["src/my_video_manager/a.py:1 undo: rollback()", "src/my_video_manager/a.py:2 undo: rollback()"]
    assert [grown({("a.py", "undo"): marks}, allowed) for allowed in ({}, {("a.py", "undo"): 1})] == [lines, lines]
    assert [grown({("a.py", "undo"): marks}, {("a.py", "undo"): count}) for count in (2, 3)] == [[], []]
    assert grown({}, {("a.py", "undo"): 1}) == []


def test_trial_merges_stay_within_the_baseline():
    found = {(path.relative_to(SOURCE).as_posix(), function): marks for path in sorted(SOURCE.rglob("*.py"))
             for function, marks in trial_writes(path.read_text(encoding="utf-8-sig")).items()}
    more = grown(found, {place: count for place, (count, _) in BASELINE.items()})
    assert not more, "\n".join((
        "쓰기 잠금을 쥐고 해 본 뒤 되돌리는 코드가 기준선보다 늘었다.", *more,
        "합칠 기록이 바뀌었는지는 BEGIN으로 연 읽기에서 record_inputs.py의 source_records()·target_records()로 읽어 "
        "merge_inputs()로 견준다. 쓰기 잠금은 커밋하는 NearDuplicateCleaner._merge에서만 쥔다.",
        "확인과 이동 사이의 틈을 막으려는 것이라면 docs/adr/0014-safe-trash-and-exclude-for-duplicate-cleanup.md의 "
        "'경계'가 받아들인 틈인지 먼저 본다.",
        "합치기와 상관없다면 쓰기 잠금 SQL은 execute에 바로 쓰고, 되돌리기는 tests/test_trial_write_boundary.py의 BASELINE에 "
        "수와 까닭을 더한다."))

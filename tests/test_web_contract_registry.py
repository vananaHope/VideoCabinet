"""페이지별 계약 파일과 union 병합 등록부가 병렬 페이지 추가를 충돌 없이 합치는지 검증한다."""
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from my_video_manager.web_contract import CONTRACTS, TABS

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = 'src/my_video_manager'
REGISTRIES = (f'{PACKAGE}/web_contract.py', f'{PACKAGE}/web_tabs.py')


def test_each_contract_lives_in_its_own_page_file():
    for contract in CONTRACTS:
        module = importlib.import_module(f'my_video_manager.web_{contract.name}_contract')
        assert getattr(module, contract.name.upper()) is contract


def git(repo, *args):
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_TEMPLATE_DIR': ''}
    result = subprocess.run(
        ['git', '-c', 'user.name=test', '-c', 'user.email=test@example.com',
         '-c', 'core.autocrlf=false', '-c', 'commit.gpgsign=false', '-c', 'merge.ff=true',
         '-c', 'core.hooksPath=', '-c', 'init.templateDir=', *args],
        cwd=repo, env=env, capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def add_page(repo, name):
    """새 페이지 PR이 하는 그대로 계약 파일 하나와 등록부 두 곳에 한 줄씩 더한다."""
    package = repo / PACKAGE
    (package / f'web_{name}_contract.py').write_text(
        'from .web_contract_types import BridgeContract\n\n'
        f"{name.upper()} = BridgeContract(name='{name}', interface='{name.title()}Bridge')\n", encoding='utf-8')
    registry = package / 'web_contract.py'
    lines = registry.read_text(encoding='utf-8').splitlines(keepends=True)
    last_import = max(index for index, line in enumerate(lines) if line.startswith('from .web_'))
    lines.insert(last_import + 1, f'from .web_{name}_contract import {name.upper()}\n')
    lines.insert(len(lines) - 1 - lines[::-1].index(')\n'), f'    {name.upper()},\n')
    registry.write_text(''.join(lines), encoding='utf-8')
    tabs = package / 'web_tabs.py'
    lines = tabs.read_text(encoding='utf-8').splitlines(keepends=True)
    lines.insert(len(lines) - 1 - lines[::-1].index(')\n'), f"    ('{name}', '{name}'),\n")
    tabs.write_text(''.join(lines), encoding='utf-8')
    assert git(repo, 'checkout', '-q', '-b', name, 'main').returncode == 0
    assert git(repo, 'add', f'{PACKAGE}/web_{name}_contract.py', *REGISTRIES).returncode == 0
    assert git(repo, 'commit', '-q', '-m', name).returncode == 0
    assert git(repo, 'checkout', '-q', 'main').returncode == 0


def test_parallel_new_pages_merge_without_conflict(tmp_path):
    if shutil.which('git') is None:
        pytest.skip('git이 없습니다.')
    repo = tmp_path / 'repo'
    shutil.copytree(ROOT / PACKAGE, repo / PACKAGE, ignore=shutil.ignore_patterns('__pycache__', 'web'))
    shutil.copy(ROOT / '.gitattributes', repo / '.gitattributes')
    assert git(repo, 'init', '-q', '-b', 'main').returncode == 0
    # 등록부만 추적해 병합 결과를 보고, 나머지 패키지는 import용으로만 둔다.
    assert git(repo, 'add', '.gitattributes', *REGISTRIES).returncode == 0
    assert git(repo, 'commit', '-q', '-m', 'base').returncode == 0
    add_page(repo, 'alpha')
    add_page(repo, 'beta')
    assert git(repo, 'checkout', '-q', 'alpha').returncode == 0
    merged = git(repo, 'merge', '--no-edit', 'beta')
    assert merged.returncode == 0, merged.stdout + merged.stderr
    assert git(repo, 'diff', '--name-only', '--diff-filter=U').stdout == ''
    script = ('import json; from my_video_manager import web_contract; '
              'print(json.dumps([web_contract.__file__, [c.name for c in web_contract.CONTRACTS], '
              '[t for t, _ in web_contract.TABS]]))')
    result = subprocess.run([sys.executable, '-c', script], cwd=repo / 'src',
                            capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
    module, names, tabs = json.loads(result.stdout)
    assert Path(module).is_relative_to(repo)
    assert names == [contract.name for contract in CONTRACTS] + ['alpha', 'beta']
    assert tabs == [tab for tab, _ in TABS] + ['alpha', 'beta']


UNION_FILES = sorted(line.split()[0] for line in (ROOT / '.gitattributes').read_text(encoding='utf-8').splitlines()
                     if 'merge=union' in line.split())
ONE_ENTRY = ('merge=union은 양쪽 브랜치의 줄을 그대로 합치므로 등록 항목은 한 줄에 하나만 둔다. '
             '여러 줄 항목은 한 줄로 합치고, 한 줄에 모인 항목은 줄을 나누고, 마지막 항목까지 항목마다 같은 줄 끝에 쉼표를 두고'
             '(쉼표가 없거나 다음 줄로 떨어지면 양쪽 추가가 합쳐질 때 구분자가 빠진다), 중복 키가 조용히 덮어써지는 dict는 '
             '튜플로 바꾼다.')


def entry_violations(entries, opening, closing):
    """괄호 안 항목들(각 항목은 줄 번호 집합)이 한 줄씩 자기 줄에 있는지 본다."""
    for lines in entries:
        others = [line for other in entries if other is not lines for line in other]
        if len(lines) > 1:
            yield min(lines), '항목이 여러 줄이다'
        elif lines & {opening, closing}:
            yield min(lines), '항목이 괄호와 같은 줄에 있다'
        elif lines & set(others):
            yield min(lines), '한 줄에 항목이 둘 이상이다'


def python_union_violations(source):
    import ast
    import io
    import tokenize
    lines = source.splitlines()
    commas = [token.start for token in tokenize.generate_tokens(io.StringIO(source).readline)
              if token.type == tokenize.OP and token.string == ',']

    def position(lineno, byte_offset):
        return lineno, len(lines[lineno - 1].encode('utf-8')[:byte_offset].decode('utf-8'))

    for node in ast.parse(source).body:
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node.lineno != node.end_lineno:
            yield node.lineno, 'import가 여러 줄이다'
        value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
        if isinstance(value, ast.Dict):
            yield node.lineno, 'dict 등록부다'
        if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
            entries = [set(range(element.lineno, element.end_lineno + 1)) for element in value.elts]
            yield from entry_violations(entries, value.lineno, value.end_lineno)
            container_end = position(value.end_lineno, value.end_col_offset)
            for element in value.elts:
                end = position(element.end_lineno, element.end_col_offset)
                comma = next((comma for comma in commas if end <= comma < container_end), None)
                if comma is None:
                    yield element.lineno, '마지막 항목 뒤 쉼표가 없다'
                elif comma[0] != element.end_lineno:
                    yield comma[0], '항목을 닫는 쉼표가 항목과 다른 줄에 있다'


TS_TOKEN = re.compile(r"""(?P<space>\s+)|(?P<comment>//[^\n]*|/\*.*?\*/)
    |(?P<string>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)
    |(?P<word>[A-Za-z_$][\w$]*|\d[\w.]*)|(?P<punct>.)""", re.S | re.X)


def typescript_tokens(source):
    line = 1
    for match in TS_TOKEN.finditer(source):
        if match.lastgroup not in ('space', 'comment'):
            yield match.group(), match.lastgroup, line
        line += match.group().count('\n')


def typescript_union_violations(source):
    tokens = list(typescript_tokens(source))
    index = 0
    while index < len(tokens):
        text, _, line = tokens[index]
        if text == 'import':
            end = index + 1
            while end < len(tokens) and tokens[end][1] != 'string':
                end += 1
            if end + 1 < len(tokens) and tokens[end + 1][0] == ';':
                end += 1
            if {token[2] for token in tokens[index:end + 1]} != {line}:
                yield line, 'import가 여러 줄이다'
            index = end + 1
            continue
        before = index - 1
        while before >= 0 and tokens[before][0] == '(':
            before -= 1
        if text in ('{', '[') and before >= 0 and tokens[before][0] in ('=', 'default'):
            closing, depth, entries, entry = {'{': '}', '[': ']'}[text], 0, [], set()
            for end in range(index + 1, len(tokens)):
                inner, _, inner_line = tokens[end]
                if depth == 0 and inner == closing:
                    break
                if depth == 0 and inner == ',':
                    if entry and max(entry) != inner_line:
                        yield inner_line, '항목을 닫는 쉼표가 항목과 다른 줄에 있다'
                    entries.append(entry)
                    entry = set()
                    continue
                depth += (inner in ('{', '[', '(')) - (inner in ('}', ']', ')'))
                entry.add(inner_line)
            if entry:
                entries.append(entry)
                yield min(entry), '마지막 항목 뒤 쉼표가 없다'
            yield from entry_violations(entries, line, tokens[end][2])
            index = end + 1
            continue
        index += 1


def test_union_parsers_catch_entries_sharing_a_line_and_allow_normal_syntax():
    assert list(python_union_violations("TABS: tuple = (A, B)\n"))
    assert list(python_union_violations("TABS: tuple = (\n    A,\n    B,\n)\n")) == []
    assert list(python_union_violations("TABS = (\n    ('a',\n     'A'),\n)\n"))
    assert list(typescript_union_violations('export const pages = { a: A, b: B }\n'))
    assert list(typescript_union_violations('export const pages = {\n  a: A, b: B,\n}\n'))
    assert list(typescript_union_violations('export const pages = {\n  a:\n    A,\n}\n'))
    assert list(typescript_union_violations('import {\n  a,\n} from "./a"\n'))
    assert list(typescript_union_violations('export const pages = ({ a: 1, b: 2 })\n'))
    assert list(typescript_union_violations('export const pages = (\n  {\n    a: A,\n    b: B\n  }\n)\n'))
    assert list(typescript_union_violations('export const pages = {\n  a: A,\n  b: B\n}\n'))
    assert list(python_union_violations("TABS = (\n    A,\n    B  # 쉼표, 주석\n)\n"))
    assert list(python_union_violations("TABS: list = [\n    A,\n    B\n]\n"))
    assert list(python_union_violations("TABS = ()\nPAGES: list = []\n")) == []
    assert list(python_union_violations("TABS = (\n    A\n    ,\n    B,\n)\n"))
    assert list(python_union_violations("TABS = (\n    A,\n    ('b', '나')\n    ,\n)\n"))
    assert list(python_union_violations("TABS = (\n    A  # 주석\n    ,\n)\n"))
    assert list(python_union_violations("TABS = (\n    ('a', '가'),  # 주석, 쉼표\n    (B),\n)\n")) == []
    assert list(typescript_union_violations('export const pages = {\n  a: A\n  ,\n  b: B,\n}\n'))
    assert list(typescript_union_violations('export const pages = {\n  a: A,\n  b: B // 주석\n  ,\n}\n'))
    assert list(typescript_union_violations('export const pages = {}\nexport const keys = ({\n  a: A,\n})\n')) == []
    assert list(typescript_union_violations(
        'import A from "./A";\nimport { keyGuide as aKeys } from "./A";\nimport type { T } from "@/t"\n'
        '// 주석 { a: 1, b: 2 }\nexport const pages = {\n  a: A, // 꼬리 주석\n  b: { c: 1, d: 2 },\n} satisfies T\n')) == []


def test_union_registries_keep_one_entry_per_line():
    assert UNION_FILES
    violations = []
    for name in UNION_FILES:
        source = (ROOT / name).read_text(encoding='utf-8')
        found = python_union_violations(source) if name.endswith('.py') else typescript_union_violations(source)
        violations += [f'{name}:{line} {reason}' for line, reason in found]
    assert not violations, f'{violations}. {ONE_ENTRY}'

"""받아들인 경계(`## 경계`)를 적은 ADR은 구현자와 검토자가 늘 읽는 common-findings.md에서 링크한다."""
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
ADRS = ROOT / "docs" / "adr"
FINDINGS = ROOT / "docs" / "agents" / "common-findings.md"


def linked_files(document):
    links = re.findall(r"\[[^\[\]\n]+\]\(([^()#\s]+)(?:#[^()\s]*)?\)", document.read_text(encoding="utf-8"))
    return {(document.parent / link).resolve() for link in links if "://" not in link}


def adrs_with_a_boundary(folder):
    return {path.resolve() for path in folder.glob("*.md")
            if re.search(r"^## 경계\s*$", path.read_text(encoding="utf-8"), re.MULTILINE)}


def test_only_adrs_with_a_boundary_that_are_not_linked_are_found(tmp_path):
    for name, heading in (("1-linked", "## 경계"), ("2-forgotten", "## 경계"), ("3-other", "## 보안 경계")):
        (tmp_path / f"{name}.md").write_text(f"# 결정\n\n{heading}\n\n- 비목표\n", encoding="utf-8")
    findings = tmp_path / "findings" / "common.md"
    findings.parent.mkdir()
    findings.write_text("[하나](../1-linked.md#경계) [바깥](https://example.com/2-forgotten.md) 2-forgotten.md", encoding="utf-8")
    assert adrs_with_a_boundary(tmp_path) - linked_files(findings) == {(tmp_path / "2-forgotten.md").resolve()}


@pytest.mark.parametrize("text, linked", [
    ("[하나](1.md)", True), ("[하나](1.md#경계)", True),
    ("하나](1.md)", False), ("[하나(1.md)", False), ("[하나]1.md)", False), ("[하나](1.md", False), ("[하나](1.md#경계", False)])
def test_only_whole_links_are_counted(tmp_path, text, linked):
    document = tmp_path / "common.md"
    document.write_text(f"- {text}\n- 다음 줄\n", encoding="utf-8")
    assert linked_files(document) == ({(tmp_path / "1.md").resolve()} if linked else set())


def test_every_adr_with_a_boundary_is_linked_from_the_common_findings():
    linked, bounded = linked_files(FINDINGS), adrs_with_a_boundary(ADRS)
    broken = sorted(str(path) for path in linked if not path.is_file())
    assert not broken, f"docs/agents/common-findings.md의 링크가 없는 파일을 가리킨다: {broken}. 지금 있는 파일로 고친다."
    assert bounded, "docs/adr/에 '## 경계' 절이 하나도 없다. 절의 이름을 바꿨으면 tests/test_adr_boundary_index.py도 함께 고친다."
    missing = sorted(path.name for path in bounded - linked)
    assert not missing, (
        f"받아들인 경계를 적은 ADR이 docs/agents/common-findings.md에 없다: {missing}. "
        "유형 11의 '경계가 있는 ADR' 줄에 `[ADR-번호](../adr/<파일>)`로 더한다. 거기 없으면 다음 구현자와 검토자가 "
        "그 경계를 모른 채 받아들인 틈을 다시 막으려 한다.")

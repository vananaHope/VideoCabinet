"""Ruff 최소 규칙 구성과 BLE001 기준선 래칫을 검증한다."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
BASELINE_SCRIPT = ROOT / "scripts" / "check_ruff_baseline.py"


def _load_baseline_module():
    spec = importlib.util.spec_from_file_location("check_ruff_baseline", BASELINE_SCRIPT)
    assert spec is not None and spec.loader is not None, f"스크립트를 찾을 수 없습니다: {BASELINE_SCRIPT}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ruff_executable() -> str:
    candidate = Path(sys.executable).resolve().parent / ("ruff.exe" if os.name == "nt" else "ruff")
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("ruff")
    assert found, "ruff 실행 파일을 찾을 수 없습니다"
    return found


def test_pyproject_ruff_config_is_minimal():
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    ruff = data["tool"]["ruff"]
    assert "format" not in ruff

    lint = ruff["lint"]
    assert set(lint["select"]) == {"F", "E9", "BLE001", "RUF100"}
    assert "ignore" not in lint

    per_file = lint["per-file-ignores"]
    assert per_file["tests/**/*.py"] == ["F811"]
    assert list(per_file.keys()) == sorted(per_file.keys())
    assert all("\\" not in key for key in per_file)


def test_count_ble001_normalizes_paths_relative_to_root(tmp_path):
    mod = _load_baseline_module()
    sub = tmp_path / "src" / "pkg"
    sub.mkdir(parents=True)
    target = sub / "sample.py"
    target.write_text("pass\n", encoding="utf-8")

    counts = mod.count_ble001(
        [
            {"code": "BLE001", "filename": str(target)},
            {"code": "BLE001", "filename": "src/pkg/sample.py"},
            {"code": "F401", "filename": str(target)},
        ],
        root=tmp_path,
    )
    assert counts == {"src/pkg/sample.py": 2}


def test_find_ble001_regressions_allows_equal_or_reduced_positive_counts():
    mod = _load_baseline_module()
    baseline = {"src/a.py": 2, "src/b.py": 1}

    assert mod.find_ble001_regressions({"src/a.py": 2, "src/b.py": 1}, baseline) == []
    assert mod.find_ble001_regressions({"src/a.py": 1, "src/b.py": 1}, baseline) == []


def test_find_ble001_regressions_catches_increase_in_baseline_and_new_files():
    mod = _load_baseline_module()
    baseline = {"src/a.py": 2}

    existing_growth = mod.find_ble001_regressions({"src/a.py": 3}, baseline)
    assert len(existing_growth) == 1
    assert "src/a.py" in existing_growth[0]

    new_file_growth = mod.find_ble001_regressions({"src/a.py": 2, "src/new.py": 1}, baseline)
    assert len(new_file_growth) == 1
    assert "src/new.py" in new_file_growth[0]


def test_find_ble001_regressions_flags_zero_or_stale_baseline_entries():
    mod = _load_baseline_module()

    stale = mod.find_ble001_regressions({}, {"src/a.py": 1})
    assert len(stale) == 1
    assert "src/a.py" in stale[0]

    non_positive = mod.find_ble001_regressions({"src/a.py": 0}, {"src/a.py": 0})
    assert len(non_positive) == 1
    assert "src/a.py" in non_positive[0]


def test_find_per_file_ignore_mismatches_checks_exact_ble001_key_set():
    mod = _load_baseline_module()
    baseline = {"src/a.py": 2, "tests/test_x.py": 1}
    matching = {
        "src/a.py": ["BLE001"],
        "tests/**/*.py": ["F811"],
        "tests/test_x.py": ["BLE001"],
    }
    assert mod.find_per_file_ignore_mismatches(matching, baseline) == []

    extra = mod.find_per_file_ignore_mismatches({**matching, "src/extra.py": ["BLE001"]}, baseline)
    assert len(extra) == 1
    assert "src/extra.py" in extra[0]

    missing = mod.find_per_file_ignore_mismatches({"src/a.py": ["BLE001"], "tests/**/*.py": ["F811"]}, baseline)
    assert len(missing) == 1
    assert "tests/test_x.py" in missing[0]


def test_repo_passes_baseline_and_ruff():
    proc = subprocess.run(
        [sys.executable, str(BASELINE_SCRIPT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    ruff_proc = subprocess.run(
        [_ruff_executable(), "check", "."],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert ruff_proc.returncode == 0, ruff_proc.stdout + ruff_proc.stderr


@pytest.mark.parametrize(
    ("code_snippet", "expected_rule"),
    [
        ("import os\n", "F401"),
        ("def f():\n    unused = 1\n", "F841"),
        ("def f():\n    return missing_name\n", "F821"),
        ("def broken(:\n    pass\n", "invalid-syntax"),
        ("x = 1  # noqa: F401\n", "RUF100"),
        ("try:\n    pass\nexcept Exception:\n    pass\n", "BLE001"),
    ],
)
def test_ruff_config_enforces_minimal_rules_on_new_violations(tmp_path, code_snippet, expected_rule):
    sample = tmp_path / "sample.py"
    sample.write_text(code_snippet, encoding="utf-8")

    proc = subprocess.run(
        [_ruff_executable(), "check", "--config", str(PYPROJECT), "--no-cache", str(sample)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode != 0, f"위반이 감지되어야 합니다: {expected_rule}"
    assert expected_rule in (proc.stdout + proc.stderr)


def test_ruff_baseline_catches_new_ble001_inside_existing_baseline_file(tmp_path):
    mod = _load_baseline_module()
    target = tmp_path / "src" / "legacy.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "def f():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [_ruff_executable(), "check", "--isolated", "--select", "BLE001", "--output-format", "json", "--no-cache", "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 1
    actual = mod.count_ble001(json.loads(proc.stdout), root=tmp_path)
    issues = mod.find_ble001_regressions(actual, {"src/legacy.py": 1})
    assert len(issues) == 1
    assert "src/legacy.py" in issues[0]
    assert "2 > 1" in issues[0]


def test_main_returns_nonzero_when_baseline_regresses_in_isolated_repo(tmp_path, capsys):
    mod = _load_baseline_module()
    (tmp_path / "pyproject.toml").write_text(
        '[tool.ruff.lint]\nselect = ["F", "E9", "BLE001", "RUF100"]\n'
        '[tool.ruff.lint.per-file-ignores]\n"src/legacy.py" = ["BLE001"]\n',
        encoding="utf-8",
    )
    target = tmp_path / "src" / "legacy.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "def f():\n"
        "    try:\n        pass\n    except Exception:\n        pass\n"
        "    try:\n        pass\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )

    exit_code = mod.main(["--root", str(tmp_path)], baseline={"src/legacy.py": 1})
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "src/legacy.py" in captured.err


def test_tests_per_file_ignores_combines_f811_and_ble001_additively(tmp_path):
    sample = tmp_path / "tests" / "test_external_subtitles.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "def helper():\n    return 1\n\n"
        "def helper():\n    try:\n        return 2\n    except Exception:\n        return 3\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [_ruff_executable(), "check", "--config", str(PYPROJECT), "--no-cache", str(sample)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

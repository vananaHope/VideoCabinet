"""BLE001(광범위한 except Exception) 기준선 래칫 검사.

`pyproject.toml`의 `per-file-ignores`는 기존 BLE001 파일의 경고를 억제한다.
이 스크립트는 `--isolated --select BLE001`로 저장소 전체를 다시 세어:
1. 어느 파일이든(기존 `per-file-ignores` 파일 포함) BLE001 건수가 기준선보다 1건이라도 늘면 실패한다.
2. 기준선 파일의 BLE001이 0건으로 줄었는데 기준선/예외 목록에 남아 있으면 정리를 요구한다.
3. `pyproject.toml`의 `BLE001` `per-file-ignores` 목록과 `BASELINE` 키가 정확히 일치하는지 검증한다.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]

BASELINE: dict[str, int] = {
    "installer/entry.py": 1,
    "scripts/check_web_dialogs.py": 1,
    "scripts/check_web_random_scope.py": 1,
    "scripts/check_web_refinement.py": 1,
    "scripts/check_web_similar_videos.py": 1,
    "scripts/check_web_tag_dialog.py": 1,
    "scripts/linux_offscreen_check.py": 1,
    "src/my_video_manager/adapters.py": 2,
    "src/my_video_manager/api_key_store.py": 2,
    "src/my_video_manager/cli_controls.py": 3,
    "src/my_video_manager/cli_update_check.py": 1,
    "src/my_video_manager/core.py": 1,
    "src/my_video_manager/external_subtitles.py": 1,
    "src/my_video_manager/folder_watch.py": 1,
    "src/my_video_manager/folder_watch_adapter.py": 2,
    "src/my_video_manager/folder_watch_controls.py": 1,
    "src/my_video_manager/gemma_controls.py": 2,
    "src/my_video_manager/native_dialogs.py": 1,
    "src/my_video_manager/onscreen_controls.py": 1,
    "src/my_video_manager/onscreen_subtitles.py": 1,
    "src/my_video_manager/openai_compatible.py": 1,
    "src/my_video_manager/playback_page.py": 5,
    "src/my_video_manager/player_shutdown.py": 1,
    "src/my_video_manager/resolution_controls.py": 1,
    "src/my_video_manager/scan_prefetch.py": 2,
    "src/my_video_manager/scene_index.py": 10,
    "src/my_video_manager/subtitle_controls.py": 2,
    "src/my_video_manager/subtitle_preparation_ui.py": 1,
    "src/my_video_manager/subtitles.py": 1,
    "src/my_video_manager/suggestion_search.py": 1,
    "src/my_video_manager/transcription.py": 1,
    "src/my_video_manager/translation.py": 2,
    "src/my_video_manager/translation_cli.py": 1,
    "src/my_video_manager/translation_controls.py": 3,
    "src/my_video_manager/tray.py": 1,
    "src/my_video_manager/ui.py": 4,
    "src/my_video_manager/update_check.py": 3,
    "src/my_video_manager/update_controls.py": 2,
    "src/my_video_manager/update_install.py": 2,
    "src/my_video_manager/update_install_controls.py": 3,
    "src/my_video_manager/web_backup.py": 4,
    "src/my_video_manager/web_dialogs_bridge.py": 2,
    "src/my_video_manager/web_dialogs_host.py": 1,
    "src/my_video_manager/web_folders_page.py": 1,
    "src/my_video_manager/web_queue_bridge.py": 1,
    "src/my_video_manager/web_recommend_page.py": 1,
    "src/my_video_manager/web_reel_page.py": 1,
    "src/my_video_manager/web_return_cover.py": 2,
    "src/my_video_manager/web_return_frame.py": 1,
    "src/my_video_manager/web_search_page.py": 4,
    "src/my_video_manager/web_search_preview.py": 2,
    "src/my_video_manager/web_settings_page.py": 1,
    "src/my_video_manager/web_shell_bridge.py": 1,
    "src/my_video_manager/web_statistics_page.py": 1,
    "tests/test_external_subtitles.py": 1,
    "tests/test_onscreen_region_ui.py": 1,
    "tests/test_random_continuous_play_ui.py": 2,
    "tests/test_scene_shutdown.py": 1,
    "tests/test_web_contrast.py": 1,
    "tests/test_web_dialogs.py": 1,
    "tests/test_web_similar_videos.py": 1,
}


def resolve_ruff_executable() -> str:
    candidate = Path(sys.executable).resolve().parent / ("ruff.exe" if os.name == "nt" else "ruff")
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("ruff")
    if found:
        return found
    raise FileNotFoundError("ruff 실행 파일을 찾을 수 없습니다.")


def count_ble001(ruff_json: Sequence[Mapping[str, Any]], root: Path = ROOT) -> dict[str, int]:
    resolved_root = root.resolve()
    counts: Counter[str] = Counter()
    for item in ruff_json:
        if item.get("code", "BLE001") != "BLE001":
            continue
        file_path = Path(str(item["filename"]))
        resolved_file = file_path.resolve() if file_path.is_absolute() else (resolved_root / file_path).resolve()
        rel = resolved_file.relative_to(resolved_root).as_posix()
        counts[rel] += 1
    return dict(sorted(counts.items()))


def find_ble001_regressions(actual: Mapping[str, int], baseline: Mapping[str, int]) -> list[str]:
    issues: list[str] = []
    for path in sorted(actual):
        count = actual[path]
        allowed = baseline.get(path, 0)
        if count > allowed:
            if path in baseline:
                issues.append(f"{path}: BLE001 건수가 기준선보다 늘었습니다 ({count} > {allowed})")
            else:
                issues.append(f"{path}: 기준선에 없는 파일에 신규 BLE001 {count}건이 추가되었습니다")
    for path in sorted(baseline):
        allowed = baseline[path]
        if allowed <= 0:
            issues.append(f"{path}: BASELINE 값이 0 이하입니다 ({allowed}). 항목을 제거하세요")
        elif actual.get(path, 0) == 0:
            issues.append(
                f"{path}: BLE001이 0건으로 줄었습니다(기준선 {allowed}). "
                "BASELINE과 pyproject.toml의 per-file-ignores에서 제거하세요"
            )
    return issues


def load_pyproject_per_file_ignores(pyproject_path: Path) -> dict[str, list[str]]:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    per_file = data.get("tool", {}).get("ruff", {}).get("lint", {}).get("per-file-ignores", {})
    return {str(key): [str(code) for code in codes] for key, codes in per_file.items()}


def find_per_file_ignore_mismatches(
    pyproject_ignores: Mapping[str, Sequence[str]],
    baseline: Mapping[str, int],
) -> list[str]:
    ble001_files = {path for path, codes in pyproject_ignores.items() if "BLE001" in codes}
    baseline_files = set(baseline.keys())
    issues: list[str] = []
    for path in sorted(ble001_files - baseline_files):
        issues.append(f"{path}: pyproject.toml per-file-ignores에 BLE001이 있지만 BASELINE에 없습니다")
    for path in sorted(baseline_files - ble001_files):
        issues.append(f"{path}: BASELINE에 있지만 pyproject.toml per-file-ignores에 BLE001이 없습니다")
    return issues


def run_ruff_ble001(root: Path = ROOT) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [resolve_ruff_executable(), "check", "--isolated", "--select", "BLE001", "--output-format", "json", "."],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode not in (0, 1):
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"ruff 실행 실패 (종료 코드 {proc.returncode}): {detail}")
    return json.loads(proc.stdout or "[]")


def main(argv: Sequence[str] | None = None, *, baseline: Mapping[str, int] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BLE001 기준선 래칫 검사")
    parser.add_argument("--root", type=Path, default=ROOT, help="검사할 저장소 루트 경로")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    active_baseline = BASELINE if baseline is None else baseline

    actual = count_ble001(run_ruff_ble001(root), root=root)
    per_file_ignores = load_pyproject_per_file_ignores(root / "pyproject.toml")

    issues = [
        *find_ble001_regressions(actual, active_baseline),
        *find_per_file_ignore_mismatches(per_file_ignores, active_baseline),
    ]
    if issues:
        print("BLE001 기준선 검사 실패:", file=sys.stderr)
        for issue in issues:
            print(f"  - {issue}", file=sys.stderr)
        print(
            "신규 광범위 `except Exception:`은 구체적인 예외 타입으로 좁히세요. "
            "기존 파일에서 BLE001을 모두 제거했다면 scripts/check_ruff_baseline.py의 BASELINE과 "
            "pyproject.toml의 [tool.ruff.lint.per-file-ignores]에서 함께 삭제하세요.",
            file=sys.stderr,
        )
        return 1

    print(
        f"BLE001 기준선 검사 통과: {len(actual)}개 파일, 총 {sum(actual.values())}건 "
        f"(기준선 상한 {sum(active_baseline.values())}건)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

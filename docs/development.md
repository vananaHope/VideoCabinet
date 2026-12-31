# 개발 문서

소스에서 앱을 준비·실행·테스트하는 방법, CI, 웹 개발 서버와 새 웹 페이지 추가 방법을 설명합니다. 요약은 [README](../README.md)를 보세요.

| 문서 | 내용 |
|---|---|
| [릴리스 문서](release.md) | 설치 파일·패치 빌드, Release 발행, 업데이트 매니페스트와 서명 키 |
| [검증 문서](verification.md) | 화면 검사 스크립트(`scripts/check_*.py`)와 실창에서 직접 확인할 항목 |
| [내부 동작](internals/README.md) | 모듈 구조, 코어 API, DB 이전, 기능별 구현 메모 |
| [사용 설명서](user-guide.md) | 사용자가 보는 기능과 동작 |
| [GLOSSARY.md](../GLOSSARY.md) · [docs/adr/](adr/) | 도메인 용어 · 설계 결정 기록 |

## 환경 준비

Windows x64, **64비트 Python 3.10 이상**(고정 기준: `.python-version`의 `3.10.11`), **Node.js 22.12 이상**, `winget`, 인터넷 연결이 필요합니다.
저장소 루트의 PowerShell에서 실행합니다. Python 3.10.11으로 검증했습니다.
Node는 [공식 다운로드](https://nodejs.org/en/download)에서 22 LTS 이상을 설치하고
새 터미널의 `node --version`, `npm --version`으로 확인합니다.
이미 실행 중인 앱은 종료한 뒤 설치 스크립트를 실행하세요(DLL을 교체합니다).

```powershell
powershell -ExecutionPolicy Bypass -File scripts/setup.ps1
```

의존성이나 버전을 바꿨으면 `uv lock`으로 `uv.lock`을 함께 갱신합니다.
하드링크된 `.venv` 패키지 파일을 직접 수정하지 말고, 의존성 변경은 각 worktree에서 uv로 설치합니다.
기존 `.venv`가 다른 Python 버전(예: `3.10.6`)이었다면 `uv sync`가 `.venv`를 `3.10.11`로 교체하므로 필요 시 `uv sync --frozen --inexact --python 3.10.11 --link-mode hardlink --extra build`로 `build` extra를 다시 설치합니다.
비상 로컬 릴리스에서 CI와 동일한 `runtime_fingerprint`를 내려면 공식 python.org `3.10.11`을 설치한 뒤 `--python-preference only-system` 또는 해당 `python.exe` 경로를 명시해 `.venv`를 준비해야 합니다([릴리스 문서](release.md#비상용-로컬-scriptsreleaseps1) 참고).
FFmpeg를 이미 별도로 설치했다면 `-SkipFFmpeg`를 붙일 수 있습니다.
winget 설치 후 기존 bash에서 `uv: command not found`가 나오면 IDE와 터미널을 다시 열어
사용자 PATH를 반영하세요. PowerShell의 `Get-Command uv`로 위치를 확인할 수 있습니다.

화면 자막은 Windows 내장 OCR을 사용합니다. Windows에만 설치되는 pywinrt 3.2.1의
`winrt-runtime` 및 `Windows.Media.Ocr`, `Windows.Graphics.Imaging`,
`Windows.Storage.Streams`, `Windows.Globalization`, `Windows.Foundation`,
`Windows.Foundation.Collections` 투영 패키지는 `pyproject.toml`에 고정돼 있습니다.
읽을 언어의 Windows 언어 팩(광학 문자 인식 포함)은 별도로 설치해야 합니다:
설정 > 시간 및 언어 > 언어 및 지역 > 언어 추가. 앱이나 설치 프로그램은 언어 팩을 내려받지 않습니다.
`onscreen_subtitles.OcrEngine` 경계는 영역 이미지·언어를 글자로 바꾸는 계약이며,
`windows_ocr.WindowsOcrEngine`이 구현합니다. UI의 언어 확인과 작업자 QThread의 읽기를
분리하고, 읽기 스레드마다 이벤트 루프·언어별 인식기를 재사용합니다.

이미 도구가 설치된 PC의 새 worktree에서는 빠른 모드를 사용합니다.

```powershell
powershell -ExecutionPolicy Bypass -File scripts/setup.ps1 -Worktree
```

빠른 모드는 전체 pytest, 프런트 lint·타입 검사, FFmpeg·7-Zip의 winget 설치를 건너뜁니다.
`npm ci`, `npm run build`, 브리지 타입 생성 검사(`--check`), WebEngine·FFmpeg·CUDA 확인은 유지합니다.
FFmpeg/ffprobe나 7-Zip이 없으면 전체 모드를 먼저 실행하라는 안내와 함께 실패합니다.
제출 전에는 별도로 관련 테스트와 프런트 lint·타입 검사를 실행하세요. PR에서는 **Windows tests**가 변경 범위에 따라 ruff 정적 검사·전체 pytest·Frontend checks를 돌리고 집계 체크 `PR checks`를 완료합니다(GitHub Ruleset `30279501` 필수 체크 등록 대상이며, 실제 Ruleset 적용 전에는 병합 전에 결과를 직접 확인하세요).
`-Worktree` 없이 실행하면 이 검사들을 모두 포함한 전체 준비 절차를 실행합니다.

libmpv는 [mpv 공식 설치 안내](https://mpv.io/installation/)에 연결된
[shinchiro Windows 빌드](https://github.com/shinchiro/mpv-winbuild-cmake/releases/tag/20261013)의
`mpv-dev-x86_64-20261013-git-9d144e57b6.7z`를 사용합니다.
`scripts/install_libmpv.py`에 고정 URL과 SHA-256이 있으며, 해시가 다르면 설치를 중단합니다.
검증한 압축 파일은 `%LOCALAPPDATA%\my-video-manager\cache\libmpv\`에 보관합니다.
재사용할 때도 SHA-256을 다시 검사하며 손상된 캐시는 버리고 다시 받습니다.
프로세스 간 잠금과 임시 파일의 원자 교체로 동시 준비 및 다운로드 중단을 처리합니다.
다른 프로세스가 캐시를 사용 중이면 30초마다 안내하며 잠금이 풀릴 때까지 기다립니다.
이전 준비 도구가 남긴 `.runtime/mpv-dev-*.7z`는 더 이상 사용하지 않으므로 직접 삭제해도 됩니다.
`.runtime/mpv/libmpv-2.dll`은 실행에 필요하므로 유지하세요.
캐시는 worktree를 삭제해도 남으며, 각 worktree의 DLL은 `.runtime/mpv/libmpv-2.dll`에만 둡니다. 아카이브의 BCJ2 필터 때문에 7-Zip이 필요합니다.
바이너리와 가상환경은 Git에서 제외합니다. 빌드 교체 시 URL과 SHA-256을 함께 갱신하세요.

`uv` 대신 `pip`만으로 수동 준비할 수도 있습니다(패키지를 복사하므로 디스크를 더 사용합니다):

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install --upgrade pip
.venv/Scripts/python -m pip install -e '.[dev,cuda]'
.venv/Scripts/python -m pip uninstall -y onnxruntime onnxruntime-gpu onnxruntime-openvino onnxruntime-qnn onnxruntime-silicon onnxruntime-training onnxruntime-training-cpu onnxruntime-rocm onnxruntime-vitisai onnxruntime-cann onnxruntime-migraphx onnxruntime-dnnl onnxruntime-tvm onnxruntime-webgpu onnxruntime-azure onnxruntime-windowsml
.venv/Scripts/python -m pip install --force-reinstall --no-deps "onnxruntime-directml==1.23.0; python_version < '3.11'" "onnxruntime-directml==1.24.4; python_version >= '3.11'"
npm --prefix frontend ci
npm --prefix frontend run lint
npm --prefix frontend run typecheck
npm --prefix frontend run build
winget install --id Gyan.FFmpeg --version 9.0.2 --exact --source winget --accept-package-agreements --accept-source-agreements
winget install --id 7zip.7zip --version 26.04 --exact --source winget --accept-package-agreements --accept-source-agreements
.venv/Scripts/python scripts/install_libmpv.py
.venv/Scripts/python -m pytest -n auto
```

Windows에서는 ONNX Runtime을 `onnxruntime-directml` 하나만 씁니다([ADR-0011](adr/0011-directml-as-the-single-onnxruntime.md)).
CPU 빌드(`onnxruntime`)나 GPU 빌드(`onnxruntime-gpu`) 등 다른 ONNX Runtime 배포판도 같은 `onnxruntime/` 폴더에 설치되어 함께 두면 서로 덮어쓰기 때문입니다.
개발 `.venv`에는 wheel의 `onnxruntime-directml`이 설치되어 개발 실행과 `--compare-gpu`는 wheel에 든 `DirectML.dll`을 쓰지만, 설치 파일 번들에서는 `DirectML.dll`을 빼고 Windows 내장 DirectML을 사용합니다. 배포본과 같은 내장 DLL로 `--compare-gpu`를 확인하는 방법은 [검증 문서](verification.md#외부-자막추천모아보기검색)를 보세요.
`uv`는 `pyproject.toml`의 override로 CPU 빌드를 빼지만 `pip`는 그 설정을 읽지 않으므로 위의 두 명령으로 충돌 배포판을 지우고 Python 버전에 맞는 DirectML 빌드를 다시 설치합니다.
이 변경 전에 만든 `.venv`나 다른 ONNX Runtime 배포판이 깔린 `.venv`에서는 `scripts/setup.ps1`을 다시 실행하면 충돌 배포판을 지우고 DirectML 빌드만 다시 설치합니다(`uv sync --inexact`만으로는 지워지지 않습니다).
반대로 이 변경 전 커밋으로 되돌리면 옛 `scripts/setup.ps1`은 남아 있는 `onnxruntime-directml`을 지우지 않으므로, 되돌릴 때는 `.venv` 폴더를 지우고 새로 만드세요.

### 테스트

테스트는 각 작업자에서 `tests/conftest.py`가 `QT_QPA_PLATFORM=offscreen`과
`QTWEBENGINE_CHROMIUM_FLAGS=--disable-gpu`를 기본으로 적용하며, 사용자가 지정한 값은 유지합니다.
`-n auto`는 CPU 수에 맞춰 작업자를 만들고, 여러 작업이 같은 PC를 쓸 때는 `-n 2`처럼 수를 줄일 수 있습니다.
직렬 실행은 `-n auto`를 빼고 `.venv/Scripts/python -m pytest`로 실행합니다.
자식 프로세스 성공 경로의 대기 한도는 `tests/wait_helpers.py`의 `CHILD_READY_TIMEOUT`(기본 90초)이며 `MVM_TEST_CHILD_TIMEOUT` 환경 변수로 조정합니다. 조건이 충족되면 즉시 진행하고, 짧은 timeout 동작 검사는 별도 한도를 유지합니다. 실패를 빨리 보려면 단독 실행에서 `MVM_TEST_CHILD_TIMEOUT` 값을 낮춥니다.
건너뛴 테스트와 이유까지 비교하려면 직렬·병렬 명령에 각각 `-rs`를 붙입니다.

웹 입력 시험은 Qt 이벤트 전송이나 창 표시만으로 완료를 판단하지 않습니다. 카드 클릭은 **선택 변경**까지,
긴급 탈출 복귀는 **웹 입력란 초점·대화상자 재표시**까지 조건 대기합니다. 이미 초점이 있는 격자를 다시
클릭할 때 초점만 기다리면 아직 전달 중인 클릭을 놓칩니다. 고정 시간 대기나 시간 제한 증가로 대신하지 않습니다.
전환 중 입력 시험은 시험용 CSS로 전환을 시작부터 멈추고 실제 `animationstart`와 제품의 이름·길이·불투명도를 확인한 뒤 입력하며,
DOM 부착만 확인하거나 전환이 끝날 때까지 기다리는 검사로 바꾸지 않습니다.
이와 별도로 애니메이션을 붙잡거나 시작을 기다리지 않고 F1 직후 숨기는 시험에서 복귀 후 Esc와 배경 단축키 차단을 확인합니다.
Qt는 주 창이 숨거나 최소화된 동안에도 모달 열림·닫힘을 수신 순서대로 기록하여 트레이 무작위 재생과 복귀 초점 판단에 씁니다.
재생 화면이 웹 셸 자체를 가린 경우에는 늦은 열림 알림이 차단을 되살리지 않습니다.
`ShellModals`는 문서가 다시 보일 때 DOM이 같아도 현재 상태를 재전송하며, Qt는 이 최신 알림으로 이전 기록을 갱신합니다.
재전송은 visible 복귀에만 적용합니다. hidden 전환에서는 마지막 알림을 유지하여, 숨은 동안 `show_status()`가
작업 알림을 붙이거나 지워도 이미 열린 모달의 셸 동작 차단이 풀리지 않는지 별도로 확인합니다.
숨김 완료를 기다리는 조건과, 300ms 뒤에도 재생 대화상자가 다시 뜨지 않았는지 확인하는 관찰 구간은 구분합니다.
후자는 준비 완료를 추측하는 고정 대기가 아니라 지연된 콜백에 의한 재표시를 검출하는 지속 확인입니다.

## CI

모든 PR에서 **Windows tests**(`.github/workflows/windows-tests.yml`)가 실행되어 집계 체크 `PR checks`(`ci-gate`)를 항상 완료합니다. `PR checks`는 GitHub Ruleset `30279501` 필수 체크 등록 대상이며 실제 Ruleset 적용은 병합 후 진행합니다.
PR에서는 먼저 `changes` 작업(`scripts/ci_changes.py`)이 변경 경로를 판별합니다. `docs/**`, `**/*.md`, `LICENSE*`, `.github/ISSUE_TEMPLATE/**`만 바뀐 문서 PR은 무거운 `web`·`pytest`·`frontend` 작업을 건너뛰면서도 `PR checks` 체크를 완료합니다.
코드·테스트가 바뀌면 `web` 작업이 최소 `ruff` 정적 검사(`.venv/bin/ruff check`, `scripts/check_ruff_baseline.py`)와 웹 셸 빌드·Node·Linux offscreen 테스트를 돌리고, `pytest` 작업이 Windows 전체 pytest를 16조각으로 나눠 돌립니다. `frontend/**`, `.github/workflows/frontend.yml`, `.github/workflows/windows-tests.yml`, `scripts/ci_changes.py`가 바뀌면 `frontend` 작업이 **Frontend checks**(`.github/workflows/frontend.yml`)를 `workflow_call`로 호출해 `frontend/` lint·typecheck를 돌립니다(**Frontend checks**는 `main` push와 수동 실행 `workflow_dispatch`에서도 직접 돌며, PR 중복 실행을 막기 위해 `pull_request` 트리거는 두지 않습니다).
`main` push에서는 **Main tests**(`.github/workflows/main-tests.yml`)가 문서 전용 변경(`docs/**`, `**/*.md`, `LICENSE*`, `.github/ISSUE_TEMPLATE/**`)을 건너뛰고, 그 외 변경에서는 먼저 PR의 Windows tests 기록을 찾습니다. 파일이 하나도 다르지 않은 코드(같은 git 트리)가 PR에서 이미 통과했으면 거기서 끝나고, 아니면 Windows tests 전체를 돌립니다. PR 검사 뒤에 `main`이 앞서 나간 채 병합하면 트리가 달라지므로 전체가 돕니다. 릴리스도 같은 방법으로 찾아, 이미 통과한 코드면 다시 돌리지 않습니다.
실창 검사(`MVM_REAL_WINDOW_TESTS`)와 CUDA는 이 테스트에 넣지 않습니다.

오래 걸리는 검사는 PR을 기다리게 하지 않도록 따로 돕니다.

- **Windows app check**(`.github/workflows/windows-app-check.yml`)는 설치 파일을 만들어 설치한 앱을 실제 창에서 조작합니다. 배포 중인 버전에서 올렸을 때 라이브러리가 남는지, 태그·재생·종료·덮어 설치가 되는지 봅니다. 매일 한국 시각 04:17에 `main`에서 돕니다. 다른 워크플로가 `installer_artifact`로 설치 파일 아티팩트 이름을 주고 부르면 빌드를 건너뛰고 그 파일을 검사합니다.
- **Live services check**(`.github/workflows/live-services-check.yml`)는 매주 월요일 새벽에 구독 CLI의 공식 배포처에서 실제로 설치해 보고, 실제 Ollama 서버로 자막을 번역합니다. 로그인 정보와 API 키는 쓰지 않습니다.

둘 다 Actions 화면의 **Run workflow**로도 돌릴 수 있습니다. 무엇을 보는지와 작업 브랜치에서 돌리는 법은 `.claude/skills/verify-videocabinet/SKILL.md`에 있습니다.

Windows tests는 테스트를 16개 조각으로 나눠 동시에 돌립니다. 한 조각은 로컬에서도 같은 `MVM_TEST_SHARD=i/n`(예: `3/16`) 값으로 재현할 수 있습니다.
`tests/shards.py`가 파일마다 맡을 조각을 정하며, 오래 걸리는 파일은 여러 조각이 테스트를 나눠 맡습니다. `tests/shard_weights.json`에 적힌 파일별 시간은 조각을 고르게 나누는 데만 씁니다. 기록에 없는 새 파일도 반드시 한 조각에 들어갑니다. 조각마다 걸리는 시간이 크게 벌어지면 기록을 새로 만듭니다.

```powershell
gh run download <Windows tests 실행 번호> --dir dist/junit
.venv/Scripts/python scripts/update_shard_weights.py dist/junit
```

웹 셸은 Linux 작업이 한 번 빌드해 조각들이 받아 쓰고, `frontend/`와 `web_tokens.json`이 그대로면 앞선 실행의 빌드를 캐시에서 씁니다. `frontend/node_modules`가 있어야 하는 테스트에는 `@pytest.mark.frontend_tools`를 붙입니다. 이 테스트는 조각에서 빠지고 그 Linux 작업이 돌립니다.

Claude Code 클라우드(Linux) 세션은 `.claude/hooks/session-start.sh`가 Qt 시스템 라이브러리, FFmpeg와 ffprobe, Python 3.10 `.venv`,
웹 빌드를 준비하므로 바로 `pytest -n auto`와 `frontend/` 검사를 돌릴 수 있습니다.
Linux에서도 웹 셸을 검사하고 폴더 순회 순서는 `tests/conftest.py`의 대체 픽스처(`name_ordered_scandir`)로 맞춥니다.
앱 전체 입력을 보려면 `app_events.AppEventFilter`를 씁니다. Linux에서 `QApplication`에 Python 이벤트 필터를 직접 걸면
WebEngine 내부 객체를 넘겨받을 때 PySide6가 충돌하므로, Linux에서는 위젯에만 필터를 겁니다.
PR에서는 웹 셸을 빌드한 Linux 작업이 시작·종료·재시작과 키 입력도 확인합니다.
실제 Windows ACL·파일 잠금·DLL 탐색, Windows OCR 등을 쓰는 테스트는 Windows tests 체크나 로컬 Windows에서 확인합니다.

## 속도 재기와 작업량 예산

자주 하는 조작이 코어에서 얼마나 걸리는지는 `scripts/measure_core_latency.py`로 잽니다(#488).
가짜 미디어로 합성 라이브러리를 만들고 첫 검사, 코어 준비, 목록 갱신, 추천, 통계, 작은 조회·저장마다
걸린 시간과 새로 연 DB 연결 수를 찍습니다. ffprobe·썸네일 캡처와 화면(Qt·웹 셸)은 재지 않습니다.
추천 줄과 통계 화면은 켠 뒤 처음 한 번만 시청 기록 전체를 훑으므로 처음과 그 뒤를 따로 찍습니다(#496).

```powershell
.venv/Scripts/python scripts/measure_core_latency.py --videos 5000 --viewings 50000
```

디스크에 따라 수치가 크게 달라지므로 바꾸기 전과 후를 같은 PC에서 재서 견줍니다.
`--root`로 영상과 DB를 둘 디스크를 고를 수 있습니다.

앱을 켤 때 어느 단계가 긴지는 `scripts/measure_startup.py`로 잽니다(#493). 합성 라이브러리로 실제 앱을 여러 번 켜서
프로세스 생성, Qt 앱과 코어 준비, 주 창 표시, 웹 셸 준비 알림과 첫 목록 그림의 시각을 찍습니다.
웹에서 목록을 그린 뒤 Python이 준비 알림을 받을 수도 있습니다. 이때도 두 시각은 그대로 남기고,
알림 뒤 추가로 기다린 시간인 `첫 목록 그리기`는 0ms로 표시합니다. 첫 실행(디스크 캐시가
비어 있을 수 있음)과 나머지의 중앙값을 따로 보여 줍니다. `--cover-trial`은 지난 화면 먼저 보이기(`last_screen`, #518)를 켠 실행과 그림을 지운 실행을 번갈아 잽니다. 켠 실행 결과의 `지난 화면 그림` 시각이 그림 창이 처음 그려진 때입니다.

```powershell
.venv/Scripts/python scripts/measure_startup.py --videos 20,5000 --runs 7 --cover-trial
```

앱은 켤 때마다 같은 시각을 `logs/app.log`에 "시작 단계 시간" 한 줄로 남기므로(`startup_timing.py`), 설치판과 실제
라이브러리의 수치는 앱을 켠 뒤 그 줄을 읽으면 됩니다.

영상을 고른 때부터 첫 화면까지는 재생할 때마다 같은 로그에 "재생 시작 시간" 한 줄로 남습니다(`playback_timing.py`, #492). 파일 이름과 위치는 적지 않습니다.

### 재생 시작 시간 비교

실제 PC에서는 SSD·HDD·네트워크 드라이브별로 같은 조건에서 영상을 10회씩 재생하고, 드라이브를 바꿀 때마다 아래 첫 명령을 실행하세요.
로그에 드라이브 정보가 없으므로 한 묶음 안에 다른 재생이 섞이지 않게 합니다. 사용자 지정 데이터 폴더를 쓰면 로그 경로를 바꾸세요.

```powershell
.venv/Scripts/python scripts/measure_playback.py "$env:USERPROFILE/.my-video-manager/logs/app.log" --last 10
.venv/Scripts/python scripts/compare_preload.py --runs 8
```

첫 명령은 재생 요청부터 mpv의 첫 `playback-restart`까지를 집계합니다. 현재 로그에서 마지막 10회를 읽고 모자라면 실패합니다.
`--last`를 생략하면 해당 파일 전체가 대상입니다. 단위는 ms입니다. 중앙값은 짝수일 때 가운데 두 값의 평균이며, 95백분위는 정렬 후
표본 수의 95%를 올림한 순번의 값입니다. `over_150_ms`는 150ms를 초과한 횟수입니다.

두 번째 명령은 자동 미리 열기를 도입할지 판단하기 위한 별도 실험입니다. FFmpeg의 libx264와 libmpv, Windows 또는 X11 창이 필요합니다.
실험 창을 가리지 마세요. 앱과 DB를 열지 않고 임시 720p 영상의 3초 지점부터 재생합니다.
두 방식 모두 첫 시행을 제외하고 순서를 번갈아 바꿉니다. 요청 뒤 창 중앙에 초록색 표식이 보일 때까지의 시간으로
일반 재생(`direct`)과 미리 연 영상의 재생(`prepared`)을 비교합니다.
숨긴 창에서 미리 여는 데 든 시간(`preparation`)과 매 시행에서 이 시간을 더한 합계(`total_with_preparation`)도 출력합니다.
이 실험에서는 준비가 끝난 뒤에 재생을 요청합니다. 실제 PC에서의 선택 대기 시간·디스크 절전 해제·GPU 점유 비용은 별도로 확인해야 합니다.

### 작업량 예산

`tests/test_work_budgets.py`는 같은 조작의 작업량 예산입니다. 시간 대신 새로 연 DB 연결 수, 시청 표에서 읽은 행 수,
다시 훑은 시청 기록 수, 다시 만든 영상 객체를 세고, 영상이나 시청 기록이 10배로 늘어도 그대로인지 확인합니다.
조작마다 연결을 새로 열거나, 시청 기록 전체를 다시 읽거나 훑거나, 바뀌지 않은 영상을 다시 만드는 변경은 여기서 실패합니다.
새 조작이 목록 갱신 경로에 들어가면 이 파일에 예산을 더합니다.

## 웹 빌드와 개발 서버

배포용 빌드는 `src/my_video_manager/web/`에 생성되며 package-data로 포함됩니다.
이 폴더와 `node_modules`는 커밋하지 않습니다. 소스 체크아웃이나 패키징 전에
`scripts/setup.ps1` 또는 `npm --prefix frontend ci`와 `npm --prefix frontend run build`를 실행하세요.
빌드된 앱은 CDN이나 개발 서버 없이 오프라인으로 실행됩니다.

개발 시 첫 터미널에서 `npm --prefix frontend run dev`를 실행하고 다른 터미널에서 연결합니다.

```powershell
$env:MVM_WEB_DEV_URL = 'http://127.0.0.1:5173/'
.venv/Scripts/python -m my_video_manager
# 오프라인 빌드로 돌아가기
Remove-Item Env:MVM_WEB_DEV_URL
```

웹 데이터 계약은 `web_library_data.py`, 슬롯·신호·작업 계약은 페이지별 `web_<name>_contract.py`, 탭은 `web_tabs.py`가 원본이며 `web_contract.py`가 이를 `CONTRACTS`로 조립합니다.
웹은 생성된 `publicShellBridge()`·`publicLibraryBridge()` 래퍼만 사용하며 QObject 내부 메서드는 공개 API에 포함하지 않습니다.
`connectBridge()`가 이 공개 래퍼들의 묶음(`{ shell, library }`)을 돌려줍니다.
`web_tokens.json`은 웹 CSS와 네이티브 재생 화면에서 공유하는 색·간격·글꼴, 그리고 웹 전환의 시간·곡선(모션)의 단일 원본입니다.
글꼴 `font-sans`의 첫 이름은 번들 글꼴(Pretendard), 둘째 이름은 대체 글꼴(맑은 고딕)이며 웹과 Qt 화면이 같이 씁니다.
Qt는 woff2를 읽지 못하므로 `npm run build`가 `pretendard` 패키지의 정적 TrueType(`dist/public/static/alternative/*.ttf`)을 굵기마다 `src/my_video_manager/web/qt-fonts/`에 복사하고(`frontend/vite.config.ts`), `MainWindow`가 앱 로그 설정 뒤 `theme.use_bundled_font()`로 Qt 글꼴 데이터베이스에 등록합니다. 소스 실행도 `npm run build`를 한 상태를 전제로 하며, 파일이 없거나 읽지 못하면 맑은 고딕으로 뜨고 `logs/app.log`에 경고를 남깁니다. 설치물 검사(`scripts/check_bundle.py`)는 이 ttf 파일들을 필수로 요구합니다.
번들 글꼴의 굵기는 `bundled-font`가 원본입니다. `frontend/`에서 `npm run fonts`가 굵기마다 첫 렌더용 부분 집합(block)과 그 밖의 글자용 전체 파일(swap)의 `@font-face`를 `frontend/src/fonts.css`로 생성하며, 두 `unicode-range`는 woff2의 cmap에서 계산해 겹치지 않습니다. `npm run build`는 먼저 이 생성 결과와 다르면 실패합니다.
Python에서는 `web_tokens.web_tokens()`로 읽습니다.
변경 후 `.venv/Scripts/python scripts/generate_web_types.py`로 TypeScript 계약과 CSS 토큰을 생성합니다.
`--check`는 생성 파일이 원본과 다르면 실패하며 setup과 pytest가 이를 확인합니다.
썸네일 주소는 `mvm-thumb://video/<id>`이며 코어가 아는 해당 영상의 썸네일만 읽습니다.
외부 페이지로의 이동과 패키지 자산·썸네일·설정한 개발 서버 외 요청은 차단합니다.

ESLint 9는 공식 flat config와 TypeScript parser로 shadcn 6규칙을 함께 검사하기 쉬워 선택했습니다.
TanStack Virtual은 행 단위 가상화·overscan·scrollToIndex를 제공하면서 카드의 DOM과 디자인을 강제하지 않아 선택했습니다.

## 새 웹 페이지 추가하는 법

웹 뷰·프로필·채널·요청 차단·썸네일·탭 이동·포커스·재생 중 설정 메뉴·상태 알림은
`web_shell.py`의 `WebShellHost`가 소유합니다. 페이지 컨트롤러는 자기 데이터·작업·갱신만 맡고
`host.register_page(self)`로 등록합니다. `MainWindow.home_page`는 화면에 표시하는 웹 호스트이고, `library_page`는 라이브러리 작업 담당입니다.
웹 컨트롤러의 QWidget 부모는 QObject 소유권과 이벤트 수명주기를 위한 것이며 자체 화면은 표시하지 않습니다.

예를 들어 새 탭을 추가할 때(아래는 `search`를 예로 듭니다) 다음 순서로 작업합니다.

1. 새 `src/my_video_manager/web_search_contract.py`에 불변 `SEARCH = BridgeContract(name='search',
   interface='SearchBridge', slots=..., signals=..., aliases=..., constants=..., data_types=...)`를 선언합니다.
   공통 선언은 `web_contract_types.py`에서 import하고 `web_contract.py`나 다른 계약 파일은 import하지 않아 순환을 만들지 않습니다. 슬롯 인수는 `Argument`,
   문자열 유니온은 `TypeAlias`, 페이지 고유 상수는 `Constant`로 선언하고, 그 페이지만 쓰는 Python 상수와
   데이터 모듈 import도 이 파일에 둡니다. 필요하면 새 데이터 모듈에 TypedDict를 정의하고
   `data_types`에 넣습니다. 공용 TypedDict는 소유 계약에 한 번만 등록합니다.
   조립 지점 `web_contract.py`에는 `from .web_search_contract import SEARCH` 한 줄과
   `CONTRACTS`의 `SEARCH,` 한 줄만 추가합니다.
2. 새 `src/my_video_manager/web_search_page.py`에 QObject 브리지와 `WebPageController`를 구현합니다
   (브리지가 커지면 `web_search_bridge.py`로 분리). 계약은 `web_search_contract.py`에서 import하고
   `@SEARCH.slot('find')`,
   `SEARCH.signal('resultsChanged')`처럼 계약으로 Qt 표면을 선언합니다.
   컨트롤러의 `tab = 'search'`, `bridge`, `refresh()`를 구현하고 초기화 마지막에
   `host.register_page(self)`를 호출합니다. 필요하면 기본 빈 함수인 `activated()`와 `deactivated()`를
   구현합니다. 호스트는 탭 이동, 재생 왕복, 호스트 표시·숨김 때 활성 컨트롤러를 바꾸며,
   이전 컨트롤러의 `deactivated()` 뒤 새 컨트롤러의 `activated()`를 호출합니다.
   `activated()`는 가볍게 유지하고, 무거운 계산은 지연하거나 취소할 수 있게 합니다(트레이 복원 때 잠깐 다른 탭이 활성화될 수 있습니다).
   재생에서 복귀할 때는 시청 종료 후 `activated()`가 호출되므로 통계 등을 다시 계산할 수 있습니다.
   **다시 보인 탭(#265)**: 탭 이동·트레이 복원으로 탭이 다시 보이면 호스트는 `refresh()` 대신 `reshown()`을 부릅니다.
   기본 `reshown()`은 웹이 마지막으로 전체 상태를 받은 뒤 앱 안의 내용이 바뀌었을 때(`host.content_changed()`)만
   `refresh()`를 부르고, 바뀐 것이 없으면 아무것도 보내지 않습니다. 전체 상태는 `self.publish(신호, 데이터)`로 보냅니다.
   보이는 동안만 보내고, 숨어 있으면 다시 보일 때 한 번 보내도록 표시만 합니다. 여러 탭이 보이는 내용을 바꾸는 작업
   (태그·제목·제외·시청 기록·자막 완료 등)은 `host.content_changed()`를 부릅니다. 알림 없이 바뀌는 상태(대기열처럼 주기적으로 읽는 값)는
   `reshown()`을 재정의해 비교한 뒤 바뀌었을 때만 보냅니다. 늦게 온 메시지를 버려도 잃는 것이 없게 바뀐 행만 담는
   델타가 아니라 매번 전체 상태를 보냅니다(웹이 바뀐 행만 다시 그립니다).
   **세대(#265)**: 페이지 상태 메시지(밀어 보내는 changed와 `snapshot` 등 상태를 담은 요청 응답)는 `self.stamp(데이터)`로 JSON을 만들어
   페이지마다 하나씩 올라가는 `generation`을 붙이고, 데이터 TypedDict는 `GenerationData`를 상속합니다.
   활성 상태는 `is_active()`로 확인합니다. QWidget의 `isVisible()`은 자체 화면 표시 여부입니다.
   복귀 시 기본 `return_from_playback()`은 `refresh()`와 포커스 복원을 수행하며,
   라이브러리는 이를 재정의해 `refresh(focus=True)`로 격자 초점을 요청합니다.
   재생 중 창을 닫았다가 트레이로 열 때 라이브러리 대신 출발한 탭으로 돌아와야 하면
   컨트롤러에 `keeps_tab_after_close = True`를 둡니다(추천 탭).
   자체 포커스가 필요하면 `default_focus`와
   `focus_requested` 신호를 지정하고, 웹 첫 렌더 후 호출하는 `ready` 슬롯에서
   `self.page.frontend_ready()`를 호출합니다. 포커스 요청은 호스트가 준비될 때까지 보존합니다.
   이미 한 번 보인 탭을 다시 보일 때는 기본 위치 대신 `'restore'`를 요청하므로, 웹 페이지의 초점 처리는
   `restorePageFocus(탭, target)`(`@/lib/page-focus`)이 참이 아닐 때만 기본 위치에 초점을 둡니다.
3. `web_page_registry.py`에 컨트롤러를 import하고 `WEB_PAGES`에 한 줄 등록합니다.
   새 탭이면 `web_tabs.py`의 `TABS`에도 `('search', '검색'),` 한 줄을 추가합니다. 모든 탭은 웹 컨트롤러로 등록합니다.
4. 새 `frontend/src/pages/SearchPage.tsx`를 작성합니다. `connectBridge()`에서
   `{ search, shell }`을 받아 생성된 공개 메서드만 사용하고, 효과를 정리할 때 신호 구독을 해제합니다.
   페이지는 숨겨져도 마운트를 유지하므로 선택·검색어·스크롤을 보존할 수 있습니다. 숨긴 페이지가 잃는 안쪽 스크롤 위치는
   셸이 탭을 떠날 때 저장했다가 다시 보일 때 되살립니다. 상태 메시지는 `useGenerationGuard()`(`@/lib/generation`)가 돌려주는
   함수로 거르고(반영할 메시지면 참), 밀어 보내는 신호와 요청 응답에 같은 가드를 씁니다. 세대는 메시지가 담은 상태마다
   비교합니다. 상태 일부만 담은 응답이 있으면(라이브러리의 보기 응답) 담은 상태마다 가드를 따로 두고, 전체 상태는 각 가드를
   통과한 부분만 반영합니다.
   구역 전환·비동기 준비 완료처럼 툴바·작업 단추의 자리가 바뀌는 상태는 `useLayoutChange(...)`(`@/lib/layout-change`)에 넘겨, 떠 있는 셸 안내 묶음이 그 단추를 피해 모서리를 다시 고르게 합니다(목록 스크롤에는 쓰지 않습니다). 공용 `Notice`·`NoticeStack`은 생기고 사라질 때와 펼치기·접기에서 스스로 신호를 보내므로 안내 상태는 넘기지 않아도 됩니다.
   `pages/index.ts`에 컴포넌트 import와 `search: SearchPage` 한 줄을 추가합니다. 웹 페이지만 등록하고 `null` 항목은 두지 않습니다.
   키 안내 '지금 화면'에 보일 이 페이지만의 키는 페이지 파일에 `export const keyGuide: readonly KeyGuideGroup[]`(`@/lib/key-guide`, 키가 없으면 `[]`)로 두고, `pages/index.ts`에 `import { keyGuide as searchKeys } from "./SearchPage"`와 `pageKeyGuides`의 `search: searchKeys,`를 한 줄씩 추가합니다(빠지면 typecheck가 실패합니다). 키 배치로 바꿀 수 있는 키는 여기에 글자로 쓰지 않고 `key_guide.py`가 지금 키 배치에서 읽어 넘깁니다.
5. `.venv/Scripts/python scripts/generate_web_types.py`로 재생성한 뒤 `--check`, `pytest -n auto tests/test_web_*.py tests/test_page_bridge_lint.py`와 새 페이지의 테스트,
   `frontend/`의 `npm run lint`, `npm run typecheck`, `npm run build`를 실행합니다.
   `scripts/check_web_library.py`로 1100×720 화면·단축키·Qt/mpv 왕복도 확인합니다.
   스크린샷은 `--offscreen`으로 찍고, 실창 입력 검사는 `--no-screenshots`로 캡처 없이 실행할 수 있습니다.

호스트·생성기·`App.tsx`·`bridge.ts`·`ui.py`는 새 페이지 때문에 고칠 필요가 없습니다.
추가만 하는 네 등록부(`web_page_registry.py`, `pages/index.ts`, `web_contract.py`, `web_tabs.py`)는 `.gitattributes`의 `merge=union`으로 양쪽 추가 줄을 합칩니다.
union은 서로 다른 항목을 추가할 때 쓰는 규칙입니다.
두 브랜치가 같은 기존 줄을 고치거나 한쪽이 기존 줄을 지우거나 순서를 바꾸면 Git이 충돌 표시 없이 양쪽 줄을 남겨 삭제가 되살아나거나 중복이 생길 수 있으므로, 병합 뒤 해당 파일의 최종 목록을 직접 확인해 하나로 정리하고 생성기·관련 테스트를 다시 실행합니다.
새 항목끼리의 순서는 병합 순서에 따라 정해지므로 탭 순서(`Ctrl+숫자` 단축키)가 중요하면 병합 뒤 확인합니다.
페이지별 계약 파일(`web_<name>_contract.py`)은 일반 병합을 유지합니다. 서로 다른 페이지 작업은 다른 파일을 고치므로
충돌하지 않고, 같은 계약의 슬롯·신호·상수를 양쪽에서 수정했다면 내용을 검토해 하나로 결정합니다.
생성 파일 충돌은 원본 계약을 합친 뒤 생성기로 다시 만듭니다.
공용 JSON 직렬화는 `web_json.py`, 셸 데이터는 `web_shell_data.py`가 소유합니다.
생성 파일은 직접 수정하지 않습니다. 페이지 객체로 나뉘어 `library` 신호 접두어는 기술적으로
필수가 아니지만 기존 호출부와 병렬 작업의 호환성을 위해 유지합니다.

## README 스크린샷

README의 앱 화면(`docs/assets/readme/*.png`)은 `scripts/readme_screenshots.py`가 만든 데모 라이브러리로 찍습니다.
화면이 눈에 띄게 바뀌면 다시 찍어 함께 커밋합니다. 스크립트는 그림으로 그린 장면을 ffmpeg로 실제 영상 파일로 만들고,
실제 ffmpeg 어댑터와 실제 mpv로 앱을 띄워 라이브러리·추천·모아보기·검색·자막 대기열·통계·재생 화면을 잡습니다.
받아쓰기·번역만 미리 적어 둔 대사를 돌려주는 가짜입니다. 영상·제목·대사는 모두 스크립트 안에서 지어낸 것이라
개인 라이브러리나 남의 저작물이 README에 들어가지 않습니다.

지금 그림은 Linux 클라우드 세션에서 찍었습니다(화면 배율 2, 창 1100×720 → 2200×1440).
`libmpv2`, `xvfb`와 Qt xcb 라이브러리가 더 필요하며, 목록은 스크립트 머리말에 있습니다.

```bash
xvfb-run -a -s "-screen 0 2400x1600x24" env QT_SCALE_FACTOR=2 \
    python scripts/linux_offscreen_check.py scripts/readme_screenshots.py
```

## 문제 해결

ffmpeg/ffprobe를 찾지 못하면 설치 후 새 터미널을 열거나 PATH를 확인하세요.
앱은 winget 기본 설치 경로도 탐색하므로 설치 직후 기존 터미널에서도 실행할 수 있습니다.
`libmpv-2.dll` 오류는 `scripts/install_libmpv.py`를 다시 실행하고 Python과 DLL이 모두 x64인지 확인하세요.

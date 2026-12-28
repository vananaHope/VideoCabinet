---
name: verify-videocabinet
description: VideoCabinet 앱을 실제로 켜고 사용자처럼 마우스·키보드로 조작해 화면·재생·저장 결과를 증거로 남긴다. Linux 클라우드 세션에서 화면, 단축키, 초점, 재생, 저장 동작을 바꾼 뒤 끝났다고 말하기 전에 쓴다. Windows에서만 확인되는 것을 어디서 볼지 고를 때도 쓴다.
---

# VideoCabinet 검증

테스트가 통과해도 앱이 그렇게 동작한다는 증거는 아니다. 바꾼 기능을 실제 앱에서 사용자의 길로 한 번 지나가고, 화면과 저장된 값을 함께 남긴다.

## 어디서 확인할지 고르기

| 확인할 것 | 곳 |
|---|---|
| 웹 화면, 단축키, 키보드 초점, 대화상자, mpv 재생 왕복, DB에 저장된 값, 다시 켠 뒤 유지 | 이 문서의 `scripts/drive_app.py` |
| 화면 배치를 데이터 개수별로 훑기(0개·최대·긴 글자) | `docs/verification.md`의 `check_web_*.py`를 `scripts/linux_offscreen_check.py`로 |
| Windows 전용 pytest | PR의 **Windows tests** 체크 |
| Windows 창 활성화, mpv 영상 창 클릭, Win32 입력 | [Windows 러너](#windows-러너의-실창-검사) |
| 설치 파일로 설치한 앱, 지난 버전에서 올린 뒤의 라이브러리, 완전 종료의 종료 코드와 저장, 트레이 메뉴, 덮어 설치 | **Windows app check** 워크플로의 [설치된 앱 검사](#설치된-앱-검사). 매일 새벽 `main`에서 저절로 돈다 |
| 구독 CLI의 공식 채널 설치·버전·로그인 조회, 로그인 시작·취소, 번역 플래그, 실제 로컬 LLM 서버(Ollama)로 번역 | 매주 도는 **Live services check** 워크플로(`scripts/check_cli_channels.py`, `scripts/check_local_llm.py`). 로그인된 계정과 API 키가 필요한 번역은 자동으로 보지 않는다 |
| GPU·CUDA, Windows OCR, 한국어 IME 조합, HEVC·DTS 영상, 작업 표시줄의 트레이 아이콘 누르기, 탐색기 열기, 복귀 때 깜박임 | 자동으로 보지 않는다. 확인하지 못했다고 보고에 적는다. Rho에게 확인을 부탁하는 것은 데이터를 잃거나 앱을 쓰지 못하게 될 수 있을 때뿐이다 |

## 켜기

`.venv`나 웹 빌드가 없으면 먼저 준비한다.

```bash
CLAUDE_CODE_REMOTE=true CLAUDE_PROJECT_DIR=$PWD CLAUDE_ENV_FILE=/dev/null .claude/hooks/session-start.sh
export PATH=$PWD/.venv/bin:$PATH
```

```bash
python scripts/drive_app.py start      # 약 10초. 빠진 apt 패키지가 있으면 설치 명령을 알려 준다
python scripts/drive_app.py doctor
```

`start`는 영상 6개가 등록되고 썸네일까지 그려진 뒤에 돌아온다. 빈 라이브러리는 `start --empty`, 장면 모델 없이 만든 장면 색인까지 넣으려면 `start --scenes`다. 데이터는 임시 폴더에 있고 `--run <이름>`마다 따로라서 여러 개를 함께 켤 수 있다.

코드를 고쳤으면 `stop` 뒤 다시 `start`한다. `frontend/src`를 고쳤으면 그 전에 `npm --prefix frontend run build`를 한다. 이상하면 무엇보다 `doctor`를 먼저 돌린다. 죽은 프로세스, 오래된 빌드, 켠 뒤 바뀐 코드, 앱 로그의 오류를 알려 준다.

## 조작하기

```bash
python scripts/drive_app.py tree                                  # 지금 화면의 역할·이름. 이름은 여기서 얻는다
python scripts/drive_app.py click '제주 바다 산책' --role gridcell   # --double, --right
python scripts/drive_app.py key ctrl+4 Down Return                # X11 키 이름: Return Escape slash period Prior Next
python scripts/drive_app.py type '바다'
python scripts/drive_app.py wait '검색 결과 3개'                    # 웹 화면에 보일 때까지. --gone은 사라질 때까지
python scripts/drive_app.py wait --js 'document.activeElement.id === "library-grid"'   # 초점처럼 글자로 안 보이는 상태
python scripts/drive_app.py click --at 484 572                    # 재생 화면(Qt)은 tree에 없다. 키를 쓰거나 1100×720 좌표로 누른다
python scripts/drive_app.py reopen                                # 앱을 한 번 더 실행한다
```

기능별 길과 끝 상태는 [`features/`](features/README.md)에 있다. 바꾼 기능의 파일을 먼저 읽는다.

## 증거

```bash
python scripts/drive_app.py shot <이름>        # .local/drive-app/<run>/shots/<이름>.png
python scripts/drive_app.py sql 'SELECT ...'   # 앱 DB를 읽기 전용으로
```

- 조작은 `click`·`key`·`type`으로만 한다. `js`는 읽기에만 쓴다. `js`로 누르거나 브리지를 부른 것은 증거가 아니다.
- 누르기 전, 누른 뒤, 저장된 값(`sql`이나 다시 켠 화면)을 함께 남긴다.
- 고친 버그는 고치기 전 코드에서 같은 조작으로 실패하는 것도 남긴다.
- 스크린샷은 직접 열어 본다. PR에 붙일 그림은 `start --scale 2`로 찍는다.
- 자막은 데모 줄을 돌려주는 가짜 받아쓰기·번역이 미리 만든 것이다. 실제 받아쓰기·번역·장면 모델은 확인하지 않는다. 범용 API 번역은 `fake_openai_server.py`로([`features/translation.md`](features/translation.md)), 구독 CLI의 설치·로그인·번역은 앱에 넣은 가짜 배포처와 실행 파일로([`features/subscription-cli.md`](features/subscription-cli.md)), Gemma 로컬은 가짜 배포처·장치 확인·`llama-server`로([`features/gemma-local.md`](features/gemma-local.md)) 대기열까지 지나간다.

## 끄기

```bash
python scripts/drive_app.py stop
```

이 스크립트가 켠 프로세스와 임시 데이터만 치운다. `.local/drive-app/<run>/`의 스크린샷과 로그는 남고, 같은 이름으로 다시 `start`하면 지워진다. 보관할 것은 그 전에 옮긴다.

## Windows 러너의 실창 검사

GitHub Windows 러너에는 데스크톱이 있어 `--real`·`--verify` 검사가 돈다. 준비에 약 2분이 걸리고, 검사는 하나에 10~25초다.

1. [`windows-window-check.yml`](windows-window-check.yml)을 `.github/workflows/`에 복사하고 `BRANCH`를 작업 브랜치로, `checks`를 필요한 검사로 바꿔 push한다.
2. 실행 로그의 `RESULT`와 `failures=` 줄을 읽는다. 화면과 JSON은 `window-check` 아티팩트에 있다.
3. 병합 전에 `.github/workflows/`의 사본을 지운다.

간헐 실패는 `REPEAT`를 늘려 재현한다. 무거운 JS 계측은 타이밍을 바꿔 재현을 없애므로 실패한 순간의 상태만 남긴다.

### 설치된 앱 검사

`scripts/check_installed_app.py`는 설치 파일로 설치한 앱을 별도 프로세스로 켜고 Windows 마우스·키로 조작한다. `.github/workflows/windows-app-check.yml`이 매일 새벽 `main`에서 돌리고, 릴리스도 내보낼 설치 파일로 같은 워크플로를 돌려 통과해야 승인을 묻는다. 빌드에 약 5분, 검사에 약 10분이 걸려 PR 검사에는 넣지 않는다.

- `upgrade`: 배포 중인 버전을 설치해 태그·재생 기록·하이라이트를 만든 뒤 새 버전으로 덮어 설치하고, 만든 것이 모두 남는지 본다. 저장하는 표를 더하면 `KEPT`에 적는다.
- `scenarios`: 태그 제안·되돌리기·거절·배너, 종료 직전에 바꾼 값, 재생 중 종료, 종료 직후 다시 켜기와 덮어 설치, 재생이 시작되는 시간을 본다.
- `quits`: 앱 4개를 함께 켰다 끄기를 5분 동안 되풀이한다. 직접 실행할 때 `quits`를 켜야 돈다. `QUITS` 줄의 종료 코드가 모두 `0x0`이어야 한다. 함께 켜진 앱이 트레이 메뉴를 닫아 끄지 못한 횟수는 따로 적힌다. 2026-12-26에는 v1.3.0도 687번 모두 정상 종료해, 이 반복만으로는 종료 충돌이 고쳐졌다고 말할 수 없다.

설치·시작·종료·DB 이전을 바꿨으면 병합하기 전에 작업 브랜치에서 돌린다.

1. 워크플로의 `on:`에 `push: branches: [<작업 브랜치>]`를 잠깐 더해 push한다.
2. 로그의 `FAIL`과 `failures=`를 읽는다. 스크린샷은 `windows-app-check` 아티팩트에 있다. 아티팩트를 받을 수 없는 곳에서는 명령에 `--print-shots`를 붙여 로그(`SHOT <이름> <base64>`)로 받는다.
3. 병합 전에 더한 트리거를 지운다.

`upgrade`와 `scenarios`는 기본 데이터 폴더를 쓰므로 일회용 러너에서만 돌린다.

## 이 스킬 고치기

이 폴더와 `scripts/drive_app.py`, `scripts/check_installed_app.py`가 한 벌이다. 화면 이름이나 길이 바뀌면 같은 PR에서 `features/`를 고치고, `.agents/skills/verify-videocabinet/`에 그대로 복사한다(`tests/test_agent_skill_copies.py`가 확인한다).

<h1 align="center">
  <img src="assets/icon/app-icon.svg" alt="VideoCabinet 아이콘" width="64" valign="middle" />
  VideoCabinet
</h1>

<p align="center">
  <img src="https://img.shields.io/badge/Windows-x64-0078D4?style=flat" alt="지원 환경: Windows x64" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--or--later-4f46e5?style=flat" alt="라이선스: GPL-3.0-or-later" /></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.10 이상" />
  <a href="https://github.com/vananaHope/VideoCabinet/actions/workflows/windows-tests.yml"><img src="https://github.com/vananaHope/VideoCabinet/actions/workflows/windows-tests.yml/badge.svg?branch=main" alt="Windows tests" /></a>
</p>

<h2 align="center">PC의 영상을 한곳에 모아 보고, 대사로 장면을 찾습니다.</h2>

<p align="center">
  VideoCabinet은 Windows용 개인 영상 라이브러리입니다.<br />
  폴더의 영상을 모아 썸네일로 보여 주고, 창 안에서 재생하며, <b>자막을 자동으로 만들고 번역·다듬기</b>까지 합니다.
</p>

<h3 align="center">
  <a href="https://github.com/vananaHope/VideoCabinet/releases/latest"><ins>최신 버전 받기</ins></a>
  &nbsp;·&nbsp;
  <a href="docs/user-guide.md">사용 설명서 →</a>
</h3>

<p align="center">
  <img src="docs/assets/readme/library.png" alt="VideoCabinet 라이브러리 화면: 영상 카드 격자와 선택한 영상의 길이·시청·태그·자막 정보" width="960" />
</p>

## 주요 기능

<table>
  <tr>
    <td width="40%">
      <h3>재생과 하이라이트</h3>
      <p>mpv로 창 안에서 재생합니다(HEVC·AC3·DTS 등). 이어 보기, 배속, 대사 단위 이동·반복, 키 배치 변경을 지원합니다.</p>
      <p>재생 중 지점·구간을 하이라이트로 표시하고 메모와 태그를 남깁니다. 진행 막대에 마우스를 올리면 그 위치의 장면이 보입니다.</p>
    </td>
    <td><img src="docs/assets/readme/playback.png" alt="재생 화면: 번역 자막, 하이라이트 패널, 진행 막대 미리보기" width="100%" /></td>
  </tr>
  <tr>
    <td width="40%">
      <h3>자동 자막과 번역</h3>
      <p>GPU 받아쓰기(faster-whisper large-v3-turbo)로 원어 자막을 만들고, Codex·Claude CLI 또는 OpenCode Go(API)로 한국어 자막을 만듭니다.</p>
      <p>한국어 영상은 띄어쓰기·문장부호·오인식을 고친 <b>다듬은 자막</b>을 따로 만듭니다. 대기열과 자동 규칙(폴더·태그)으로 알아서 처리합니다.</p>
    </td>
    <td><img src="docs/assets/readme/queue.png" alt="자막 대기열 화면: 받아쓰는 중·대기·완료 상태와 진행률" width="100%" /></td>
  </tr>
  <tr>
    <td width="40%">
      <h3>대사 검색</h3>
      <p>제목·태그·하이라이트 메모와 원어·번역·외부 자막의 대사를 한꺼번에 찾습니다.</p>
      <p>결과를 고르면 그 장면부터 재생합니다.</p>
    </td>
    <td><img src="docs/assets/readme/search.png" alt="검색 화면: 대사에 '바다'가 나오는 장면 목록" width="100%" /></td>
  </tr>
  <tr>
    <td width="40%">
      <h3>하이라이트 모아보기</h3>
      <p>모든 영상의 하이라이트를 이어서 봅니다. 태그로 골라 볼 수 있고, 시청 기록과 별도로 복습을 기록합니다.</p>
    </td>
    <td><img src="docs/assets/readme/reel.png" alt="하이라이트 모아보기 화면: 영상별 하이라이트 구간과 메모·태그" width="100%" /></td>
  </tr>
  <tr>
    <td width="40%">
      <h3>추천</h3>
      <p>시청·하이라이트·태그를 근거로 지금 볼 만한 영상을 이어 보기, 다음 화 같은 이유별 줄로 보여 줍니다.</p>
    </td>
    <td><img src="docs/assets/readme/recommend.png" alt="추천 화면: 취향 맞춤과 이어 보기 줄" width="100%" /></td>
  </tr>
  <tr>
    <td width="40%">
      <h3>통계</h3>
      <p>시청 시간, 일별 차트, 많이 본 영상, 라이브러리 구성(길이·형식·해상도)을 보여 줍니다.</p>
    </td>
    <td><img src="docs/assets/readme/statistics.png" alt="통계 화면: 시청 시간 요약 카드와 일별 시청 차트" width="100%" /></td>
  </tr>
</table>

**이 밖에도**

- **라이브러리**: 감시 폴더를 하위 폴더까지 검사해 썸네일·제목·해상도를 표시합니다. 시리즈를 자동으로 묶고 태그를 붙입니다.
- **외부 자막**: 영상 옆 SRT·VTT·SMI를 가져와 함께 검색합니다.
- **백업**: 라이브러리를 ZIP으로 백업하고 되돌립니다. DB 형식을 올리기 전에는 자동으로 백업합니다.
- **트레이**: 창을 닫으면 트레이로 숨고, 한 번만 실행됩니다. 긴급 탈출 키나 트레이 **창 숨기기**로 일시정지하고 바로 숨길 수 있습니다.

화면 구성: Python + PySide6 창 안의 웹 UI(React·shadcn), 재생은 libmpv입니다.

<sub>스크린샷은 `scripts/readme_screenshots.py`가 만든 데모 라이브러리로 찍었습니다. 영상·제목·대사는 모두 지어낸 것입니다.</sub>

## 설치해서 쓰기

1. [Releases](https://github.com/vananaHope/VideoCabinet/releases/latest)에서 `MyVideoManager-Setup-<버전>.exe`를 받아 실행합니다. 관리자 권한은 필요 없습니다.
2. 시작 메뉴에서 **VideoCabinet**을 엽니다.
3. **폴더 관리(Ctrl+7) → 감시 폴더 추가**로 영상 폴더를 등록합니다.

- **처음 자동 자막을 만들 때** CUDA 라이브러리와 Whisper large-v3-turbo 모델(합계 약 2.9 GB)을 내려받습니다. NVIDIA GPU와 드라이버가 필요합니다.
- **번역**에는 Codex·Claude CLI 가운데 하나를 설치해 로그인하거나, OpenCode Go 키를 등록해야 합니다(설정 → 번역).
- 코드 서명을 하지 않아 SmartScreen 경고가 뜰 수 있습니다. Release의 `.sha256`으로 파일을 검증할 수 있습니다.
- 업데이트나 제거 전에는 트레이에서 **완전 종료**하세요. 새 버전을 덮어 설치해도 데이터는 남습니다.

| 위치 | 내용 |
|---|---|
| `%LOCALAPPDATA%\Programs\MyVideoManager` | 설치 폴더. 제3자 라이선스는 `THIRD-PARTY-NOTICES.txt`, `licenses/`에 있습니다. |
| `~\.my-video-manager` | 데이터 폴더: 라이브러리 DB, 썸네일, 모델, `backups/`, `logs/`. 제거해도 남습니다. |

## 기본 조작

| 키 | 화면 이동 |
|---|---|
| Ctrl+1 ~ 8 | 라이브러리 · 추천 · 모아보기 · 검색 · 자막 대기열 · 통계 · 폴더 관리 · 설정 |
| Alt+S | 설정(재생 중에는 설정 메뉴) |
| F1 | 키 안내: 앱 전체 키와 지금 화면의 키(웹 화면은 탭 줄의 ⌨ 단추로도 열림) |
| Esc | 재생을 끝내고 직전 화면으로 |
| Ctrl+Shift+H | 긴급 탈출: 일시정지하고 창을 트레이로 숨김(키 배치에서 바꿀 수 있음, 트레이 열기로 같은 장면에 복귀) |
| Ctrl+Shift+R | 영상 전체에서 무작위 재생(키 배치에서 바꿀 수 있음, 대화상자·IME 조합 중 무시) |

| 키 | 재생 화면(설정 → 키 배치에서 바꿀 수 있음) |
|---|---|
| Enter | 재생 / 일시정지 |
| ← / → · `,` | 5초 뒤로 / 앞으로 · 3초 뒤로 |
| ↑ / ↓ | 속도 +0.25 / −0.25 |
| Insert / Delete | 지점 하이라이트 / 구간 하이라이트 시작·끝 |
| Home / End | 이전 / 다음 하이라이트 |
| PgUp / PgDn | 이전 / 다음 영상(시리즈에서는 이전 / 다음 화) |
| `/` · `.` | 자막 켜기·끄기 · 원어 ↔ 번역(다듬은) 자막 전환 |
| `;` | 하이라이트 패널 접기 / 펴기 |
| 9 / 0 · M | 음량 5% 내리기 / 올리기 · 음소거 |
| A | 음성 트랙 바꾸기(고른 트랙은 영상마다 기억) |

재생 화면 아래 조작 줄의 ⏮ ⏸ ⏭·◆ 지점·【 구간·속도 목록·🔊 음량(음량 막대·음소거·음량 평준화·음성 트랙)·자막·⌨ 키 안내·⛶ 전체 화면 단추도 같은 명령을 실행하며, 툴팁에 지금 키가 보입니다. 재생 메뉴(⋯)의 **설정**은 Alt+S와 같습니다.

자세한 사용법은 **[사용 설명서](docs/user-guide.md)**를 보세요.

## 문서

| 문서 | 내용 |
|---|---|
| [사용 설명서](docs/user-guide.md) | 기능별 동작, 시청 상태 판정, 자막 검수와 SRT 내보내기, 백업 복원 |
| [개발 문서](docs/development.md) | 소스에서 준비·실행·테스트, CI, 웹 개발 서버, 새 웹 페이지 추가 |
| [릴리스 문서](docs/release.md) | 설치 파일 빌드, Release 발행, 업데이트 서명 키 |
| [검증 문서](docs/verification.md) | 화면 검사 스크립트와 실창에서 직접 확인할 항목 |
| [내부 동작](docs/internals/README.md) | 모듈 구조, 코어 API, DB 이전, 기능별 구현 메모 |
| [GLOSSARY.md](GLOSSARY.md) · [docs/adr/](docs/adr/) | 도메인 용어 · 설계 결정 기록 |
| [AGENTS.md](AGENTS.md) | 에이전트 작업 규칙(커밋·PR 메시지는 한국어) |

## 개발

Windows x64에서 저장소 루트의 PowerShell로 `scripts/setup.ps1`을 실행하면 개발 환경을 준비하고 테스트까지 돌립니다.
필요한 도구, 자주 쓰는 명령, 완료 조건은 [개발 문서](docs/development.md)를 보세요.

## 라이선스

VideoCabinet은 [GPL-3.0-or-later](LICENSE)로 배포합니다. 설치 파일에 함께 담긴 제3자 구성 요소의 라이선스는 설치 폴더의 `THIRD-PARTY-NOTICES.txt`와 `licenses/`에 있습니다.

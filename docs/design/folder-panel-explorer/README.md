# 폴더 패널과 폴더 위치 줄: 전후 화면

Linux 컨테이너의 Qt offscreen(소프트웨어 그리기)에서 만든 데모 라이브러리(감시 폴더 둘, 영상 102개)를 1100×720 창, 화면 배율 2로 찍었다. Windows 실창이 아니다.

- `before/`: 변경 전(main `1fc0474`, v1.2.0).
- `after/`: 변경 후.

| 장면 | 파일 |
|---|---|
| 패널을 열고 `영상 › 애니 › 2024`를 고름 | `before/before-1-panel-open.png`, `after/after-1-panel-open.png` |
| 같은 상태에서 패널을 닫음(전: 영상 전체로 돌아감, 후: 고른 폴더 그대로) | `before/before-2-panel-closed-shows-all.png`, `after/after-2-panel-closed-folder-kept.png` |
| 깊은 폴더에서 창을 760px로 좁혀 앞쪽 폴더가 "…"로 접힌 폴더 위치 줄(줄만 잘라 냄) | `after/after-3-long-location-folded.png` |
| 패널 폭을 22rem으로 넓힘 | `after/after-4-wide-panel.png` |

## 폴더 카드와 "하위 폴더 포함"

같은 데모 라이브러리와 같은 방법으로 찍었다. `cards/before-*`는 폴더 패널과 폴더 위치 줄까지만 들어간 상태(폴더 카드 전)다.

| 장면 | 파일 |
|---|---|
| `영상 › 애니`를 고름(전: 하위 폴더의 영상 35개가 한데, 후: 폴더 카드 둘과 바로 든 영상 둘) | `cards/before-1-folder-mixed.png`, `cards/after-1-folder-cards.png` |
| "하위 폴더 포함"을 켬(폴더 카드 대신 하위 폴더의 영상까지) | `cards/after-2-include-subfolders-on.png` |
| 검색어가 있는 동안("하위 폴더 포함"이 켜진 채 잠기고 "하위 폴더까지 찾는 중"·"검색어 지우기"가 보임) | `cards/after-3-searching-subfolders.png` |
| 패널을 닫고 감시 폴더를 봄(폴더 카드만 있는 폴더, 고른 폴더 카드의 상세와 "들어가기") | `cards/after-4-folder-cards-only-panel-closed.png` |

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

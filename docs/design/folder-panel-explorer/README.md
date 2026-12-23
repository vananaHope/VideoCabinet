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

## 폴더 메뉴·폴더에서 보기·글자로 찾기·하위 폴더 목록

시험용 라이브러리(감시 폴더 하나, 영상 52개)를 같은 방법(Qt offscreen, 1100×720 창, 화면 배율 2)으로 찍었다. `menu/before-*`는 폴더 카드까지 들어간 상태(main `e4edfb6`)다. Windows 탐색기가 열리는 모습과 실제 한글 입력기는 여기에 없다(Windows 실창에서 확인).

| 장면 | 파일 |
|---|---|
| 폴더 위치 줄(전: `›`는 글자, 후: `›`가 단추이고 지금 폴더 뒤에도 붙어 하위 폴더 목록을 엶) | `menu/before-1-location-bar.png`, `menu/after-1-location-subfolder-list.png` |
| 하위 폴더만 있는 폴더의 툴바 개수(전: "표시 0개", 후: "표시 폴더 2개 · 영상 0개") | `menu/before-2-folders-only-count.png`, `menu/after-2-folders-only-count.png` |
| 폴더 패널에서 고르지 않은 폴더를 우클릭한 폴더 메뉴(메뉴가 열린 행은 면으로 보이고 폴더는 옮기지 않음) | `menu/after-3-panel-folder-menu.png` |
| 폴더 카드의 폴더 메뉴(모두 펴기·접기 없음) | `menu/after-4-folder-card-menu.png` |
| 영상 메뉴의 "폴더에서 보기"("재생" 바로 뒤) | `menu/after-5-video-menu-show-in-folder.png` |
| 같은 영상이 두 폴더에 있을 때 "폴더에서 보기"가 묻는 창 | `menu/after-6-choose-folder-dialog.png` |
| 폴더 패널에서 "영화"를 쳐서 옮긴 뒤(키로 다루는 동안의 초점 윤곽선, 키 표시의 "글자 이름으로 찾기") | `menu/after-7-type-to-find.png` |

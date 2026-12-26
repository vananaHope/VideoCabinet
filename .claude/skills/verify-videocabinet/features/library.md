# 라이브러리

등록한 영상을 카드로 보고, 고르고, 태그를 붙이고, 재생을 시작하는 첫 화면이다.

## 하위 기능

- 카드를 고르면 오른쪽에 그 영상의 상세 정보가 나온다.
- 제목 빠른 검색과 필터로 목록을 줄인다.
- 상세의 **태그 편집**에서 태그를 붙인다. 변경은 즉시 저장된다.
- 카드를 우클릭하면 작업 메뉴가 나온다.

## 들어가는 길(사용자 관점)

앱을 켜면 바로 이 화면이다. 다른 탭에서는 `Ctrl+1`이나 **라이브러리**를 누른다. 태그 편집은 상세의 단추와 우클릭 메뉴 두 곳에서 열린다.

## drive_app으로 조작하기

```bash
d() { python scripts/drive_app.py --run library "$@"; }
d start
d click '심해의 빛 1화' --role gridcell
d click '태그 편집' --role button
d wait '영상 태그'
d type '해양'
d key Return
d shot tag-dialog
d sql "SELECT tags.name FROM video_tags JOIN tags ON tags.id = tag_id JOIN videos ON videos.id = video_id WHERE title = '심해의 빛 1화'" | grep -x '해양'
d key Escape
d wait '영상 태그' --gone
d click '알프스 트레킹' --role gridcell --right
d tree | grep -P '^menuitem\t태그 편집'
d key Escape
d click '영상 제목 빠른 검색'
d type '바다'
d wait '표시 1개'
d shot quick-search
d stop
```

끝 상태: `video_tags`에 줄이 생기고, 제목 검색 뒤 `등록 영상 6개 · 표시 1개`가 보인다.

## 함정

- 카드 이름은 제목 뒤에 길이·시청 상태가 붙는다. 줄(`row`)도 같은 글자를 담으므로 `--role gridcell`을 준다.
- 목록은 보이는 행만 그린다. 화면 밖 카드는 `tree`에 없을 수 있다.
- 시작 직후 왼쪽 아래 안내가 카드 아랫부분을 가린다. 클릭은 카드 가운데로 가므로 막히지 않지만, 스크린샷 전에는 **안내 닫기**를 누른다.

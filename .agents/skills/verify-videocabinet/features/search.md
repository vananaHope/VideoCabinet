# 검색

제목·파일 이름·태그·메모·자막을 한 번에 찾고, 찾은 장면부터 재생한다.

## 하위 기능

- 입력하는 동안 결과가 바뀌고 일치한 글자에 밑줄이 그어진다.
- 자막·메모 결과는 그 시각부터, 제목 결과는 이어보기 규칙으로 재생한다.
- 재생에서 돌아오면 검색어·결과·선택이 그대로다. 새로 찾은 결과는 뒤에 붙는다.
- 결과 목록에서 `Space`를 누르는 동안 5초 구간을 미리 보고(검색 미리보기), 떼면 닫힌다. 시청 기록은 남지 않는다.
- 미리보는 중 `H`는 그 장면을 하이라이트로 저장한다. 비슷한 것이 있으면 저장하지 않고 알리며, 저장하면 8초 동안 되돌릴 수 있다.

## 들어가는 길(사용자 관점)

`Ctrl+4`나 **검색** 탭이다. 라이브러리의 **제목 검색** 칸은 목록만 줄이는 다른 기능이다.

## drive_app으로 조작하기

```bash
d() { python scripts/drive_app.py --run search "$@"; }
d start
d key ctrl+4
d type '절반쯤'
d wait '검색 결과 1개'
d shot results
d key Down Return
sleep 3
d shot playing-from-scene
d key Escape
d wait '검색 결과 1개'
d wait --js 'document.getElementById("search-query").value === "절반쯤" && document.activeElement.id === "search-results"'
d sql "SELECT last_position BETWEEN 5 AND 15 FROM viewings" | grep -x 1
d stop
```

끝 상태: 재생이 자막 시각인 5초부터 시작하고, 돌아온 뒤 검색어와 결과 목록의 초점이 남는다.

## 함정

- `type`은 완성된 글자를 키로 보낸다. 한글 조합 중 동작(IME)은 확인되지 않는다.
- `key`는 누르고 바로 떼므로 `Space`를 누르고 있는 미리보기는 이 도구로 볼 수 없다. Windows에서 `scripts/check_search_preview.py --real`(실제 창·mpv·키)과 `--offscreen`(배치 화면)으로 확인한다.
- 장면 검색(그림으로 찾기)은 1.5 GB 모델이 필요해 여기서는 결과가 나오지 않는다.

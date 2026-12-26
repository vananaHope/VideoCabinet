# 비슷한 영상 제안

태그가 붙은 영상과 화면이 닮은 영상을 찾아, 고른 영상에 그 태그를 한 번에 붙인다.

## 하위 기능

- 장면 색인이 끝난 예시가 2편 이상이면 닮은 영상을 최대 20편 보인다.
- 체크박스는 처음에 모두 꺼져 있다. 고른 영상에만 태그가 붙는다.
- 붙인 영상은 목록에서 빠지고, 늘어난 예시로 다시 찾는다.
- 붙인 직후 8초 동안 **되돌리기**로 그때 새로 붙은 태그만 뗀다. 창을 닫으면 남은 시간 동안 앱 안내에 이어서 보인다.
- 예시가 모자라거나 닮은 영상이 없으면 까닭을 보인다.

## 들어가는 길(사용자 관점)

라이브러리에서 태그 조건을 하나만 걸면 조건 칩 줄 끝에 **비슷한 영상 제안**이 나온다. **태그 편집** → **모든 태그 관리**에서 태그를 고른 뒤 같은 이름의 단추를 눌러도 열린다.

## drive_app으로 조작하기

`--scenes`는 장면 모델 없이 만든 장면 색인을 넣는다. `여행` 폴더의 세 영상이 서로 같고 `다큐` 폴더의 세 영상과는 다르다.

```bash
d() { python scripts/drive_app.py --run tag-suggestions "$@"; }
d start --scenes
for title in '알프스 트레킹' '제주 바다 산책'; do
  d click "$title" --role gridcell
  d click '태그 편집' --role button
  d wait '영상 태그'
  d type '여행'
  d key Return
  d wait --js '[...document.querySelectorAll("[data-dialog-frame] [role=option]")].some(o => o.textContent.startsWith("여행"))'
  d key Escape
  d wait '영상 태그' --gone
done
d click '필터' --role button
d click '여행 2' --role option
d key Escape
d wait '표시 2개'
d click '비슷한 영상 제안' --role button
d wait '장면 색인 완료된 6편 기준'
d wait '후보 1편 · 0편 고름'
d shot candidates
d key Tab space
d wait '후보 1편 · 1편 고름'
d click '고른 1편에 태그 붙이기' --role button
d wait '1편에 태그를 붙였습니다.'
d shot attached
d sql "SELECT count(*) FROM video_tags" | grep -x 3
d click '되돌리기' --role button
d wait '1편에서 태그를 다시 뗐습니다.'
d wait '후보 1편 · 0편 고름'
d shot undone
d sql "SELECT count(*) FROM video_tags" | grep -x 2
d click 'Iceland Ring Road' --role checkbox
d wait '후보 1편 · 1편 고름'
d click '고른 1편에 태그 붙이기' --role button
d wait '1편에 태그를 붙였습니다.'
d key Escape
d wait '표시 3개'
d shot closed
d click '되돌리기' --role button
d wait '표시 2개'
d wait --js 'document.activeElement !== document.body'
d shot closed-undone
d sql "SELECT count(*) FROM video_tags" | grep -x 2
d click '비슷한 영상 제안' --role button
d wait '후보 1편 · 0편 고름'
d click 'Iceland Ring Road' --role checkbox
d click '고른 1편에 태그 붙이기' --role button
d wait '1편에 태그를 붙였습니다.'
d wait '1편에 태그를 붙였습니다.' --gone
d wait '비슷한 영상을 찾지 못했습니다.'
d shot expired
d sql "SELECT count(*) FROM video_tags JOIN videos ON videos.id = video_id WHERE title = 'Iceland Ring Road'" | grep -x 1
d sql "SELECT count(*) FROM video_tags" | grep -x 3
d key Escape
d wait '표시 3개'
d stop
```

끝 상태: 되돌릴 때마다 `video_tags`가 3줄에서 2줄로 줄고, 마지막에는 8초가 지나 되돌리기가 사라진다. `다큐` 영상은 제안에 나오지 않고, `여행` 태그가 세 영상에 붙는다.

## 함정

- 장면 벡터가 합성 값이라 실제로 닮은 영상을 잘 고르는지는 확인되지 않는다. 점수 기준의 근거는 `docs/adr/0012-video-summary-vector-for-similar-videos.md`에 있다.
- 후보 수별 배치, 예시 부족, 요약을 만드는 동안의 진행 문구는 `scripts/check_web_similar_videos.py`가 본다.

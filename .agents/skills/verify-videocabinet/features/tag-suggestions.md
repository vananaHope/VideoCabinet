# 비슷한 영상 제안

태그가 붙은 영상과 화면이 닮은 영상을 찾아, 고른 영상에 그 태그를 한 번에 붙인다.

## 하위 기능

- 장면 색인이 끝난 예시가 2편 이상이면 닮은 영상을 최대 20편 보인다.
- 체크박스는 처음에 모두 꺼져 있다. 고른 영상에만 태그가 붙는다.
- 붙인 영상은 목록에서 빠지고, 늘어난 예시로 다시 찾는다.
- 붙인 직후 8초 동안 **되돌리기**로 그때 새로 붙은 태그만 뗀다. 창을 닫으면 남은 시간 동안 앱 안내에 이어서 보인다.
- 카드의 **×**(제안 거절)는 그 영상을 이 태그의 제안에서 영구히 뺀다. 파일을 옮기거나 앱을 다시 켜도 남고, 그 태그를 직접 붙이면 풀린다.
- 영상에 태그를 직접 붙여 제안할 영상이 생기면 라이브러리 칩 줄 오른쪽에 배너 한 줄이 뜬다. **보기**는 제안 창을 열고, **×**는 그 태그에 새 예시가 생길 때까지 배너를 막는다(다시 켜도 유지).
- 라이브러리에서 폴더를 골랐으면 창의 **현재 폴더만**이 후보를 그 폴더와 하위 폴더로 좁힌다.
- 예시가 모자라거나 닮은 영상이 없으면 까닭을 보인다.

## 들어가는 길(사용자 관점)

라이브러리에서 태그 조건을 하나만 걸면 조건 칩 줄 끝에 **비슷한 영상 제안**이 나온다. **태그 편집** → **모든 태그 관리**에서 태그를 고른 뒤 같은 이름의 단추를 눌러도 열린다. 태그를 붙인 뒤 뜨는 배너의 **보기**로도 열린다.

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
d wait --js 'document.activeElement.textContent === "닫기"'
d key Tab
d wait --js 'document.activeElement.matches("[data-suggestion] [role=checkbox]")'
d key space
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
```

끝 상태: 되돌릴 때마다 `video_tags`가 3줄에서 2줄로 줄고, 마지막에는 8초가 지나 되돌리기가 사라진다. `다큐` 영상은 제안에 나오지 않고, `여행` 태그가 세 영상에 붙는다.

제안 거절은 이어서 확인한다. `Iceland Ring Road`의 태그를 떼어 다시 후보로 만들고, 거절한 뒤 파일 이름을 바꾸고 앱을 완전히 껐다 켠다.

```bash
detach() {
  d click 'Iceland Ring Road' --role gridcell
  d click '태그 편집' --role button
  d wait '붙은 태그 · 1'
  d click '선택한 태그 떼기' --role button
  d wait '붙은 태그 · 0'
  d key Escape
  d wait '표시 2개'
}
detach
d click '비슷한 영상 제안' --role button
d wait '후보 1편 · 0편 고름'
d shot before-dismiss
d click 'Iceland Ring Road 제안 거절' --role button
d wait '비슷한 영상을 찾지 못했습니다.'
d shot dismissed
d sql "SELECT count(*) FROM dismissed_suggestions JOIN videos USING (fingerprint) WHERE title = 'Iceland Ring Road' AND NOT excluded" | grep -x 1
d key Escape
file=$(d sql "SELECT path FROM locations JOIN videos ON videos.id = video_id WHERE title = 'Iceland Ring Road'" | tail -1)
mv "$file" "$(dirname "$file")/새 이름.mp4"
d key ctrl+7
d click '다시 검사' --role button
until d sql "SELECT path FROM locations" | grep '새 이름.mp4'; do sleep 1; done
d key ctrl+8
d click '완전 종료' --role button
d wait '앱을 완전히 종료할까요?'
d click '완전 종료' --role button
sleep 3
d reopen
d wait '표시 2개'
d click '비슷한 영상 제안' --role button
d wait '비슷한 영상을 찾지 못했습니다.'
d shot dismissed-after-restart
d key Escape
d click '모두 지우기' --role button
d click 'Iceland Ring Road' --role gridcell
d click '태그 편집' --role button
d wait '영상 태그'
d type '여행'
d key Return
d wait '붙은 태그 · 1'
d key Escape
d sql "SELECT count(*) FROM dismissed_suggestions" | grep -x 0
d click '필터' --role button
d click '여행 3' --role option
d key Escape
d wait '표시 3개'
detach
d click '비슷한 영상 제안' --role button
d wait '후보 1편 · 0편 고름'
d shot back-after-attach
d stop
```

끝 상태: 거절하면 `dismissed_suggestions`에 한 줄이 생기고, 이름을 바꾸고 다시 켜도 제안이 비어 있다. 태그를 직접 붙이면 그 줄이 사라지고, 다시 떼면 후보로 돌아온다.

### 배너와 현재 폴더만

새로 켠 앱에서 한다. `다큐`의 세 영상도 서로 같으므로 태그 둘로 배너를 두 번 본다.

```bash
d() { python scripts/drive_app.py --run suggestion-banner "$@"; }
open_tags() { d click "$1" --role gridcell; d click '태그 편집' --role button; d wait '영상 태그'; }
attach() { open_tags "$1"; d type "$2"; d key Return; d wait '붙은 태그 · 1'; d key Escape; d wait '영상 태그' --gone; }
detach() { open_tags "$1"; d click '선택한 태그 떼기' --role button; d wait '붙은 태그 · 0'; d key Escape; d wait '영상 태그' --gone; }
no_banner() { sleep 2; d wait --js '!document.querySelector("[aria-label=\"비슷한 영상 제안 알림\"]")'; }
d start --scenes
attach '알프스 트레킹' '여행'
no_banner
attach '제주 바다 산책' '여행'
d wait '태그와 비슷한 영상 1편 제안'
d shot banner
d click '보기' --role button
d wait '후보 1편 · 0편 고름'
d shot banner-opened
d key Escape
no_banner

attach '심해의 빛 1화' '심해'
attach '심해의 빛 2화' '심해'
d wait '태그와 비슷한 영상 1편 제안'
d click '비슷한 영상 제안 알림 닫기' --role button
no_banner
d wait --js 'document.activeElement !== document.body'
d sql "SELECT count(*) FROM closed_suggestion_offers" | grep -x 2
d key ctrl+8
d click '완전 종료' --role button
d wait '앱을 완전히 종료할까요?'
d click '완전 종료' --role button
sleep 3
d reopen
d wait '표시 6개'
detach '심해의 빛 2화'
attach '심해의 빛 2화' '심해'
no_banner
d shot closed-stays-closed
detach '심해의 빛 1화'
attach '심해의 빛 3화' '심해'
d wait '태그와 비슷한 영상 1편 제안'
d shot back-with-a-new-example

d click '폴더 패널' --role button
d click '다큐' --role treeitem
d wait '표시 3개'
d click '필터' --role button
d click '여행 2' --role option
d key Escape
d click '비슷한 영상 제안' --role button
d wait '후보 1편 · 0편 고름'
d click '현재 폴더만' --role checkbox
d wait '‘다큐’ 폴더에는 없습니다.'
d shot folder-only-empty
d click '현재 폴더만' --role checkbox
d wait '후보 1편 · 0편 고름'
d key Escape
d click '여행' --role treeitem
d click '비슷한 영상 제안' --role button
d wait '후보 1편 · 0편 고름'
d click '현재 폴더만' --role checkbox
d wait --js 'document.querySelector("[aria-label=\"현재 폴더만\"]").getAttribute("aria-checked") === "true"'
d wait '후보 1편 · 0편 고름'
d shot folder-only-subfolder
d stop
```

끝 상태: 첫 태그에는 배너가 없고 두 번째에 뜬다. 닫은 배너는 다시 켜고 같은 영상을 뗐다 붙여도 안 뜨고, 새 영상(`심해의 빛 3화`)에 붙이면 뜬다. `다큐`에서는 `여행` 후보가 없고, `여행`에서는 하위 폴더 `해외`의 `Iceland Ring Road`가 나온다.

## 함정

- 장면 벡터가 합성 값이라 실제로 닮은 영상을 잘 고르는지는 확인되지 않는다. 점수 기준의 근거는 `docs/adr/0012-video-summary-vector-for-similar-videos.md`에 있다.
- 데모에서는 후보가 한 편뿐이다. 거절한 뒤 초점이 다음 카드로 가는지와 두 번 눌러도 한 편만 거절하는지는 `scripts/check_web_similar_videos.py`가 본다.
- 후보 수별 배치, 예시 부족, 요약을 만드는 동안의 진행 문구는 `scripts/check_web_similar_videos.py`가 본다.

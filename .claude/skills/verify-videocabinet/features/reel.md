# 하이라이트 모아보기

모든 영상의 하이라이트를 한 목록으로 보고 이어서 재생한다.

## 하위 기능

- 고른 항목부터, 또는 처음부터 차례로 재생한다.
- `\`로 반복을 켜고 끈다. `Home`·`End`로 항목을 옮긴다.

## 들어가는 길(사용자 관점)

`Ctrl+3`이나 **모아보기** 탭이다. 하이라이트가 없으면 목록이 비어 있으므로 먼저 재생 중에 `Insert`로 만든다.

## drive_app으로 조작하기

```bash
d() { python scripts/drive_app.py --run reel "$@"; }
d start
for title in '심해의 빛 1화' '심해의 빛 2화'; do
  d click "$title" --role gridcell
  d key Return
  sleep 3
  d key Insert
  sleep 1
  d key Escape
  d wait '하이라이트 · 1'
done
d key ctrl+3
d wait '심해의 빛 2화'
d tree | grep -cP '^option\t심해의 빛' | grep -x 2
d shot list
d key Return
sleep 2
d key backslash
sleep 1
d shot playing-repeat-on
d key Escape
d wait --js 'document.activeElement.getAttribute("aria-label") === "모든 영상의 하이라이트"'
d stop
```

끝 상태: 재생 화면 위쪽에 `하이라이트 1/1 · 반복 켜짐`이 보이고, `Esc`를 누르면 모아보기 목록으로 돌아와 초점이 목록에 있다.

## 함정

- 하이라이트를 만든 직후 첫 재생 위치는 이어보기 규칙을 따른다. 시각을 정확히 맞춰야 하면 `sql`로 `highlights.start`를 읽는다.

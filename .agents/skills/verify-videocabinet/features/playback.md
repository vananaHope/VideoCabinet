# 재생

영상을 실제 mpv로 재생하고 이동하며, 하이라이트를 남기고, 자막을 바꾼다.

## 하위 기능

- 재생·일시정지, 5초 이동, Esc로 목록 복귀.
- `Insert`로 지금 시각에 지점 하이라이트를 남긴다.
- `/`는 자막 표시, `.`는 원어와 번역 전환이다.
- 멈춘 위치를 저장했다가 다음 재생에서 이어 본다.

## 들어가는 길(사용자 관점)

카드에서 `Enter`나 더블클릭, 상세의 **재생**, 우클릭 메뉴의 **재생**이다. 검색·추천·모아보기에서도 재생으로 들어오고, `Esc`를 누르면 출발한 탭으로 돌아간다.

## drive_app으로 조작하기

```bash
d() { python scripts/drive_app.py --run playback "$@"; }
d start
d click '알프스 트레킹' --role gridcell
d key Return
sleep 5
d shot original-subtitle
d key period
sleep 4
d shot translated-subtitle
d key Insert Right Right
sleep 1
d key Escape
d wait '보다 만'
d wait '하이라이트 · 1'
d shot returned
d wait --js 'document.activeElement.id === "library-grid"'
d sql "SELECT count(*) FROM highlights" | grep -x 1
d sql "SELECT count(*) FROM viewings WHERE ended_at IS NOT NULL AND last_position > 12" | grep -x 1
d stop
```

끝 상태: 첫 그림에 원어 `The ridge is right above us.`, 둘째 그림에 번역 `능선이 바로 위예요.`가 있다. 돌아온 카드에 **보다 만**이 붙고 초점은 격자에 있다. 시청 기록이 한 줄로 닫혔다.

## 함정

- 재생 화면은 Qt라 `tree`와 `wait`가 읽지 못한다. 재생 중 상태는 `shot`과 `sql`로 확인한다. `wait`와 이름으로 누르는 `click`은 웹 화면이 앞에 있을 때만 된다.
- 키를 누르면 조작 줄이 3초쯤 떠서 자막 자리를 덮는다. 자막은 조작 줄이 사라진 뒤에 찍는다.
- 영상 위의 시계 글자는 데모 영상에 그려 둔 재생 시각이다. 이동이 맞는지 그림만으로 알 수 있다.
- 원어·번역 자막은 `알프스 트레킹`에만 있다. `제주 바다 산책`은 옆의 srt를 mpv가 직접 읽어 5초와 20초에 보여 준다. 이때도 자막 단추는 **자막 없음**이다.
- 소리는 내지 않는다. 음량·음소거는 단추 표시까지만 확인된다.
- 재생 중 대화상자는 그려질 때까지 투명하다. 컴포지터가 없으면 투명한 창도 보이므로, 늦게 뜨거나 이전 목록이 비치는지는 앱의 `DISPLAY`에서 `picom --backend xrender`를 켜고(`apt-get install picom`) 확인한다.
- Linux에는 OCR이 없어 **화면 자막 영역 정하기**로 영역을 만들 수 없다. 지우기 확인 창은 앱 DB의 `onscreen_subtitle_regions`에 한 줄을 넣은 뒤 메뉴에서 영역을 누르고 `Delete`로 연다.

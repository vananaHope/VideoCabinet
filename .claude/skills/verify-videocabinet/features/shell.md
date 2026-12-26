# 앱 공통 동작

탭 이동, 키 안내, 키 배치, 창 숨기기와 종료처럼 어느 화면에서나 쓰는 동작이다.

## 하위 기능

- `Ctrl+1`~`Ctrl+8`로 탭을 옮긴다.
- `F1`로 키 안내를 열고 닫는다.
- 긴급 탈출(`Ctrl+Shift+H`)은 창을 숨긴다. 앱을 다시 실행하면 같은 탭이 나온다.
- **완전 종료**는 확인을 받고 앱을 끝낸다. 바꾼 설정은 다음 실행에 남는다.

## 들어가는 길(사용자 관점)

탭은 위쪽 단추로도 옮긴다. 키 안내는 오른쪽 위 자판 단추로도 연다. 키 배치와 완전 종료는 `Ctrl+8`이나 `Alt+S`로 여는 설정에 있다. 숨긴 창은 트레이나 바로가기로 다시 연다.

## drive_app으로 조작하기

```bash
d() { python scripts/drive_app.py --run shell "$@"; }
d start
d key ctrl+6
d wait '일별 시청'
d key F1
d wait '키 안내 · 통계'
d shot key-guide
d key F1
d wait '키 안내 · 통계' --gone
d key ctrl+shift+h
sleep 1
d shot hidden
! d doctor
d reopen
d wait '일별 시청'
d key ctrl+8
d click '키 배치' --role button
d click '5초 앞으로 키 바꾸기' --role button
d key l
d click '적용' --role button
d shot rebound
d click '일반' --role button
d click '완전 종료' --role button
d wait '앱을 완전히 종료할까요?'
d click '완전 종료' --role button
sleep 3
! d doctor
d reopen
d key ctrl+8
d click '키 배치' --role button
d tree | grep -P '^cell\tL 기본: →'
d stop
```

끝 상태: 숨긴 뒤 `doctor`가 활성 창이 없다고 하고, 완전 종료 뒤에는 앱 프로세스가 없다고 한다. 다시 켠 앱의 키 배치에 `L`이 남는다.

## 함정

- 시스템 트레이가 없어 트레이 메뉴는 열 수 없다. 숨긴 창은 `reopen`으로만 연다. 트레이 메뉴의 완전 종료는 설치된 앱 검사가 본다.
- 마지막 탭은 다시 켤 때 기억하지 않는다. 완전 종료 뒤에는 라이브러리에서 시작한다.

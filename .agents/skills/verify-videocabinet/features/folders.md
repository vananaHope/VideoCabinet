# 폴더 관리

감시 폴더를 더하고 빼며, 폴더에 생긴 영상을 자동으로 목록에 넣는다.

## 하위 기능

- **감시 폴더 추가**는 폴더 선택 창을 열고, 고르면 바로 검사한다.
- 자동 감지가 켜져 있으면 새 파일이 몇 초 안에 등록된다.
- 새 영상의 최소 길이(기본 60초)보다 짧은 영상은 등록하지 않는다.
- **중복 정리**는 위치가 둘 이상인 영상을 그룹으로 보이고, 확인한 복사본만 휴지통으로 옮긴다.
- 중복 정리의 **다른 화질·유사 영상**은 장면 색인을 마친 영상끼리 견줘 비교하고, 서로 다른 영상이면 무시한다. **원본만 남기기…**는 나머지 영상의 파일을 휴지통으로 옮기고 기록을 원본에 합친 뒤 제외한다. 그룹마다 따로 확인한다.

## 들어가는 길(사용자 관점)

`Ctrl+7`이나 **폴더 관리** 탭이다. 자동 감지 스위치는 설정의 **일반**에 있다. 중복 정리는 통계의 **복사본 있는 영상**으로도 열린다.

## drive_app으로 조작하기

```bash
d() { python scripts/drive_app.py --run folders "$@"; }
d start
videos=$(d doctor | sed -n 's/^영상 폴더: //p')
extra="$(dirname "$videos")/새 폴더"
mkdir "$extra"
# 내용이 같으면 같은 영상의 다른 위치로 묶이므로 끝에 한 글자를 더해 다른 영상으로 만든다.
{ cat "$videos/여행/제주 바다 산책.mp4"; printf a; } > "$extra/추가한 영상.mp4"
d key ctrl+7
d click '감시 폴더 추가' --role button
sleep 1
d shot folder-dialog
d type "$extra"
d key Return
d wait '새 폴더'
d sql "SELECT count(*) FROM watched_folders" | grep -x 2
d key ctrl+1
d wait '추가한 영상'
{ cat "$videos/여행/제주 바다 산책.mp4"; printf b; } > "$videos/여행/감지한 영상.mp4"
d wait '감지한 영상' --timeout 30
d shot detected
d stop
```

끝 상태: 폴더 관리에 폴더가 두 개이고, 다시 검사를 누르지 않아도 `감지한 영상` 카드가 나온다.

## 함정

- 폴더 선택 창은 Linux의 Qt 창이다. Windows 탐색기 모양의 창은 PC에서 본다. 열려 있는 동안 키는 그 창으로 간다.
- Windows의 파일 잠금·짧은 이름·끊긴 드라이브는 여기서 재현되지 않는다.
- 중복 정리의 Windows 휴지통과 유사 영상의 무시·재시작·해제·정리는 PC에서 `python scripts/check_web_duplicates.py --real`로 본다.
- 유사 영상으로 정리한 영상은 파일을 휴지통에서 되돌려도 숨어 있다. 제외 목록에서도 되돌려야 보인다.
- 색인한 영상이 없으면 유사 영상 섹션은 빈 안내만 보인다. 색인한 상태의 화면은 모델 없이 `python scripts/check_web_duplicates.py --offscreen`으로 본다.

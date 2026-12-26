# 구독 CLI 설치와 로그인

번역에 쓸 Codex·Claude·Antigravity CLI를 앱 안에서 설치하고 로그인하고 업데이트한다.

## 하위 기능

- **설치하고 로그인**은 받기, 진행률과 취소, 브라우저 로그인, 준비 완료까지 이어진다. 보지 못한 결과는 창을 닫았다 열어도 남는다.
- 앱 관리형 CLI는 새 버전 배지, **지금 업데이트**, 되돌리기, 유휴 시 자동 업데이트, 제거를 보인다. 번역 중에는 교체를 기다린다.
- 시스템 `PATH`의 CLI는 바꾸지 않고 업데이트 안내와 **앱 관리형으로 전환**만 보인다. 최소 버전보다 낮으면 경고한다.
- 설정의 번역 카드는 고른 CLI의 출처, 버전, 로그인 상태, 새 버전을 보인다.

## 들어가는 길(사용자 관점)

**설정** → **번역** → **선택 / 재시도**. 번역 방식 아래 **CLI** 묶음.

## drive_app으로 조작하기

`drive_app.py`가 [`fake_subscription_clis.py`](../../../../scripts/fake_subscription_clis.py)로 공식 배포처와 실행 파일을 대신한다. `$cli` 폴더의 파일로 새 버전, 로그인 완료, 번역 멈춤을 조종한다.

```bash
d() { python scripts/drive_app.py --run subscription-cli "$@"; }
button() { d click "$1" --role button; }
open_settings() { d key alt+s; button '번역'; button '선택 / 재시도'; d wait '번역 방식 / 재시도'; }
d start
cli=$(python -c "import json; print(json.load(open('.local/drive-app/subscription-cli/state.json'))['temp'])")/cli
open_settings
d wait '설치 안 됨'
d shot missing
button '설치하고 로그인'
d wait '내려받는 중'
d shot downloading
d wait --js 'document.activeElement.textContent === "상태 새로고침"'
d key Tab Return
d wait '내려받기를 취소했습니다.'
for name in 'Codex (CLI)' 'Claude (CLI)' 'Antigravity (CLI)'; do
  d click '번역 방식' --role combobox
  d click "$name" --role option
  d wait --js 'document.querySelectorAll("[data-cli]").length === 1'
  d wait '설치 안 됨'
  button '설치하고 로그인'
  d wait '브라우저에서 로그인을 마치면 여기에 바로 표시합니다.'
  d wait '로그인 필요'
  d key Tab
  d wait --js 'document.activeElement.textContent === "로그인 취소"'
  touch "$cli/approve"
  d wait '로그인돼 있습니다.'
  d wait --js 'document.activeElement.textContent === "상태 새로고침"'
  d wait '앱 관리형 · 3.0.0'
done
d shot ready
d key Escape
d wait '번역 방식 / 재시도' --gone
touch "$cli/hold"
d key ctrl+1
d click '알프스 트레킹' --role gridcell
button '다른 작업'
d click '자막 검수 / SRT 내보내기' --role menuitem
d wait '자막 검수 · SRT 내보내기'
button '원어 줄 수정'
d wait '자막 텍스트'
d click '텍스트' --role textbox
d key ctrl+a
d type 'Edited by the check'
button '저장'
d wait 'Edited by the check'
d key Escape
d wait '자막 검수 · SRT 내보내기' --gone
echo 3.1.0 > "$cli/latest"
open_settings
button '상태 새로고침'
d wait '새 버전 3.1.0'
button '지금 업데이트'
d wait '다 받았습니다. 진행 중인 번역이 끝나면 바꿉니다.'
d shot waiting
d click '번역 방식' --role combobox
d click 'Claude (CLI)' --role option
rm "$cli/hold"
timeout 20 sh -c "until grep -q 'active.*3.1.0-.*previous' '$cli/../data/runtime/cli/codex/active.json'; do sleep 0.2; done"
d key Escape
d wait '번역 방식 / 재시도' --gone
button '선택 / 재시도'
d wait '3.1.0 버전으로 업데이트했습니다.'
d key Escape
d wait '번역 방식 / 재시도' --gone
button '선택 / 재시도'
d wait '앱 관리형 · 3.1.0'
d wait '3.1.0 버전으로 업데이트했습니다.' --gone
d sql "SELECT text FROM translation_lines" | grep -x 'CLI 3.0.0 Edited by the check'
button '직전 버전(3.0.0)으로 되돌리기'
d wait '3.0.0 버전으로 되돌렸습니다.'
d shot rolled-back
d click '유휴 시 자동 업데이트' --role checkbox
d wait --js 'document.querySelector("[data-cli=codex] [role=checkbox]").ariaChecked === "true"'
d sql "SELECT value FROM settings WHERE key = 'translation.cli_auto_update.codex'" | grep -x true
python scripts/fake_subscription_clis.py "$cli" codex 0.100.0
button '상태 새로고침'
d wait '0.129.0 이상이 필요합니다.'
d shot unsupported
python scripts/fake_subscription_clis.py "$cli" codex 2.9.0
button '상태 새로고침'
d wait '터미널에서 ‘codex update’를 실행하거나'
d shot system
d key Escape
d wait '번역 방식 / 재시도' --gone
d wait '시스템에 설치된 CLI 사용 중 · 2.9.0'
d wait '로그인됨'
d wait '새 버전 3.1.0'
d shot summary
button '선택 / 재시도'
button '앱 관리형으로 전환'
d wait '이제 앱 관리형 CLI로 번역합니다.'
button '시스템 CLI로 전환'
d wait '이제 시스템에 설치된 CLI로 번역합니다.'
button '앱 관리형으로 전환'
d wait '이제 앱 관리형 CLI로 번역합니다.'
touch "$cli/offline"
button '상태 새로고침'
d wait '새 버전을 확인하지 못했습니다.'
button '앱 관리형 제거'
d wait 'Codex CLI를 제거할까요?'
d shot remove
button '확인'
d wait '앱 관리형 CLI를 제거했습니다.'
d wait '시스템에 설치된 CLI 사용 중 · 2.9.0'
d stop
```

끝 상태: 번역은 교체 전 버전(3.0.0)으로 끝나고, 제거한 뒤에는 시스템 CLI를 쓴다.

## 함정

- 가짜 CLI는 브라우저를 열지 않는다. 실제 채널에서 받기와 로그인 시작·취소는 매주 도는 **Live services check**의 `scripts/check_cli_channels.py`가 본다. 로그인 완료와 로그인된 계정의 번역은 자동으로 보지 않는다.
- **공식 설치 안내**와 **브라우저가 열리지 않았으면 열기**는 실제 브라우저로 외부 주소를 연다. 누르지 않는다.
- 이 컨테이너의 `claude`처럼 진짜 CLI가 있어도 앱에는 보이지 않는다(`PATH`에서 뺀다).

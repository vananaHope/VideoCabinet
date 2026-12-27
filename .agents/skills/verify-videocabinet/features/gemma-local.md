# Gemma 로컬 번역

모델과 실행 파일을 앱에서 받아 이 PC에서 번역한다.

## 하위 기능

- 모델 3종과 내 `.gguf` 파일, 장치를 고른다. **내려받기**는 고른 모델과 장치에서 아직 없는 파일만 받고, 진행률과 취소를 보인다.
- **모델 지우기**와 **실행 파일 지우기**는 확인 창을 거친다. 그 파일로 번역하던 서버를 먼저 끈다.
- 묶음 크기, 문맥 크기, Temperature는 확인할 때 저장하고 **기본값 복원**으로 되돌린다.
- 설정의 번역 카드는 고른 모델, 장치, 준비 상태를 보인다.
- 검수 화면은 번역한 줄에 `Gemma 로컬`을 보인다.

## 들어가는 길(사용자 관점)

**설정** → **번역** → **선택 / 재시도** → 번역 방식 **Gemma 로컬**.

## drive_app으로 조작하기

`drive_app.py`가 [`fake_gemma.py`](../../../../scripts/fake_gemma.py)로 배포처, 장치 확인, `llama-server`를 대신한다. 상태는 `$gemma` 폴더의 파일로 조종한다.

```bash
d() { python scripts/drive_app.py --run gemma-local "$@"; }
button() { d click "$1" --role button; }
field() { d click "$1" --role spinbutton; d key ctrl+a; d type "$2"; }
open_settings() { button '선택 / 재시도'; d wait '번역 방식 / 재시도'; }
d start
gemma=$(python -c "import json; print(json.load(open('.local/drive-app/gemma-local/state.json'))['temp'])")/gemma
server() { pgrep -f "$(realpath "$gemma/../data")/runtime/llama" || true; }
d key alt+s
button '번역'
open_settings
d click '번역 방식' --role combobox
d click 'Gemma 로컬' --role option
d wait '자동 · NVIDIA (CUDA)'
d wait '모델과 실행 파일 내려받기'
d shot missing
touch "$gemma/offline"
button '모델과 실행 파일 내려받기'
d wait '인터넷 연결을 확인하고'
d shot offline
rm "$gemma/offline"
button '모델과 실행 파일 내려받기'
d wait '내려받는 중'
d wait --js 'document.activeElement.ariaLabel === "장치"'
d shot downloading
d key Tab Return
d wait '내려받기를 취소했습니다.'
test -z "$(find "$gemma/../data" -name '*.partial')"
# 실행 파일이 이미 완료됐으면 남은 모델만 다시 받는다.
button '내려받기 ('
d wait '내려받는 중'
d key Escape
d wait '번역 방식 / 재시도' --gone
sleep 8  # 창을 닫아도 내려받기는 이어진다.
open_settings
d click '번역 방식' --role combobox
d click 'Gemma 로컬' --role option
d wait '다 받았습니다.'
d wait '준비됨'
d shot ready
field 'Temperature' '9'
button '확인'
d wait 'Temperature는 0~2 사이로 입력하세요.'
button '기본값 복원'
d wait --js 'document.querySelector("[aria-label=Temperature]").value === "0.3"'
field '묶음 크기(줄)' '2'
button '확인'
d wait '번역 방식 / 재시도' --gone
d wait '경량 (Gemma 4 E4B)'
d wait '준비됨'
d shot summary
d sql "SELECT value FROM settings WHERE key = 'translation.gemma'" | grep '"batch_size": 2'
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
d wait 'Gemma Edited by the check'
d wait 'Gemma 로컬'
d shot reviewed
d key Escape
d wait '자막 검수 · SRT 내보내기' --gone
grep '"temperature": 0.3' "$gemma/requests.jsonl"
d key alt+s
open_settings
test -n "$(server)"
button '모델 지우기'
d wait '을 지울까요?'
d shot remove
button '확인'
d wait '모델을 지웠습니다.'
d wait '모델 내려받기'
test -z "$(server)"
d click '모델' --role combobox
d click '내 모델 파일 (.gguf)' --role option
d wait '실행 파일 준비됨'
printf 'GGUF' >"$gemma/mine.gguf"
echo "$gemma/mine.gguf" >"$gemma/pick"
button '파일 고르기…'
d wait --js 'document.querySelector("[aria-label=\"모델 파일 경로\"]").value.endsWith("mine.gguf")'
d click '모델' --role combobox
d click '경량 (Gemma 4 E4B)' --role option
d click '번역 방식' --role combobox
d click 'Codex (CLI)' --role option
d wait 'Gemma 모델과 장치' --gone
d click '번역 방식' --role combobox
d click 'Gemma 로컬' --role option
d wait '모델 내려받기'
sleep 1  # 고른 파일이 다시 적용되지 않는지 본다.
d wait '모델 내려받기'
d click '모델' --role combobox
d click '내 모델 파일 (.gguf)' --role option
d click '모델 파일 경로' --role textbox
d key ctrl+a
d type '/no/such/model.gguf'
button '확인'
d wait '모델 파일이 없습니다.'
d shot local-file
d key Escape
d wait '번역 방식 / 재시도' --gone
d wait '모델이 없습니다. 선택 / 재시도에서 내려받으세요.'
d shot summary-missing
d stop
```

끝 상태: 고친 줄은 `Gemma 로컬`로 번역되고, 모델을 지운 뒤에는 서버 프로세스가 남지 않으며 설정이 받을 것을 알려 준다.

## 함정

- **파일 고르기…**의 Qt 파일 창은 `tree`에 보이지 않는다. `$gemma/pick`에 경로를 적으면 창을 열지 않고 그 파일을 고른 것이 된다.
- 실제 `llama-server`, 모델, GPU는 쓰지 않는다. 실제 번역 품질, 속도, 받아쓰기와 GPU를 번갈아 쓰는 것은 Rho의 PC가 본다.

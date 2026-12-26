# 번역 방식 설정

한국어 번역을 맡을 방식(구독 CLI 세 가지 또는 범용 API)과 모델을 고른다.

## 하위 기능

- 구독 CLI는 모델과 추론 강도를, 범용 API는 제공자·Base URL·API 키·모델·요청 간격·묶음 크기를 정한다.
- 제공자를 고르면 Base URL이 채워진다. 이 PC의 서버는 키 없이 저장된다.
- **연결 확인 · 모델 불러오기**는 뒤에서 돌고, 받은 모델을 목록에서 고를 수 있다.
- 저장한 키는 가린 값으로만 보이고, 확인 창을 거쳐 바로 지운다.
- 검수 화면은 줄마다 실제로 번역한 방식을 보인다.

## 들어가는 길(사용자 관점)

**설정** → **번역** → **선택 / 재시도**.

## drive_app으로 조작하기

[`fake_openai_server.py`](../fake_openai_server.py)가 이 PC의 OpenAI 호환 서버를 흉내 낸다. 외부 서버에는 아무것도 보내지 않는다.

```bash
d() { python scripts/drive_app.py --run translation "$@"; }
python .claude/skills/verify-videocabinet/fake_openai_server.py 18080 2>/dev/null &
trap "kill $!" EXIT
field() { d click "$1" --role textbox; d key ctrl+a; d type "$2"; }
open_settings() { d click '선택 / 재시도' --role button; d wait '번역 방식 / 재시도'; }
d start
d key alt+s
d click '번역' --role button
open_settings
d click '번역 방식' --role combobox
d click '범용 API (OpenAI 호환)' --role option
d wait --js 'document.querySelector("[aria-label=\"Base URL\"]").value === "https://api.openai.com/v1"'
d click '확인' --role button
d wait '모델 ID를 입력하세요.'
d shot missing-model
field '모델 ID' 'demo'
field 'Base URL' 'http://192.168.0.2:11434'
d click '확인' --role button
d wait 'Base URL은 https://여야 합니다.'
d shot plain-http
d click '제공자' --role combobox
d click 'Ollama' --role option
d wait '로컬 서버는 키 없이 연결할 수 있습니다.'
d wait --js 'document.querySelector("[aria-label=\"Base URL\"]").value === "http://127.0.0.1:11434/v1"'
field 'Base URL' 'http://127.0.0.1:18080/nolist'
d click '연결 확인' --role button
d wait '연결 확인 중…'
d shot checking
d wait '서버가 모델 목록을 주지 않습니다.'
d shot no-list
field 'Base URL' 'http://127.0.0.1:18080'
d key Tab Tab Return
d wait '모델 2개를 불러왔습니다.'
d wait --js 'document.activeElement.textContent === "연결 확인 · 모델 불러오기"'
d click '모델 목록' --role combobox
d click 'demo-large' --role option
d shot models
d click '확인' --role button
d wait 'Ollama · http://127.0.0.1:18080/v1'
d wait '없음 · 로컬 서버'
d shot summary
d sql "SELECT value FROM settings WHERE key = 'translation.cli'" | grep -x '"openai_compatible"'
d key ctrl+1
d click '알프스 트레킹' --role gridcell
d click '다른 작업' --role button
d click '자막 검수 / SRT 내보내기' --role menuitem
d wait '자막 검수 · SRT 내보내기'
d click '원어 줄 수정' --role button
d wait '자막 텍스트'
field '텍스트' 'Edited by the check'
d click '저장' --role button
d wait 'API Edited by the check'
d wait '범용 API (OpenAI 호환)'
d shot review
d sql "SELECT count(*) FROM translation_line_providers WHERE provider = 'openai_compatible'" | grep -x 1
d key Escape
d wait '자막 검수 · SRT 내보내기' --gone
d key alt+s
open_settings
d click '제공자' --role combobox
d click 'OpenRouter' --role option
field '모델 ID' 'demo'
field 'API 키' 'demo-key-for-the-check-1234'
d click '확인' --role button
d wait '저장됨 · ****1234'
open_settings
d wait '비워 두면 저장한 키 ****1234를 씁니다.'
d click '제공자' --role combobox
d click 'LM Studio' --role option
d wait '저장한 키 ****1234는 https://openrouter.ai에만 씁니다.'
d shot other-server-key
d click '저장한 키 지우기' --role button
d wait '저장한 API 키를 지울까요?'
d shot delete-key
d click '확인' --role button
d wait '저장한 API 키를 지웠습니다.'
d wait --js 'document.querySelector("[aria-label=\"Base URL\"]").value === "http://127.0.0.1:1234/v1"'
d click '취소' --role button
d wait '없음 · 번역하려면 키를 저장하세요.'
d shot key-deleted
d stop
```

끝 상태: 고친 한 줄만 `openai_compatible`로 기록되고, 키를 지운 뒤 설정 요약이 키가 없다고 알린다.

## 함정

- Linux에는 DPAPI가 없어 `drive_app.py`가 되돌릴 수 있는 가짜를 넣는다. 키가 실제로 암호화되는지는 Windows에서 도는 `tests/test_api_key_store.py`가 본다.
- OpenRouter 설정을 저장한 뒤에는 **연결 확인**을 누르거나 번역을 요청하지 않는다. 실제 서버로 요청이 나간다.
- 실제 서버의 번역은 여기서 확인되지 않는다. Ollama는 매주 도는 **Live services check**의 `scripts/check_local_llm.py`가 보고, OpenAI·Gemini·OpenRouter·LM Studio는 자동으로 보지 않는다. 구독 CLI는 [subscription-cli.md](subscription-cli.md)가 본다.

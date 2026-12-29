# 기능 지도

사용자가 보는 기능마다 파일 하나다. 각 파일의 `bash` 블록은 저장소 루트에서 그대로 도는 확인 절차이고, 어긋나면 0이 아닌 값으로 끝난다.

```bash
f=library
sed -n '/^```bash$/,/^```$/{/^```/d;p}' .claude/skills/verify-videocabinet/features/$f.md | bash -eo pipefail
```

실패하면 앱을 켜 둔 채 멈춘다. `--run <파일 이름>`으로 `shot`·`tree`를 보고 `stop`한다.

| 파일 | 기능 |
|---|---|
| [library.md](library.md) | 카드 선택, 제목 검색, 태그, 우클릭 메뉴 |
| [tag-suggestions.md](tag-suggestions.md) | 비슷한 영상 제안으로 태그 한 번에 붙이기 |
| [playback.md](playback.md) | 재생, 이동, 하이라이트, 자막 전환, 이어보기 |
| [search.md](search.md) | 전체 검색과 장면부터 재생 |
| [reel.md](reel.md) | 하이라이트 모아보기 |
| [translation.md](translation.md) | 번역 방식 고르기, 범용 API 설정·연결 확인·키, 줄별 방식 표시 |
| [subscription-cli.md](subscription-cli.md) | 구독 CLI 설치·로그인·업데이트·되돌리기·출처 전환 |
| [gemma-local.md](gemma-local.md) | Gemma 로컬 모델·실행 파일 받기·지우기, 장치·조절값, 이 PC에서 번역 |
| [folders.md](folders.md) | 감시 폴더 추가와 자동 감지, 중복 정리 |
| [shell.md](shell.md) | 탭 이동, 키 안내, 키 배치, 긴급 탈출, 완전 종료 |

추천, 자막 대기열, 통계, 백업, 업데이트는 아직 여기에 없다. `docs/verification.md`의 검사를 쓰고, 그 기능을 고칠 때 파일을 더한다.

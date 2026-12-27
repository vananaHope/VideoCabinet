# 재생·모아보기·무작위 이어 재생

## 영상 전환

영상 전환은 코어의 `switch_to(video_id)`에서 기존 시청과 열린 하이라이트 구간을 닫고
기존 이어보기 규칙으로 시작 위치를 구해 새 시청을 시작합니다.

## 오프닝·엔딩 건너뛰기

`segments.py`의 `Segments`가 구간 저장·출처 풀기·건너뛰기 판단을 맡고 `PlaybackHub` 리스너로 붙습니다.
공개 API는 `segments(video_id)`(풀어 낸 `Segment` 목록, 오프닝·엔딩 순), `set_segment(video_id, kind, start, end)`(영상 시작 기준 초,
잘못된 값은 `ValueError`), `clear_segment(video_id, kind)`, `segment_skip()`(지금 위치에서 보일 단추), `skip_segment()`(명령)입니다.
`SegmentSkip.end`가 넘어갈 시각이고, `reaches_end`면 화면이 영상 끝으로 탐색한 뒤 영상 끝(EOF)과 같은 무작위 이어 재생 흐름을
태웁니다(`MainWindow.skip_segment`). 모아보기와 `record_viewing=False` 재생에서는 둘 다 `None`입니다. 화면은 위치 보고마다
`show_position`에서 단추를 갱신하고, 키·단추는 같은 명령 `CommandType.SKIP_SEGMENT`(기본 키 S)를 씁니다.
`skip_segment()`는 지금 위치부터 넘어갈 자리까지를 지금 시청의 건너뛴 구간(`Viewing.skipped`)으로 남깁니다(`ViewingRecorder.skipped`).
다 봄 판정은 재생된 구간과 이 구간의 합집합을 쓰고, 시청 시간은 재생된 구간만 셉니다. 일반 탐색은 건너뛴 구간을 남기지 않습니다.

챕터: 미디어 읽기(`ffprobe -show_chapters`)의 장을 `MediaInfo.chapters`로 받아 등록 때 `store_chapters`가 `chapter_segments`에
알아본 구간(`chapter_segments()`, 이름 목록 `CHAPTER_NAMES`, 종류마다 하나일 때만)을 저장하고 `chapter_checks`에 읽음을 남깁니다.
장 읽기 전에 등록된 영상은 해상도 백그라운드 채우기(`ResolutionBackfill`, `ffprobe -show_chapters`)가 한 번 읽어 `chapter_checks`에 남깁니다. 출처 우선순위는 그 화의 기록 → 챕터 → 시리즈이며,
챕터를 쓰는 화는 시리즈 구간 변경의 영향 범위와 소속 변경 맞추기에서 빠집니다. 이 화에는 없음은 시리즈 밖에서도 챕터 구간을 막습니다.

자동 건너뛰기 설정은 `segment_auto_skip`·`set_segment_auto_skip(video_id, enabled)`(시리즈에 속한 화는 시리즈, 밖이면 영상)입니다.
`Segments`는 리스너로 위치 보고마다 구간 출입을 따라가며, 재생으로 들어선 구간(시작 위치가 오프닝 안인 경우 포함)을 자동 대상으로
기억합니다. 탐색으로 들어온 구간은 나갈 때까지 대상이 아니고, 이번 재생에서 넘기거나 되돌린 종류는 다시 대상이 되지 않습니다.
화면은 위치 동기화(`MainWindow.sync_position`)마다 보고를 반영한 뒤 `auto_skip_due()`를 부르고, 받은 `SegmentSkip(action="auto")`을
`skip_segment`와 같은 탐색·EOF 흐름으로 처리합니다(모아보기 자동 전환과 같은 자리). 긴급 탈출 보류(`TransitionHold`) 동안에는 부르지
않으며 탐색은 재생을 재개하지 않습니다. 넘어간 자리부터 `UNDO_SECONDS`(5초) 재생하기 전까지 `segment_skip()`은 `action="undo"`
(구간 시작으로)이고, `skip_segment()`는 그때 남긴 건너뛴 구간을 지웁니다(`ViewingRecorder.unskipped`).

시리즈 구간은 복사하지 않고 상속으로 풉니다. 화의 구간은 종류마다 그 화의 기록(`episode_segments`: 직접 정함 또는 `absent = 1`인
이 화에는 없음)이 있으면 그것을, 없으면 시리즈의 `series_segments`를 씁니다(`segment_states(video_id)`가 출처와 시리즈 구간을 함께
돌려줍니다). `mark_segment_absent`는 시리즈에 속한 화만 받고, `clear_segment`는 그 화의 기록을 지워 시리즈 따르기로 되돌립니다.
`series_segment_impact(video_id, changes)`가 바뀌는 다른 화 수(그 종류를 따르는 화, 제외 영상 빼고)를 돌려주고,
`apply_series_segments(video_id, changes, expected_impact=...)`는 범위가 달라졌으면 `SeriesSegmentsChanged`로 거부합니다. 적용하면
지금 화의 그 종류는 시리즈를 따르고, 시리즈 구간을 따르던 제외 영상은 바뀌기 전 상태(있던 구간은 직접 정함, 처음 정한 종류는 이 화에는 없음)를 남깁니다. 이 화만 저장할 때 시리즈에 속한 화의 비운 종류는 지금 시리즈 구간이 없어도 이 화에는 없음으로 남습니다. 시리즈 소속을 바꾸는 동작
(시리즈 편집·자동 묶기)은 전에 `Segments.memberships()`를 읽고 뒤에 `follow_membership`으로 빠진 화에 따르던 시리즈 구간을 직접 정함으로
남깁니다(시리즈가 지워져 `series_segments`가 함께 지워져도 남길 수 있게 전에 읽습니다).

## 대사 이동·대사 반복

`line_navigation.py`의 `LineNavigation`이 대사 줄 만들기(`dialogue_lines`: 받아쓰기 줄, 없으면 화면 자막 줄. 끝 ≤ 시작은 버리고
시작이 `SAME_START` 안으로 같은 줄은 묶음), 이전·다음 목표, 반복 상태와 돌아갈 시각을 맡고 `PlaybackHub` 리스너로 붙습니다.
줄은 `Subtitles.transcript`·`OnScreenSubtitles.subtitles`에서 명령마다 다시 읽고, 반복 대상은 켤 때의 (시작, 끝)으로 고정합니다.
공개 API는 `is_line_command`, `execute_line_command(command)`(`LineMove(target, status)`: 탐색할 시각 또는 None과 재생 상태 표시 문구),
`line_repeat_due(eof=False)`, `line_repeat`(`LineRepeat`: 대상 번호·대사 수·반복 구간), `playback_has_lines()`입니다.
이동 목표는 대사 시작 − `LEAD`(0.2초)이고, 엔진이 그 목표 근처(`ARRIVAL`)에 있으면 그 대사 위에 있는 것으로 보아 연달아 누를 때 같은
대사로 다시 가지 않습니다. 반복 구간은 시작 − `LEAD`부터 끝 + `TAIL`(0.3초, 영상 길이로 자름)까지이고, 탐색 보고(`seeked=True`)가
구간 밖이면 반복을 끄고 다음 `line_repeat_due()`가 꺼짐 문구를 한 번 돌려줍니다.
화면은 `MainWindow.sync_position`에서 보고를 반영하고 자동 건너뛰기를 판단한 뒤, EOF를 꺼낸 자리에서 `line_repeat_due(eof=...)`를
부릅니다(`MainWindow._repeat_line`). 돌아갈 시각이 있으면 그 EOF는 모아보기·무작위 이어 재생 흐름에 넘기지 않고, EOF에서는 keep-open으로
멈춘 엔진을 `seek_to(..., resume=True)`로 다시 재생합니다. 긴급 탈출 보류 동안에는 부르지 않고, 재개하며 미룬 EOF를 적용할 때도 먼저
묻습니다. 키·단추는 같은 명령 `PREVIOUS_LINE`·`NEXT_LINE`·`TOGGLE_LINE_REPEAT`(기본 Ctrl+←/→/↓)을 쓰고, 반복 켜기·끄기는 되풀이 입력을
무시합니다. 탐색은 일반 탐색처럼 보고하므로 시청 시간·다 봄 판정은 바뀌지 않습니다.

## 구간 반복

반복 구간의 상태(시작·끝 고정, 구간 밖 탐색 보고 → 꺼짐 문구 한 번, 끝에 닿거나 EOF면 돌아갈 시각)는 `span_loop.py`의 `SpanLoop`이
맡고, 대사 반복과 구간 반복이 함께 씁니다. `highlight_repeat.py`의 `HighlightLoop`은 `PlaybackHub` 리스너로 붙어 구간 하이라이트(끝이 있는
하이라이트를 (시작, id) 순으로) 가운데 지금 위치가 든 가장 짧은 구간을, 없으면 `nearest_highlight`로 대상을 고르고, 켤 때의 (시작, 끝)을 `SpanLoop`에 넘깁니다. 돌아갈 시각은
`LEAD`·`TAIL` 없이 구간 시작 그대로입니다. 공개 API는 `toggle_highlight_repeat()`(`LineMove`), `highlight_repeat_due(eof=False)`,
`highlight_repeat`(`HighlightRepeat`: 하이라이트 id·번호·구간 수·구간)이고, 명령은 `TOGGLE_HIGHLIGHT_REPEAT`(기본 Ctrl+↑)입니다.
대사 반복과 구간 반복은 한쪽을 켜면 다른 쪽을 끕니다. 구간 반복 중에는 `auto_skip_due()`가 None이고, 그동안 들어선 오프닝·엔딩은 `Segments.hold_auto_skip()`으로 탐색으로 들어온 구간처럼 두어 반복을 끈 자리에서 바로 넘기지 않습니다. 화면은 `MainWindow._repeat_line`에서 두 반복을 함께 묻고, 모아보기 중에는 켜지
않습니다(모아보기 반복과 겹치지 않게).

## 자막 시간 맞추기

`subtitle_delay.py`의 `SubtitleDelays`가 영상별 자막 시간(초, 양수 = 늦게)을 `subtitle_delays`(video_id, seconds) 표에 둡니다.
표는 `CREATE TABLE IF NOT EXISTS`로 만들어 예전 DB에도 그대로 붙고, 0이 되면 행을 지웁니다. 값은 0.001초 단위로 반올림해 0.1씩 더해도
0.30000000000000004 같은 값이 남지 않습니다. 명령은 `CHANGE_SUBTITLE_DELAY`(amount ±`STEP`, 기본 Z/X)와 `RESET_SUBTITLE_DELAY`(기본 키 없음)이고,
`AppCore.execute_subtitle_delay_command(video_id, command)`가 저장한 새 값을 돌려줍니다. 재생 화면은 그 값을 엔진의
`set_subtitle_delay(seconds)`(mpv `sub-delay`)로 넘기고 재생 상태 표시를 띄웁니다. 영상을 바꿀 때마다 플레이어를 새로 만들므로
`MainWindow.open_in_player`가 재생 전에 `core.subtitle_delay(video_id)`를 넘기며, 이 메서드가 없는 엔진은 건너뜁니다.
`sub-delay`는 mpv가 보여 주는 자막 트랙 전체에 적용되고, 화면 번역 자막 오버레이(osd-overlay)는 프레임에서 읽은 시각이라 옮기지 않습니다.
`_transcript_spans`도 같은 값만큼 옮기므로 대사 이동·반복은 화면에 보이는 자막 시각을 기준으로 삼습니다.

## 진행 막대 미리보기

`seek_preview.py`의 `SeekPreviews`가 미리보기 장면을 만들고 찾습니다. `PlaybackHub` 리스너로 붙어, 재생이 시작되면
(`switch_to`·모아보기·무작위 이어 재생·다음 화 이동이 모두 `playback.start`를 탑니다) 그 영상의 준비를 뒤 스레드에서 시작하고
다른 영상의 준비는 취소합니다. 같은 영상이 다시 시작되면(같은 영상 안 모아보기 항목, 같은 영상 다시 열기) 이어 씁니다.
`end_playback()`은 준비를 멈추고 장면을 버립니다. 공개 API는 `seek_preview(video_id, seconds)`로, 메모리에 있는 현재 영상의
준비된 장면 중 그 시각에 가장 가까운 `PreviewFrame(seconds, image)`(JPEG 바이트)을, 없으면 `None`을 돌려줍니다.

장면 시각은 `preview_times(duration)`: 최대 `PREVIEW_FRAME_LIMIT`(100)장, 최소 간격 1초, 각 칸의 가운데입니다.
만드는 순서는 `coarse_first`로 처음·끝·가운데 → 그 사이(구간을 반씩 나누는 너비 우선)라, 준비 도중에도 막대 어디를 물어도
가장 가까운 장면이 나옵니다. 장면 하나가 준비될 때마다 `subscribe_seek_previews(listener)`로 등록한 함수를 영상 ID로 부릅니다
(준비 스레드에서 부르며, 취소된 준비는 알리지 않습니다). 장면 찾기는 메모리 목록만 보고 디스크나 미디어를 건드리지 않습니다.
미디어 어댑터의 `capture_frames(path, times, size=, cancellation=)`가 시각마다 ffmpeg를 낮은 우선순위·스레드 1개로 띄워
입력 앞 탐색(`-noaccurate_seek`)으로 가장 가까운 앞 키프레임 하나를 긴 변 `PREVIEW_SIZE`(160px)로 줄여 내보냅니다.
회전 정보는 ffmpeg 자동 회전으로 반영됩니다. 이 동작이 없는 미디어 어댑터(테스트 가짜)는 장면을 만들지 않습니다.
경로 없음·지문 불일치·ffmpeg 실패·드라이브 분리는 조용히 멈추고 로그만 남기며, 같은 재생 동안 다시 시도하지 않습니다.

만든 장면은 `PreviewCache`가 라이브러리 데이터 폴더의 `previews/`(썸네일 폴더와 다름)에 영상 지문의 해시 이름
`<해시>.preview.zip` 하나로 저장합니다(임시 파일 → 바꾸기). `manifest.json`에 형식(`PREVIEW_CACHE_FORMAT`)·크기·장면 시각 전체와
준비된 장면 목록을 두고, 형식이나 시각이 맞지 않거나 깨진 저장분은 지우고 다시 만듭니다. 준비를 시작하면 지문을 확인한 뒤
저장분을 메모리에 올리고 빠진 장면만 미디어로 만듭니다. 새 장면 `PREVIEW_SAVE_EVERY`(20)장마다, 그리고 취소·실패로 멈출 때
저장해 다음에 이어서 채웁니다. 내용 기준이라 이름 바꾸기·옮기기 뒤에도 재사용됩니다. DB 열·버전은 바꾸지 않으며 백업은 DB가
가리키는 썸네일만 담으므로 미리보기 저장분은 들어가지 않습니다.
`previews/`가 심볼릭 링크나 정션이면 저장분을 읽거나 쓰거나 정리하지 않고 재생 중에만 메모리에서 장면을 제공합니다.
영상 지문과 같은 64자리 소문자 16진수 이름의 일반 파일만 정리 대상으로 셉니다. 링크나 다른 이름의 ZIP은 남깁니다.
저장분 합계에는 상한 `PREVIEW_CACHE_LIMIT`(500MiB)이 있습니다. 저장할 때마다 넘었는지 보고 수정 시각이 가장 오래된
저장분부터 지웁니다. 저장분을 읽어 쓸 때 수정 시각을 갱신하므로 수정 시각이 "마지막으로 쓴 때"입니다. 방금 저장한 영상과 지금
재생 중인 영상의 저장분은 넘어도 지우지 않습니다. 제외한 영상의 저장분도 따로 지우지 않고 이 규칙으로 결국 정리됩니다.

화면은 진행 막대(`HighlightProgress`)에 공급자 `preview_source`(시각 → `QImage` 또는 `None`)를 주입합니다(`MainWindow.seek_preview_image`).
막대는 호버·드래그 때 포커스를 받지 않고 마우스를 가로채지 않는 `SeekPreviewPopup`을 막대 바로 위, 마우스 x 가운데에 띄우고
좌우는 창 안으로 밀어 넣습니다. 막대를 벗어나거나(드래그 중 제외) 숨겨지거나 드래그가 끝나면 숨깁니다. 긴급 탈출로 창이 숨으면
막대의 `hideEvent`로 함께 숨습니다. 새 장면 알림은 `MainWindow`가 Qt 신호(대기열 연결)로 UI 스레드에 넘기고,
지금 재생 중인 영상이면 `HighlightProgress.refresh_preview()`가 떠 있는 미리보기를 마우스 움직임 없이 다시 그립니다. 화면 검사는 `scripts/check_seek_preview.py --offscreen`입니다.

## 하이라이트 모아보기

모아보기는 `record_viewing=False`로 시작하므로 시청 기록·다 봄/보다 만·이어볼 위치가 바뀌지 않습니다.

코어의 `AppCore(reel_settings=ReelSettings(point_duration=10, minimum_played=3))`로
기본 길이와 기록 기준을 설정할 수 있습니다(`ReelSettings`는 `reel.py`). 설정 화면은 후속 범위입니다.
`reel_entries(tag_id=None)`는 하이라이트·영상 제목·길이·재생 가능 여부·마지막 복습 시각을 반환합니다.
`start_reel(tag_id=None, highlight_id=None)`로 시작하고 `reel_playback`에서 현재 항목과 재생 범위를,
`reel_repeat`에서 반복 상태를 읽습니다. `ReelPlayback.action`은 첫 시작·영상 전환의 `open` 또는
같은 영상의 항목 이동·반복의 `seek`입니다. 재생 위치는 기존 `core.playback.report()`로 보고하고,
그 호출이 끝난 직후 `advance_reel_if_due()`를 호출해 다음 재생 지시를 반영합니다.
모든 리스너가 이전 위치를 받은 뒤 전환하므로 구독 순서에 의존하지 않습니다.
엔진 EOF는 `advance_reel_if_due(eof=True)`로 전달합니다. 영상 끝에 걸친 항목은 엔진과 DB의 길이가
조금 달라도 끝 도달로 처리합니다. 탐색 직후 첫 위치 보고는 `seeked=True`로 전달합니다.
`last_highlight_revisited_at(highlight_id)`와 `last_video_revisited_at(video_id)`는 마지막 복습 시각을
반환하며, 기록이 없으면 `None`입니다. 영상별 값은 남아 있는 하이라이트들의 가장 최근 복습 시각입니다.
추천(#14·#196)은 영상별 API를 사용합니다.

## 무작위 이어 재생

`random_continuous_play.py`의 `RandomPlayScope(kind, video_ids=(), tag_ids=())`는 불변 범위 값입니다.
`kind`는 `all` / `list` / `tags`이고 태그는 OR입니다. 화면은 내부 상태 대신 다음 `AppCore` 공개 API를 씁니다.

- `random_continuous_enabled`, `random_continuous_scope`: 켜짐 여부와 현재 범위(꺼짐은 `None`).
- `playback_video_ids`: 재생을 시작한 목록의 ID 스냅숏. 목록 범위 선택은 이 값을 사용합니다.
- `set_random_continuous_enabled(bool)`: 일반 재생 중에만 켤 수 있습니다. 켜면 시작 목록 범위와 현재 영상부터 새 기록을 만듭니다.
- `set_random_continuous_scope(RandomPlayScope(...))`: 현재 영상·이동 기록·나온 영상 집합은 유지하고 다음 선택에 적용합니다.
- `execute_video_command(command, visible_video_ids)`: PgUp/PgDn 공용 경로. 반환한 ID는 기존 `switch_to`/`MainWindow.play_video`로 재생합니다.
- `advance_random_if_due(session, eof=True)`: 모든 위치 리스너가 보고를 받은 뒤 호출합니다. 지난 세션의 EOF는 무시합니다.
- `take_random_continuous_notice()`: 이동 경계·후보 없음 안내를 한 번 가져옵니다.
- `end_playback()`: 시청을 닫고 이어 재생 범위·기록·시작 목록을 버립니다.

새 목록 재생은 `switch_to(..., playback_video_ids=시작목록)`로 꺼진 상태에서 시작합니다.
무작위 진입점은 `pick_random_video(...)`로 첫 영상을 고른 뒤 `random_scope=...`도 전달합니다.
진행 중 이전·다음 이동은 두 인자를 생략해 상태를 유지합니다. 난수는 `AppCore(random_choice=...)`로 주입합니다.
무작위 EOF는 `MainWindow`가 이벤트 루프 다음 차례에 엔진·세션을 다시 확인하고 적용하므로,
같은 입력 안에서 먼저 위치를 읽는 PgDn·목록 복귀·탐색과 겹쳐도 중복 전환하지 않습니다.

```powershell
.venv/Scripts/python scripts/check_web_random_continuous.py --offscreen
$env:MVM_REAL_WINDOW_TESTS = '1'
python $HOME/.agent-orchestra/bin/desktop_lock.py run --owner issue-235 -- .venv/Scripts/python scripts/check_web_random_continuous.py --library '<테스트 라이브러리 경로>'
```

offscreen은 1100×720 위젯 이미지만 `.local/issue-235/`에 저장합니다. 실창 검사는 지정 라이브러리를 읽어
짧은 서로 다른 영상 두 편의 실제 mpv 끝 → 다음, PgUp/PgDn, Esc 복귀와 마지막 영상 선택을 검사하며 화면을 캡처하지 않습니다.

## 소리(음량·음소거·음량 평준화·음성 트랙)

영상마다 mpv 엔진을 새로 만들므로 소리 상태는 엔진이 아니라 `AppCore.audio`(`audio.py`의 `PlaybackAudio`)가 가집니다.
음량(`playback.volume`, 0~100)과 음량 평준화(`playback.loudness_normalization`)는 `Settings`에 저장하고, 음소거는 코어 메모리에만 둡니다.
`MainWindow.create_player`가 새 엔진마다 `apply_audio`로 세 값을 넣으므로 다음 영상·모아보기 항목·긴급 탈출 뒤에도 이어집니다.
플레이어 어댑터 계약은 `set_volume`·`set_muted`·`set_loudness_normalization`·`audio_tracks`·`select_audio_track`·`prefer_audio_track`이며,
화면은 `getattr`로 불러 이 메서드가 없는 가짜 플레이어도 그대로 동작합니다.

음량 평준화는 이름 붙인 mpv 오디오 필터(`@mvm-loudness:lavfi=[dynaudnorm=...]`)를 `af add`/`af remove`로 더하고 빼서
배속의 음높이 보정 같은 다른 필터를 건드리지 않습니다. 앞을 내다보는 창이 짧은 값을 쓰며, 지연이 큰 단일 통과 `loudnorm`은 쓰지 않습니다.

음성 트랙 선택은 `audio_track_choices`(영상별)와 `series_audio_track_choices`(시리즈 마지막 선택) 테이블에 순서·언어·제목으로 저장합니다.
테이블은 `AudioTrackMemory`가 만들 때 `CREATE TABLE IF NOT EXISTS`로 더하므로 라이브러리 버전은 그대로이고, 예전 백업을 복원하면 기록이 없을 뿐입니다.
재생 전에 `core.audio_track_chooser(video_id)`가 DB를 읽어 고르기 함수를 만들고, 엔진은 `file-loaded`에서 트랙 목록으로 그 함수를 불러 `aid`를 정합니다.
같은 영상의 기록은 순서로, 시리즈 마지막 선택은 언어+제목, 언어, 순서 차례로 맞추며(`match_audio_track`), 맞는 트랙이 없으면 파일 기본 트랙을 둡니다.

# 코어 구조와 DB

## 시청·태그 코어 API

시청 기본값은 `AppCore(viewing_settings=ViewingSettings(...))`로 주입합니다.
`finished_ratio`, `abandoned_ratio`, `favorite_count`, `resume_rewind`, `save_interval`을 바꿀 수 있으며
설정 화면은 후속 범위입니다. `favorite_count`는 틀어보기를 뺀 시청(다 본 시청·보다 만 시청) 횟수의 기준이고
기본값은 3입니다. 재생 어댑터는 mpv의 `time-pos`를 보고하고 `seek`부터
`playback-restart`까지는 구간을 연결하지 않습니다. 화면은 이 보고를 UI 스레드에서
`core.playback.report(position, seeked=...)`로 전달합니다.
`core.playback.start(video_id, position, record_viewing=False)`로 시작하면 시청 기록이 생기지 않아
후속 하이라이트 모아보기에서도 같은 재생 연결을 사용할 수 있습니다.

태그 공개 API는 `AppCore.tags(prefix="")`, `create_tag(name)`, `rename_tag(tag_id, name)`,
`delete_tag(tag_id)`입니다. `add_video_tag(video_id, name)`과 `add_highlight_tag(highlight_id, name)`은
이름으로 기존 태그를 재사용하거나 만들고 연결합니다. `video_tags(video_id)`·`highlight_tags(highlight_id)`로
붙은 태그를 읽고 `remove_video_tag(video_id, tag_id)`·`remove_highlight_tag(highlight_id, tag_id)`로 뗍니다.
후속 기능은 `videos_for_tag(tag_id)`와 `highlights_for_tag(tag_id)`로 대상 객체를 조회할 수 있습니다.
태그별 영상은 제목·ID 순, 하이라이트는 영상 ID·시작 시각·ID 순입니다.

```powershell
.venv/Scripts/python -m pytest -n auto -q
```

## 영상 지문·검사·DB 이전

영상 지문은 `v1:파일크기:SHA256`입니다. 앞·중앙·뒤에서 각각 최대 64 KiB를 읽습니다.
동일 내용의 복사본은 하나의 영상과 여러 위치로 저장됩니다. 전체 파일 해시가 아니므로
같은 크기이고 샘플 부분이 같은 파일은 구별하지 못할 수 있습니다(ADR-0002의 절충).
제목은 최초 등록 위치의 확장자를 제외한 파일 이름입니다.
파일 확장자에 제한을 두지 않고 ffprobe가 실제 영상 스트림과 양수 길이를 확인합니다.
GIF·정지 이미지 형식과 단일 프레임, 첨부 그림은 새 영상으로 등록하지 않습니다.
새 영상에는 최소 길이 필터를 적용합니다. 경로·파일 크기·나노초 수정 시각이 그대로인
등록 위치는 미디어 정보와 지문을 다시 읽지 않으며, 비영상 파일도 ffprobe로 다시 읽지 않습니다.
크기나 수정 시각이 달라지면 재판정합니다. 크기와 수정 시각까지 강제로 동일하게 유지한 변경은 감지하지 못합니다.
검사를 마치면 이번 감시 폴더 범위에서 사라진 경로의 비영상·짧은 파일 캐시를 정리합니다.
검사 범위 밖과 접근 오류로 확인하지 못한 폴더의 캐시는 유지합니다.
손상된 영상이나 썸네일 생성 실패는 검사 결과에 알리고 나머지는 계속 등록합니다.
`thumbnails/`가 심볼릭 링크나 정션이면 같은 지문의 썸네일을 재사용하고 새 지문의 썸네일만 추가합니다.
다른 라이브러리에서 쓰는 파일일 수 있어 이전 검사의 임시 파일 정리와 유휴 시간의 썸네일 교체도 건너뜁니다.
디렉터리 열거 오류도 검사 결과로 알리며 다른 폴더는 계속 검사합니다.
정션·심볼릭 링크 등 재분석 지점은 건너뛰고 이미 검사한 실제 디렉터리는 다시 들어가지 않습니다.

실시간 파일 감시는 제공하지 않으므로 파일을 옮기거나 드라이브를 연결한 뒤 **다시 검사**를 누릅니다.
코어의 `AppCore.scan(folders=[Path(...)])`은 지정한 감시 폴더 또는 그 하위 폴더만 재귀 검사합니다.
`folders`에는 `watched_folders()`가 돌려준 경로 아래 폴더의 `Path` 목록을 넘깁니다. 밖이거나
감시 해제된 경로는 건너뛰고 로그만 남기며, 경로 하나(문자열·`PathLike`)를 그대로 넘기면 `TypeError`입니다.
같은 폴더를 다른 표기(subst 드라이브 등)로 넘겨도 실제 경로로 해석해 범위 안으로 판정합니다.
새 영상 등록·빠른 경로·지문 기준 연결·자동 자막 규칙과 `ScanResult`는 전체 검사와 같습니다.
위치의 파일 없음 처리, 오래된 검사 캐시 정리, 외부 자막 갱신은 지정 범위에만 적용합니다.
감시 폴더 밖(감시 해제된 폴더 포함)과 정션·심볼릭 링크를 거치는 입력은 로그를 남기고 건너뜁니다.
빈 목록이나 유효한 경로가 없는 목록은 빈 결과를 반환하며, 중복·상하위 경로는 한 번만 순회합니다.
이동한 영상은 새 위치에서 기존 지문에 연결하고, 검사 범위 밖의 옛 위치는 다음 해당 폴더 검사나
전체 검사 때 정리합니다. `reconnected` 안내는 검사 시작 때 이미 파일 없음이던 영상에만 적용됩니다.
인자 없는 `scan()`은 감시 폴더 전체와 직접 추가한 위치를 지금처럼 검사합니다.
전체/지정 폴더 검사는 자동 자막 규칙 조회부터 후처리까지 앱 코어의 잠금으로 직렬 실행합니다.
기존 DB는 최초 실행 때 라이브러리 테이블을 v21로 이전합니다(`PRAGMA user_version = 21`).
영상 ID와 다른 기능 테이블은 그대로 유지하며, 이전 위치는 첫 검사에서 캐시 정보를 채웁니다.
이전 직전에는 원래 버전 DB의 자동 백업을 남깁니다. v3은 가로·세로 및 해상도 확인 상태 열을,
v4는 번역 작업의 용어집과 최근 사용 순서를 저장하는 테이블을 추가합니다.
v5는 원어 자막에 전체 받아쓰기에 쓴 모델 이름을 저장하고 기존 기록은 `large-v3`로 채웁니다.
말소리 없음 결과도 모델을 기록하며 구간 다시 만들기는 기존 모델 기록을 유지합니다.
이전 시점에 원어 자막 테이블이 없으면 자막 모듈이 시작할 때 모델 열을 포함해 만듭니다.
v6은 대기열 항목·순서·숨기기의 키를 `(영상, 작업 종류)`로 바꾸며 기존 항목은 `transcription`으로 옮깁니다.
검수 구간 요청의 항목 ID·순번·앞당기기와 실패 기록을 보존합니다. 번역·다듬기는 받아쓰기 작업의 후속 단계입니다.
`queue_kind`는 대기열 작업 종류이고 `TranslationQueueEntry.kind`(번역·다듬기 단계)와 구별합니다.
웹 행의 `queueKind`와 행 키(`key` = `영상ID:작업 종류`)로 앞당기기·빼기 같은 행 동작이 그 작업 종류에만 적용됩니다.
v8은 화면 자막 영역·세대·줄 테이블(`onscreen_subtitle_regions`, `onscreen_subtitles`, `onscreen_subtitle_lines`)을
만듭니다. 이 버전부터 자막 대기열에 화면 자막 작업(`onscreen_subtitle`, 진행 상태 `reading`)이 들어오므로
이를 모르는 이전 버전이 열지 않도록 버전을 올립니다. 영역은 영상 ID에 속해 위치 이동·복사에도 유지됩니다.
`onscreen_subtitles.py`의 `OnScreenSubtitles`가 영역 저장, 대기열 등록·처리·취소·재시도, 훑기·줄 합치기·저장을 맡고,
영역 이미지는 `RegionFrameReader`(ffmpeg `FFmpegMediaReader.region_frames`), 글자 읽기는 `OcrEngine`
(`WindowsOcrEngine`) 어댑터로 주입합니다. 줄 합치기 기준값(초당 4장, 잡음 2장, 최소 3장, 비슷한 글자 0.9·흔들림 4장 이하, 같은 그림 판정)은
`tests/test_onscreen_subtitles.py`가 고정합니다. 화면 자막 작업자(`onscreen_controls.py`)는 받아쓰기 작업자와 따로 돌아갑니다.
v9는 `translation_glossary`를 작업 ID에서 영상 ID 단위로 옮기고 `onscreen_translation_reviews`에
화면 번역의 사용자 수정 여부를 저장합니다. 기존 용어는 요청 시각·작업 순서·용어 순서로 읽어 먼저 정한 표기를 보존합니다.
용어집은 영상의 어느 출처든 번역 결과나 대기열 행이 남아 있는 동안 공유하며, 모두 사라진 뒤 새 작업을 등록할 때 비웁니다.
화면 번역 결과와 줄별 방식은 v7의 공용 `translation_lines`·`translation_line_providers`에
출처 `onscreen_subtitle`과 화면 자막 줄 ID로 저장하며, 줄 삭제 시 함께 정리합니다.
화면 자막 저장과 후속 번역 등록은 같은 트랜잭션이며, v8에서 이미 읽은 미번역 영상도 시작할 때 등록합니다.
`translation_queue.transcript_id`의 화면 자막 세대 토큰은 영상의 모든 `(region_id, generation_id)`를
영역 ID 순으로 정렬한 JSON입니다. 빈 세대·아직 읽지 않은 영역도 포함하므로 영역 추가·삭제·재생성 때 달라집니다.
무작위 UUID의 최댓값이나 되돌아갈 수 있는 순번 최댓값을 최신 세대로 취급하지 않습니다.
전체 화면 번역 요청은 번역 없는 줄만 대상으로 하며, 영역별 언어를 각 대상의 `language`에 포함합니다.
화면 번역 payload에는 최상위 `spoken_language`를 넣지 않습니다.
참고 문맥은 대상 구간과 겹치거나 앞뒤 `ONSCREEN_CONTEXT_MARGIN = 2.0`초 안에 있는 말소리이며,
대상별 가까운 대사부터 순환 배분하고 중복을 제거해 시각순으로 보냅니다. 문맥 상한은 `max(100, 대상 수)`이며,
`ONSCREEN_CONTEXT_LIMIT = 200`줄을 넘지 않도록 대상 묶음도 최대 200줄로 나눕니다.
저장된 번역이 있으면 함께 보내며 결과에는 넣지 않습니다.
`AppCore.onscreen_translation_skip_reason(video_id)`는 모든 영역의 읽기가 끝났고 줄 합이 0이면
`no_onscreen_text`를 반환합니다. 영구 제외 기록을 남기지 않아 영역을 다시 읽으면 다시 등록됩니다.
`edit_onscreen_translation_line(line_id, text)`는 사용자 수정본을 저장하고 진행 중 응답과 재번역으로부터 보호합니다.
`onscreen_translation_reviewed_lines(video_id)`는 보호된 줄 ID를 반환합니다.
v10은 `onscreen_translation_reviews`에 `original_reviewed`(화면 자막 원문 검수됨) 열을, 화면 자막 구간 요청
`onscreen_subtitle_review_ranges(region_id, generation_id, start, end)`를 더합니다. 보호는 계속 `translation_reviewed=1`만입니다.
`edit_onscreen_subtitle_line(line_id, text, overwrite_reviewed=False)`는 원문을 화면 자막 읽기와 같은 정규화로 고쳐 원문 검수됨으로
남기고 그 줄의 화면 번역만 다시 요청합니다. 직접 고친 화면 번역이 있으면 `ReviewConfirmationRequired`로 확인을 받고,
확인하면 보호를 풀어 다시 번역합니다. 읽지 못한(실패한) 영역이 남아 있으면 화면 번역을 요청할 수 없어 거부합니다.
`request_onscreen_subtitle_range(region_id, start, end)`·`onscreen_subtitle_range_bounds`는 그 영역의 줄 경계까지 넓힌 구간만
다시 읽습니다. 구간 기록은 대기열 항목이 아니라 영역과 그 세대에 붙어 영역을 더하거나 다른 영역을 지워도 남고, 세대가 바뀌거나 그 영역이 지워지면 함께 지워집니다.
대기열 항목을 남길지는 "세대가 없는 영역이나 현재 세대의 구간 요청이 있는가" 한 판정으로 정하고, 사용자가 대기열에서 빼면 그 영상의 구간 요청도 버립니다.
처리 한 번은 세대가 없는 영역 전체와 구간을 함께 읽고(`region_frames(..., start=, end=)`, 시각은 영상 기준), 구간 안의 줄만 새 줄로 바꿔
새 줄만 번역합니다. 그 영상의 화면 자막 읽기가 대기·읽는 중이면 원문 줄 수정과 구간 요청을 막습니다(화면 번역 줄 수정은 코어에서 막지 않고
검수 화면이 함께 막습니다). `onscreen_review_lines(region_id)`는 영역의 검수 줄을, `onscreen_subtitle_region_reviewed_line_count`는
원문·번역을 고친 줄을 한 줄에 한 번 셉니다. 검수 화면은 읽기를 마친 영역이 있을 때만 받아쓰기 자막과 영역(번호·읽을 언어)을 고르게 합니다.
v11은 시리즈 영역 `series_onscreen_regions(id, series_id, x, y, width, height, language, created_at)`과
`onscreen_subtitle_regions.series_region_id`(없으면 직접 정함)를 더합니다. 기존 영역은 모두 직접 정함입니다.
시리즈가 지워지면 시리즈 영역도 지워지고, 시리즈 영역이 지워지면 복사본은 직접 정함으로 남습니다(외래 키). 시리즈 표는
`SeriesStore`가 이전 단계 밖에서 만들지만 외래 키는 쓸 때 검사하므로 최초 생성에서도 v11 단계를 그대로 씁니다.
화(영상)의 영역 출처는 `RegionOrigin`(`direct` 직접 정함 / `series` 시리즈에서 옴) 하나이고 `OnScreenSubtitleRegion.origin`으로
영역마다 드러냅니다. `series`는 그 화가 지금 시리즈 영역의 시리즈에 속할 때만이라, 소속 맞추기 전에 끊긴 화의 영역은 `direct`로
보이고 고치기·지우기가 그 화만 바꿉니다. `onscreen_series.py`의 `OnScreenSeriesRegions`가 시리즈 영역의 적용·고치기·지우기와 소속 맞추기를 맡습니다.
`add_onscreen_subtitle_region(..., series=True)`는 시리즈에서 온 화면 시리즈 영역에 영역 하나를 더하고, 아니면 이 화의 영역 묶음
전체를 시리즈 영역으로 삼습니다(이전 시리즈 영역은 통째로 바뀜). 시리즈에서 온 화와 영역이 없는 화가 같은 영역을 받아 자동 대상으로
들어가고, 지금 화는 직접 요청입니다. `update_onscreen_subtitle_region(..., series=True, mode=...)`는 시리즈 영역을 고쳐 시리즈에서 온
화마다 그 영역의 복사본에 같은 고치기 방식을 적용하고(`RegionEdit.MOVE`는 사각형만, `REREAD`는 다시 읽어 예전 줄과 맞추기,
`REBUILD`는 다시 만들기), 사라질 검수 수(`onscreen_subtitle_region_series_impact(..., mode=...)`)는 고친 영역에서는 `REBUILD`일
때만 셉니다. `delete_onscreen_subtitle_region`은 시리즈에서 온 영역이면 시리즈에서 온 모든 화에서 지웁니다. `series=False`로
고치거나 더하면 그 화만 직접 정함이 됩니다. 여러 화의 영역·줄은 한 트랜잭션에서 바꿉니다. 제외 영상은 시리즈 영역 변경에서
빠집니다(채우거나 바꾸지 않고, 대기열에 넣지 않고, 범위에 세지 않음). 시리즈에서 온 제외 영상은 시리즈 영역을 바꾸는 순간 영역·줄·검수를
지킨 채 직접 정함이 됩니다.
`onscreen_subtitle_region_series_impact(video_id, region_id=None, delete=False)`는 확인 창의 범위
`OnScreenSeriesImpact(other_videos, reviewed_line_count, replaces_existing, change)`를 돌려주고(`change`는 `add`·`update`·
`delete`·`replace`이며 확인 창 문구가 씁니다), `expected_series_impact`가 바꾸는 순간의 범위나 변경 종류와 다르면
`OnScreenSeriesChanged`(`OnScreenRegionChanged`의 하위)로 아무것도 바꾸지 않습니다. 이 대조와 단일 화 고치기·지우기의 검수 수 대조는
진행 중 읽기를 멈추기 전에 먼저 하므로, 어긋나면 읽던 결과도 버리지 않습니다. 스캔·파일 추가·다시 연결·
시리즈 만들기·편집·자동 묶기 뒤에는 소속을 견줘, 그 동작으로 새로 들어온 화 가운데 영역이 없는 화만 시리즈 영역을 받고,
지금 그 시리즈에 속하지 않는 화의 시리즈에서 온 영역은 직접 정함이 됩니다. 이 맞추기는 상태만 보므로 몇 번 불러도 결과가 같습니다.
화면 자막 대기열 요청의 자동 대상은 그 영상의 지금 순번(직접 요청 포함)을 그대로 둡니다.
새 등록과 파일 변경 검사 때 ffprobe의 첫 일반 영상 스트림 크기를 저장하며 display matrix와
구형 rotate 태그의 90/270도 회전을 반영합니다. 해상도 미확인 기존 영상은 유휴 시간에
한 번에 한 개씩 약 1초 간격으로 읽습니다. 재생·받아쓰기·검사가 시작되면 채우기를 취소하고,
종료·재시작 후 미처리 항목부터 이어갑니다. 파일 없음·실패 항목은 알 수 없음으로 남기며
**다시 검사** 또는 파일 다시 연결로 재시도합니다. 실패한 항목을 시작할 때마다 반복하지 않습니다.
통계의 라이브러리 구성은 짧은 변 기준 SD(<720), 720p, 1080p, 1440p, 4K 이상(≥2160),
알 수 없음 분포를 표시합니다. 각 구간의 최소값을 넘으면 해당 구간에 포함합니다.
검수 기록과 구간 요청은 별도 테이블을 쓰며 기존 테이블 구조·DB 버전은 바꾸지 않습니다.
v12는 검수 전 원어 자막 원문 `transcript_line_originals`를 더합니다(분석용, 화면에 보이지 않음). 받아쓰기가 만든 줄이 처음
바뀌기 직전의 글자·시작·끝 시각을 줄마다 한 번만 남기고, 그 줄을 만든 받아쓰기 모델과 원어를 함께 적습니다. 구간 다시 만들기가
만든 줄의 모델은 `transcript_line_models`에 따로 둡니다(원어 자막의 모델 기록은 전체 받아쓰기의 모델 그대로). v12 이전에 만든 원어
자막은 `transcripts.line_models_tracked = 0`이며, 그 줄은 그 전 구간 다시 만들기의 모델을 알 수 없어 원어 자막의 모델로 적고
`model_inferred`로 표시합니다. 검수로 원어 줄을
처음 고칠 때와 구간 다시 만들기가 줄을 지울 때 남기며, 지워진 줄에는 지운 시각과 까닭(`range`)을 적습니다. 전체 다시 생성은
이미 남긴 기록에만 까닭 `whole`을 적고 고치지 않은 줄을 옮겨 적지 않습니다. 줄·원어 자막이 지워져도 기록이 남도록 둘을 외래 키로
걸지 않으며, DB 파일에 있으므로 백업과 복원에 들어갑니다. 이전 전 라이브러리에는 기록이 없습니다. `transcript_line_originals(video_id)`가
`OriginalTranscriptLine` 목록을 돌려줍니다.
v13은 화면 자막 구간 요청 `onscreen_subtitle_review_ranges`에 `whole` 열을 더합니다. 영역 고치기의 다시 읽기는 영역마다
하나인 이 자리에 `whole = 1`로 영상 전체 요청을 남겨 그 영역의 구간 요청을 대신하고, 처리는 영상 전체를 읽은 뒤 새 줄을 예전 줄과
맞춥니다(`_merge_reread`). 이전 전 구간 요청은 `whole = 0`입니다.
v14는 화별 오프닝·엔딩 구간 `episode_segments(video_id, kind, first, second)`를 더합니다. 종류(`opening`·`ending`)마다 하나이고,
오프닝의 `first`·`second`는 영상 시작에서, 엔딩은 영상 끝에서 거꾸로 센 시작까지·끝까지의 초입니다. 화마다 영상 길이로 풀어 자르고,
비거나 뒤집히면 적용하지 않습니다. 기존 라이브러리에는 구간이 없습니다.
v15는 시리즈 구간 `series_segments(series_id, kind, first, second)`(시리즈가 지워지면 함께 지움)와 `episode_segments.absent`(이 화에는
없음)를 더합니다. 기존 화의 구간은 모두 직접 정함입니다.
v16은 시청 `viewings.skipped`(오프닝·엔딩 건너뛰기 명령으로 넘긴 구간의 JSON, 기본 `[]`)를 더합니다. 시청 표는 `ViewingStore`가 만들므로
이전은 이미 있는 표에만 열을 더합니다. 다 봄·보다 만·틀어보기 판정은 `intervals ∪ skipped`(`counted_seconds`), 시청 시간·통계는
`intervals`만 씁니다. 기존 시청은 건너뛴 구간이 없습니다.
v17은 자동 건너뛰기 설정 `series_segment_auto_skip(series_id)`·`video_segment_auto_skip(video_id)`(켠 것만 행, 시리즈·영상이 지워지면
함께 지움)를 더합니다. 기존 라이브러리는 모두 꺼짐입니다.
v18은 장(챕터)에서 알아본 구간 `chapter_segments(video_id, kind, start, end)`(영상 시작 기준 초)와 장을 읽은 영상 `chapter_checks(video_id)`를
더합니다. 기존 영상은 읽지 않은 상태라 해상도와 같은 백그라운드 채우기(`ResolutionBackfill`)가 한 번 읽습니다.
v19는 화면 자막 읽기의 체크포인트 `onscreen_subtitle_checkpoints`(영역마다 하나)와 `onscreen_subtitle_checkpoint_samples`
(장별 글자, 같은 글자가 이어진 장끼리 한 행)를 더합니다. 기존 라이브러리에는 체크포인트가 없습니다. 영역이 지워지면 함께 지웁니다.
`onscreen_checkpoint.py`의 `OnScreenCheckpoints`가 영상 1분(`CHECKPOINT_SAMPLES`)마다, 그리고 영역을 다 읽었을 때 남깁니다.
줄 합치기는 앞뒤 장을 함께 보므로 합친 줄이 아니라 장별 글자와 마지막으로 OCR한 그림을 남기고, 다 읽은 뒤 전체 장을 한 번에
합쳐 중단 없이 읽은 결과와 같게 합니다. 이어 읽기는 지금 읽을 파일의 내용 지문, 영역 사각형, 읽을 언어, `OcrEngine.engine_version()`, 대상 범위가
모두 같을 때만 합니다. 읽기 시작 시 이번 대상 영역 전체의 체크포인트를 첫 장 전에 대조해 조건이 다르거나 샘플이 어긋난 체크포인트는
즉시 지우고 처음부터 읽으며, 모두 같으면 쓰기 잠금 없이 읽기 스냅샷만 씁니다.
`REBUILD`·`REREAD`·`request_range`·사각형이 바뀐 `MOVE`(시리즈 영역 변경 포함)는 요청 트랜잭션에서 그 영역의 체크포인트를 지우고,
같은 영상의 다른 영역 체크포인트는 유지합니다. 대기열 빼기(`remove_from_subtitle_queue`)와 영상 제외(`exclude_video`)는
진행 중 읽기를 먼저 취소한 뒤 대기열 행·구간 요청·체크포인트를 지웁니다. 증분 저장(`save`)은 머리 행이 남아 있을 때만(`UPDATE` `rowcount == 1`)
샘플을 덧붙이고, `resume`은 샘플 연속성(`first == len(texts)`)을 검증합니다. 이어 읽는 동안 진행 상태에 `resumed`를 함께 담아
웹 대기열에 `화면 자막 · 이어서 읽는 중 (N%)`으로 표시합니다. 정식 화면 자막을 저장하는 트랜잭션이 그 영상의
체크포인트를 함께 지웁니다. 이어 읽을 때 `FFmpegMediaReader.region_frames`는
한 번에 읽을 때와 같은 ffmpeg 명령으로 처음부터 풀면서 `skip`만큼의 장을 버립니다. OCR은 되풀이하지 않습니다. 앞부분으로 탐색해 건너뛰면
빠르지만, 장 사이가 비거나 시각·크기가 도중에 바뀌는 영상에서 다른 그림이 나와 줄이 달라집니다(#548에서 확인).
v20은 OpenCode Go 번역의 흔적을 정리합니다(#551). 고른 번역 방식이 Codex·Claude·Antigravity가 아니면 Codex로 바꾸고, OpenCode Go의 모델·추론 강도·
이어받기 설정과 `translation_routes`·`translation_fallback_notices` 표를 지웁니다. OpenCode Go로 고정했거나 넘겨받은 미완료 작업은 고정 옵션을
지워 지금 고른 CLI로 이어 갑니다. 이미 번역한 줄의 제공자 기록은 바꾸지 않습니다. 이전이 커밋된 뒤 데이터 폴더의
`secrets/opencode-go.dpapi`를 지웁니다. `secrets`가 다른 폴더로 이어지는 심볼릭 링크나 정션이면 정리를 건너뜁니다.
지우지 못하면 로그만 남기고 계속합니다. 설정에 모르는 제공자가 들어 있으면 `stored_provider`가 Codex로 읽습니다.
v21은 사용자가 서로 다른 영상이라고 한 유사 중복의 지문 쌍을 담는 `dismissed_duplicate_pairs` 표를 추가합니다(#610).

## 시청 요약

라이브러리 목록·추천·통계는 `ViewingStore`의 요약(`summary`)과 영상별로 묶은 시청 기록(`snapshot`, `ViewingSnapshot`)으로
영상별 시청 상태와 수치를 읽습니다.
저장소는 DB에 저장된 시청 기록을 영상별로 읽어 두고, 시청이 바뀐 영상만 다시 읽습니다. 바뀐 영상은 `viewing_changes(video_id, mark)`
표로 압니다. `viewings` 표의 트리거가 행이 더해지거나 바뀌거나 지워질 때마다 그 영상의 표식(`mark`)을 새 난수로 쓰므로,
어떤 연결이나 다른 코어가 써도 표식이 남고 되돌린 트랜잭션의 표식은 함께 되돌아갑니다. 요약은 읽어 둔 표식과 다른 영상만 다시 읽습니다.
표와 트리거는 `ViewingStore`가 시작할 때 `IF NOT EXISTS`로 만들며 DB 버전을 올리지 않습니다. 표식이 없던 라이브러리나 백업은 처음 한 번 전체를 읽습니다.

재생 중인 시청은 저장 전 진행분이 메모리에 있으므로, 그 영상의 상태와 수치는 요약할 때마다 읽어 둔 기록에 진행분을 덮어 다시 계산합니다.
켠 뒤 첫 요약은 시청 기록 전체를 읽고, 그 뒤로는 바뀐 영상의 시청 행만 다시 읽고 파싱합니다.

요약에서 끌어내는 값도 영상별로 계산해 둡니다(#496). 영상별 상태와 수치, 추천의 취향 가중치, 통계의 로컬 날짜별·시간대별 합계는
`ViewingSnapshot.per_video`가 그 영상의 기록 묶음에 붙여 두고, 묶음이 그대로인 영상은 다시 계산하지 않습니다. 그래서 추천 줄과
통계 화면은 켠 뒤 처음 한 번만 시청 기록 전체를 훑고, 그 뒤로는 시청이 바뀐 영상과 재생 중인 영상의 기록만 다시 훑습니다.
기간 통계의 비용은 시청 기록 수가 아니라 영상 수와 기간 안에 시청한 날짜 수를 따릅니다. 합계를 영상·날짜 단위로 먼저 더하므로
부동소수점 합의 마지막 자리는 기록을 하나씩 더할 때와 다를 수 있습니다.

목록의 영상(`Library.videos`)도 같은 방식입니다. 갱신마다 영상과 위치 행은 다시 읽지만(다른 연결이나 프로세스의 변경이 다음 갱신에 보임),
행의 값이 지난번과 같은 영상은 만들어 둔 `Video` 객체를 그대로 돌려줍니다.

## DB 연결과 저널 방식

코어의 모든 저장소는 `AppCore._connect`로 DB에 닿습니다. `database.ThreadConnections`가 스레드마다 연결 하나를 열어 두고
호출마다 다시 씁니다(ADR-0007). `with self._connect() as db:` 한 번이 트랜잭션 하나이며, 같은 스레드에서 겹쳐 열면 바깥
트랜잭션에 합류해 바깥 블록이 끝날 때 함께 커밋하거나 되돌립니다. 블록을 시작할 때마다 잠금 대기 시간을 30초로 되돌리므로,
유휴 채우기처럼 `PRAGMA busy_timeout=50`으로 줄인 호출이 다음 호출에 영향을 주지 않습니다.

저널 방식은 WAL, 동기화는 `synchronous=NORMAL`입니다. 새 라이브러리는 처음부터, 기존 라이브러리는 `Library`의 DB 이전이 끝난 직후에
바꿉니다(`ThreadConnections.enable_wal`). 백업으로 복원한 DB는 롤백 저널 방식으로 들어오므로 복원을 적용한 같은 시작 과정에서 코어가 다시 WAL로 바꿉니다.

DB 파일을 직접 바꾸거나 혼자 써야 할 때는 연결을 먼저 닫습니다. `AppCore.close()`는 그 코어가 모든 스레드에서 연 연결을,
`database.close_connections(database)`는 이 프로세스가 그 DB 파일에 연 연결을 모두 닫습니다. 닫으면 WAL이 DB 파일에 합쳐져
파일 하나만 남고, 그 뒤에 코어를 부르면 연결을 다시 엽니다. 백업 복원 적용(`_apply_backup_restore`)과 앱 종료(`__main__`)가 이렇게 합니다. 닫힌 WAL DB를 읽기 전용으로 열어 백업하면 빈 WAL과 공유 메모리 파일이 다시 남을 수 있습니다.

## 중복 실행 방지

데이터 폴더별 `QLockFile`과 `QLocalServer`를 사용하며, 서로 다른 `--data-dir`은 독립 실행됩니다.

잠금(`QLockFile`)은 소유권이고 서버(`QLocalServer`)는 창을 올려 달라는 요청을 받는 통로입니다. 소유자는 연결마다 `active`로 응답하고, 두 번째 실행은 이 응답을 받았을 때만 기존 창이 올라온 것으로 보고 끝납니다. 연결만 되고 응답 없이 끊기면 활성화로 치지 않습니다.

완전 종료를 요청하면 종료 확인과 mpv 해제 대기 중에 들어온 연결을 서버 대기열에 보류합니다. 종료를 취소하면 대기 중인 요청부터 다시 처리합니다. 종료가 확정되면 `aboutToQuit`에서 가장 먼저 서버를 닫습니다(`SingleInstance.stop_answering`). 잠금은 `__main__`이 백그라운드 DB 작업자 정리와 `core.close()`를 끝낸 뒤 `instance.close()`에서 풉니다. 이 사이에 시작한 두 번째 실행은 잠금이 풀릴 때까지 최대 `HANDOFF_WAIT_SECONDS`(30초)를 기다렸다가 새 소유자로 정상 기동합니다. 연결된 채 응답이 없어도 기한이 되면 잠금을 다시 확인하고, 얻지 못하면 작업 관리자 안내와 잠금 파일 경로를 담은 오류로 끝납니다. 백업 복원 재시작도 같은 순서라 새 프로세스는 이전 프로세스가 DB를 닫은 뒤에 복원을 적용합니다.

그 뒤 `exit_process`가 복사한 내용을 Windows 클립보드에 넘기고, mpv 해제 같은 일반 스레드를 기다리고, 로그를 비운 다음, Qt와 웹 엔진을 해체하지 않고 프로세스를 끝냅니다. 해체하는 동안 Chromium 스레드가 가끔 프로세스를 `0x80000003`으로 죽이기 때문입니다. 그래서 종료 때 꼭 해야 하는 일은 `atexit`이나 소멸자가 아니라 `main` 안에서 합니다.

응답을 보내지 않는 이전 버전 소유자(1.1.1 이하)는 연결을 받은 뒤 곧바로 끊습니다. 두 번 연달아 그렇게 끊기면 이전 버전이 창을 올린 것으로 봅니다.

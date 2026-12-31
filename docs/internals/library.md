# 라이브러리·추천·통계·검색

## 라이브러리 설정

최소 길이는 공용 `Settings` 저장소의 `library.min_duration_seconds` 키에 저장합니다.

폴더 패널 폭·창 크기·카드 크기를 바꾸거나 폴더 기록을 오갈 때는 보이던 선택 카드의 세로 위치를 유지합니다.
격자의 줄 높이와 가시 범위는 소수 픽셀 그대로 계산합니다. 스크롤을 기억하고 복원할 때만 줄 시작점과
기준점을 각각 기기 픽셀에 맞춰, 폭을 여러 번 바꿔도 브라우저의 스크롤 절삭 오차가 쌓이지 않게 합니다.

## 키 배치

코어의 `key_bindings()`는 명령·한국어 이름·현재 키·기본 키를 반환하고,
`save_key_bindings()`는 명령별 키 목록 전체를 검사해 저장합니다.
`reset_key_bindings(command)` 또는 인자 없는 호출로 개별·전체 복원을 합니다.
`set_key_bindings()`는 기존 키 배치 교체 API이며 이제 변경을 저장합니다.
생성자의 `key_bindings` 주입은 해당 인스턴스에만 적용됩니다.
저장에는 공용 `Settings`의 `keys.bindings`를 사용하고 기본값과 다른 명령만 기록합니다.
후속 기능의 새 기본 키가 기존 사용자 키와 겹치면 사용자 설정을 유지하고 새 명령은 미할당으로 표시합니다.

## 추천

공용 `core`의 다섯 기간은 `recommend.continue_watching_days`(이어 보기, 기본 30),
`recommend.revisit_days`(하이라이트 복습, 기본 30), `recommend.new_arrivals_days`(새로 추가됨, 기본 14),
`recommend.rewatch_days`(다시 보기, 기본 60), `recommend.unwatched_days`(잊고 있던 영상, 기본 30)입니다.

`core.recommendation_period_definitions()`는 설정 화면이 그릴 이름·설명·기본값·허용 범위를,
`core.recommendation_period_days()`는 다섯 기간의 현재 값을, `core.recommendation_period(criterion)`은 기간 하나의 현재 값을 돌려줍니다.
`core.set_recommendation_period_days(criterion, days)`는 검증한 값만 저장하며,
`core.reset_recommendation_period_days(criterion)`는 저장값을 지워 기본값으로 되돌립니다.
잘못된 값(음수, 무한, 상한 초과, 수가 아닌 값, 불리언)은 예외로 거부하고 저장하지 않으며,
저장한 값은 다음 추천 계산부터 바로 반영됩니다.
기존 `unwatched_days`·`revisit_days` 저장값은 계속 사용합니다. 보다 만 영상의 잊고 있던 영상 전환은
`continue_watching_days`를 따르므로 두 기간을 따로 바꾸어도 이어 보기와 겹치거나 사이에 빠지지 않습니다.
값은 0 이상 365000 이하의 유한한 일수이며 소수도 허용합니다.

이전 버전은 하이라이트 생성 시각을 저장하지 않았으므로 기존 하이라이트는 최초 업그레이드 시각부터
기간을 계산합니다. 이후 생성 시각은 별도 테이블에 저장하고, 시각·메모 편집은 생성 시각을 바꾸지 않습니다.
하이라이트를 삭제하면 그 생성·복습 시각도 제거합니다. 기존 테이블 구조와 DB 버전은 바꾸지 않습니다.

공개 코어 API: `recommendations()`는 추천 줄 목록(`RecommendationRow`: 고유 key·종류·제목·영상과 이유·겹친 태그)을 반환하며,
`dismiss_video(video_id)`, `dismissed_videos()`, `restore_dismissed_video(video_id)`로 관심 없음을 관리합니다.
`recommendation_period_definitions()`, `recommendation_period_days()`, `recommendation_period(criterion)`, `set_recommendation_period_days(criterion, days)`,
`reset_recommendation_period_days(criterion)`로 다섯 추천 기간을 읽고 검증해 저장하고 기본값으로 되돌립니다.
`viewing_status_map()`과 `video_tags_map()`은 제외·시청 없음·태그 없음까지 포함한 영상 ID별 전체 상태를
일괄 조회합니다. `library_snapshot()`은 영상·시청 상태와 기록·태그·시리즈를 한 번씩 조회한 결과를 반환하고,
목록과 `recommendations(snapshot=...)`가 같은 결과를 공유할 수 있습니다. 태그 필터는 목록에만 적용하고 추천은 전체 영상을 기준으로 합니다.
썸네일 아이콘은 경로와 파일 수정 시각으로 캐시하여 반복 갱신 비용을 줄이며 파일이 바뀌면 다시 읽습니다.

## 시청 통계

`AppCore.viewing_statistics(days, *, tz=None)`는 오늘을 포함한 최근 7·30·90·365일의
`ViewingStatistics`를 반환합니다. 기본은 시스템 로컬 시간대이며, 테스트에서는 `tz`에
`datetime.tzinfo`를 주입합니다. 시청을 시작한 날짜에 실제 재생 구간의 합집합을 세며,
틀어보기·모아보기 복습은 빼고 저장 전 진행 중인 시청도 포함합니다.
일별 시간·횟수(빈 날은 0), 이전 같은 기간 대비 증감, 최장 연속 일수, 상위 영상 5개와
전체 기간의 라이브러리 현황을 제공합니다. 이전 값이 0이면 증감률은 `None`이며 화면에서는
"이전 기록 없음"으로 표시합니다. 상위 영상은 시청 시간·횟수 내림차순, 제목 오름차순이고
제외·파일 없음 상태를 함께 반환합니다. 라이브러리 현황과 새 영상 수는 제외 영상만 뺍니다.

`AppCore.video_viewing_statistics()`는 영상 ID별 `VideoViewingStatistics`를 일괄 조회합니다.
시청 횟수·시간은 전체 기간이고, 마지막 시청은 틀어보기를 포함한 `updated_at` 최댓값입니다.
제외·파일 없음·시청 없는 영상도 반환하며, 영상 수와 무관하게 SELECT 2회로 조회합니다.
`library_snapshot().video_statistics`에도 같은 ID별 수치가 들어 있습니다. 스냅샷은
시청 상태와 수치를 한 번의 시청 조회·순회로 함께 계산하므로 카드에서 별도 API를 다시 부를 필요가 없습니다.
저장 시 이미 병합한 구간은 그대로 합산하고, 행과 진행 중 시청을 확보한 뒤 읽기 트랜잭션을
닫고 파싱합니다. 기간 통계는 SELECT 5회이며 필요한 날짜의 로컬 자정 경계를 한 번 만들고
시작 시각을 `bisect`로 찾습니다. 범위에서 이틀 이상 먼 ISO 날짜는 시간대 변환 없이 건너뜁니다.
반환 dataclass의 시간 단위는 초, 날짜·시각은 ISO 문자열이며
`dataclasses.asdict()` 후 JSON으로 직렬화할 수 있습니다. 순수 계산은 `statistics.py`의
`viewing_statistics(viewings, videos, days, today, tz, settings)`와
`video_viewing_statistics(viewings, video_ids, settings)`에 있습니다.

### 통계 화면

`AppCore.statistics_dashboard(days, *, tz=None)`가 기존 `ViewingStatistics`와
요일/시간대 배열, `LibraryInventory`를 한 읽기 스냅샷에서 반환합니다.
영상 수와 무관하게 SELECT 8회이며 시청 기록은 한 번만 순회합니다.
`web_statistics_page.py`는 활성화/시청 종료 때 100ms 뒤 작업자에서 계산하고,
연속 요청을 합치며 오래된 응답을 폐기합니다. 비활성화 시 시작 전 계산은 취소합니다.
`web_statistics_contract.py`의 `STATISTICS`에 dataclass를 등록하며 생성기는 가변 길이 tuple을
TypeScript 배열, 고정 길이 tuple을 TypeScript tuple로 확장합니다. 기존 TypedDict 출력은 유지합니다.
차트는 shadcn Chart 합성 구조와 정확히 고정한 `recharts@3.10.1`을 쓰며 색은 기존 토큰을 사용합니다.

## 중복 정리

`duplicates.py`가 제외하지 않았고 위치가 둘 이상인 영상을 `DuplicateGroup`으로 묶고, `CleanupRequest`를 받아 `CleanupResult`를 돌려줍니다
([ADR-0014](../adr/0014-safe-trash-and-exclude-for-duplicate-cleanup.md)).
`AppCore`는 `trash` 어댑터를 주입받으며, 없으면 정리를 거절합니다. 앱은 `__main__.py`에서 `trash.RecycleBin`을 넣습니다.

- 요청의 남길 위치와 옮길 위치를 합치면 지금 그룹의 위치 전부와 같아야 합니다. 화면이 오래됐으면 거절합니다.
- 요청에는 확인 창이 알린 끊길 외부 자막도 실립니다. 어느 영상이 자막을 가져가는지는 검사와 같은
  `external_subtitles.longest_video_key`로 정합니다.
- 정리는 다음 순서로 합니다. 오래 걸릴 수 있는 일은 모두 마지막 확인보다 먼저 합니다.
  1. 휴지통, 지금 그룹, 재생 여부로 요청을 거릅니다. 여기서 거절하면 DB는 바뀌지 않습니다.
  2. 코덱 읽기가 끝나기를 기다려 잠금을 얻고 정리가 끝날 때까지 쥡니다.
  3. 자막 연결을 새로 읽고 끊길 자막이 다르면 거절합니다. 없거나 다른 곳으로 연결됐거나 읽지 못한 폴더의 자막 기록은
     그대로 두고, 그 폴더와 아래에 있는 옮길 파일은 옮기지 않습니다.
  4. 파일마다 옮길 파일의 지문, 남길 파일 하나의 지문, 휴지통 설정을 확인합니다.
  5. 남길 위치 전부의 실제 경로와 식별자(크기·수정 시각·장치·inode)를 봅니다. 하나라도 다른 곳으로 연결됐거나 확인할 수 없으면
     거절합니다. 없는 위치는 셈에서 뺍니다.
  6. 옮기기 바로 앞에서 남길 파일과 옮길 파일의 실제 경로·식별자, 옮길 파일이 남길 위치와 다른 실제 파일인지, 재생 여부를 다시 봅니다.
- 5에서 본 뒤 옮길 때까지 다른 남길 위치가 바뀌는 것과, 6에서 본 뒤 옮길 때까지 두 파일이 바뀌는 것은 알아채지 못합니다.
  크기와 수정 시각을 그대로 둔 덮어쓰기도 마찬가지입니다. 까닭은 ADR-0014의 경계에 있습니다.
- 끊길 자막은 첫 파일을 옮기기 전에 한 번만 대조합니다. 그 뒤 파일을 확인하거나 옮기는 동안 새로 생긴 자막은 알리지 못합니다.
- 확인한 남길 파일 하나는 옮기는 동안 열어 둡니다. Windows에서는 그사이 그 파일과 상위 폴더를 지우거나 옮길 수 없습니다.
- 하나를 옮길 때마다 그 위치를 바로 커밋합니다. 정상 종료는 정리가 끝날 때까지 막습니다. 기록에 실패했거나 옮긴 직후 강제 종료됐으면
  옮긴 위치가 DB에 남으며 다음 검사가 맞춥니다.
- 검사와 같은 잠금을 기다리지 않고 잡습니다. 검사 중이면 거절하고, 정리 중에는 검사가 위치를 바꾸지 못합니다.
- `RecycleBin`은 휴지통이 없거나 바로 지우도록 설정된 드라이브와 휴지통 최대 크기보다 큰 파일을 옮기기 전에 거절합니다.
  옮기는 함수는 이 확인을 하는 `prepare()`만 돌려줍니다.
- 코덱은 DB에 저장하지 않습니다. 펼친 그룹의 파일만 뒤에서 읽고, 경로와 크기·수정 시각이 같으면 다시 읽지 않습니다.
  유사 중복 그룹도 같은 읽기를 쓰며, 두 섹션을 통틀어 한 그룹만 펼칩니다.

### 유사 중복

`near_duplicates.py`의 `NearDuplicateFinder`가 `AppCore.near_duplicates()`의 `NearDuplicates`를 만듭니다. 결과는 저장하지 않습니다.

- 대상은 제외하지 않았고 위치가 있으며 10초 이상인 영상입니다. 그 가운데 장면 색인을 마친 영상은 `SceneIndex.summaries()`의 요약 벡터로 견주고, 나머지는 미색인 수로만 셉니다.
- 요약 벡터의 코사인이 0.94 이상이고 길이 차이가 5초 이하이면서 긴 쪽의 3% 이하인 쌍을 잇고, 이어진 영상을 한 그룹으로 묶습니다.
  10초를 포함한 네 값은 사용자가 정한 값이며 측정해서 고른 값이 아닙니다.
- `find_near_duplicates`는 길이순으로 세워 길이 조건에 맞는 범위만 블록끼리 곱합니다. 전체 유사도 행렬을 만들지 않습니다.
- 추천 원본은 픽셀 수, 평균 비트레이트, 기록 수(태그·하이라이트·자막) 순으로 고릅니다. 사용자가 바꾼 원본은 화면 상태이며 그룹 구성이 바뀌면 추천으로 돌아갑니다.
- 무시는 `dismissed_duplicate_pairs`에 지문 쌍으로 저장합니다. 한 번에 무시한 쌍은 `created_at`이 같고, 해제는 이 값으로 한 번에 지웁니다.
  영상 ID가 아니라 지문이라 파일을 옮기거나 다시 등록해도 남습니다. 무시한 쌍은 잇지 않을 뿐이라 다른 영상을 거쳐 이어지면 한 그룹에 남습니다.
- 무시와 해제는 코어 잠금을 쓰지 않아 검사 중에도 됩니다.
- 웹은 `web_near_duplicates.py`의 `NearDuplicateSearch`로 `SuggestionSearch`에서 찾습니다. 중복 정리 구역에 들어올 때, 보는 동안 라이브러리가 바뀔 때,
  보는 동안 영상의 장면 색인이 끝났을 때, 무시하거나 해제한 뒤에만 찾습니다. 탭을 떠나거나 구역을 닫거나 앱을 끝내면 취소합니다.
  찾다가 탭을 떠났거나 떠난 뒤에 요청이 오면 기억해 두고 돌아왔을 때 한 번만 찾습니다. 구역을 닫거나 앱을 끝내면 이 기억도 지웁니다.
  색인이 끝났는지는 폴더 관리의 1초 타이머가 `AppCore.scene_index_finished_count`로 봅니다. 색인 도중의 저장에도 오르는 `scene_index_version`과 달리
  영상 하나를 끝까지 색인했을 때만 오르고, 저장소를 읽지 않습니다. 찾기를 시작할 때의 값을 기억해 달라졌으면 다시 찾으며, 돌고 있는 찾기는 취소하지 않고
  끝난 뒤 한 번 더 찾습니다. 보지 않는 동안 끝난 색인은 돌아왔을 때 한 번 찾습니다. 웹에 새 `libraryChange`를 알렸으면 웹이 곧 부탁하므로 기다립니다.
  결과와 실패는 `foldersNearDuplicatesFound` 신호로, 찾는 중인지는 `foldersNearDuplicatesSearching` 신호로 보냅니다.
  요청의 응답은 결과보다 늦게 올 수 있어 화면은 응답으로 진행 표시를 바꾸지 않습니다. 복사본 목록은 이 결과를 기다리지 않습니다.

### 유사 중복 정리

`near_duplicate_cleanup.py`의 `NearDuplicateCleaner`가 원본 하나를 남기고 나머지 영상을 하나씩 정리합니다. 합치는 규칙은 `record_merge.py`의 `merge_records()`에 있고,
합칠 기록은 `record_inputs.py`가 읽습니다. 버릴 영상은 `source_records()`, 원본은 `target_records()`입니다. `merge_records()`는 이 둘이 읽은 것만 옮겨 적습니다.

- 기록이 바뀌었는지는 합친 결과가 아니라 합치는 데 쓰는 기록으로 봅니다. `merge_inputs()`가 버릴 영상과 원본을 견줘 종류(`RecordKind`)마다 병합에 쓰이는 값만 냅니다. DB를 읽기만 합니다.
  - 태그는 원본에 없는 것의 ID와 이름, 하이라이트는 시각·메모·태그·만든 때·다시 본 때와 `same_highlight()`가 원본에서 고른 하나의 ID·시각·메모·태그, 시청은 원본에 없는 것과 이어볼 위치입니다.
    고르지 않은 원본의 하이라이트는 견주지 않습니다. 고른 것의 시각은, 뒤 영상이 앞선 영상이 더한 하이라이트 쪽에 더 가까워지는지를 정하므로 견줍니다.
  - 자막은 줄·모델·원래 글·검수·번역·제공자·번역 안 함 표시이고, 옮길 자막이 있을 때만 싱크와 용어집을 봅니다.
    이어 줄 번역 요청이 있으면 그 대상 줄과 저장된 번역·제공자도 견줍니다. 요청의 상태나 재시도 시각은 옮기지 않으므로 견주지 않습니다.
  - 원본에 이미 있는 종류의 자막은 원본에 있다는 것만 봅니다. 그 종류는 버릴 영상의 자막도 견주지 않아, 뒤에서 번역이 도는 동안에도 정리할 수 있습니다.
  - 시리즈 소속(`RecordKind.SERIES`)은 원본이 시리즈에 없을 때만 버릴 영상의 소속(`SeriesMembership`: 시리즈 ID·이름·`edited`·`position`·표시 회차 `episode`)을 견줍니다. 원본이 이미 시리즈에 있으면 원본의 소속 여부만 보고 버릴 영상의 시리즈는 견주지 않습니다.
  - 합치는 데 새 기록을 쓰게 되면 `source_records()`나 `target_records()`에서 읽고 `merge_inputs()`에도 넣습니다.
- 미리보기의 `token`은 그룹, 원본, 위치, 끊길 외부 자막, 버릴 영상마다의 `merge_inputs()`의 해시입니다. 개수가 같아도 글이 바뀌면 달라지고, 바뀐 것이 없으면 다시 미리 봐도 같습니다.
  앞선 영상의 자막을 옮기면 쓰지 않을 뒤 영상의 자막도 들어갑니다. 앞선 영상의 파일을 옮기지 못하면 뒤 영상의 자막을 옮기기 때문입니다.
- `preview()`는 쓰기 잠금 없이 기록을 읽어 `token`까지 계산하고, 수를 세려고 `merge_records()`를 버릴 영상마다 한 번씩 순서대로 돌린 뒤 되돌립니다. 그래서 확인 창의 수가 실행 결과와 같습니다.
  읽은 뒤 잠그기 전에 다른 연결이 DB를 바꿨으면(`PRAGMA data_version`) 다시 읽고, 세 번 거듭되면 그때만 잠근 채 읽고 `token`을 계산합니다. 자막은 한 번만 복사되므로 잠그는 시간은 버릴 영상의 수에 따라 늘지 않습니다.
- 정리는 `token`과 원본 파일을 확인한 뒤에만 외부 자막 연결을 새로 읽고 `token`을 다시 견줍니다. 앞의 확인에서 거절하면 DB는 바뀌지 않습니다.
  뒤에서 거절하면(확인한 뒤 디스크의 외부 자막이 달라짐) 새로 읽은 자막 연결만 남습니다.
- 정리하는 동안 다른 작업이 기록을 바꿀 수 있어 버릴 영상마다 `merge_inputs()`를 확인한 것과 다시 견줍니다.
  - 영상을 시작할 때와 첫 파일을 실제로 옮기기 바로 앞(`move_all()`의 `before_first_move`)에서 달라졌으면 그 영상은 하나도 옮기지 않습니다(`STOPPED`).
    읽는 동안 다른 연결이 커밋했으면(`PRAGMA data_version`) 다시 읽어 견주고, 세 번 거듭되면 옮기지 않습니다. 파일을 옮기는 동안 쓰기 잠금을 쥐지 않으므로 이 확인과 실제 이동 사이의 아주 짧은 틈에 바뀐 것은 아래처럼 합친 뒤 경고합니다.
  - 첫 파일을 옮긴 뒤 달라졌으면 합치고, 달라진 종류를 `DiscardResult.changes`에 담아 경고로 보입니다. 이때 버리면 기록이 휴지통에 간 영상에 남기 때문입니다.
  - 버릴 영상의 기록은 확인한 것과 그대로 견줍니다. 원본의 기록은 앞선 영상을 합치면 달라지므로, 합치는 트랜잭션 안에서 합치기 바로 앞의 원본을 기준과 견주고 합친 바로 뒤의 원본을 다음 기준으로 삼습니다.
    합치기 앞에 이미 달라져 있던 것은 뒤의 영상에도 남겨 그 영상을 멈춥니다. 다음 기준을 읽지 못하면 이미 합친 것은 두고 뒤의 영상만 멈춥니다.
- 그룹의 영상을 하나라도 재생하면 첫 파일을 옮기지 않은 영상은 시작하지 않습니다(`STOPPED`). 영상을 시작할 때와 첫 파일을 옮기기 바로 앞에서 지금의 재생 세션과 정리를 시작한 뒤의 재생 알림을 함께 봅니다.
  알림은 시청을 저장한 뒤에야 오므로 세션을, 바로 끝낸 재생은 세션에 남지 않으므로 알림을 봅니다. 둘째 파일부터는 지금 재생 중일 때만 남은 파일을 두고 멈춥니다(`FILES_LEFT`). 이미 합친 영상은 그대로입니다.
- 파일은 `duplicates.py`의 `kept_problem()`과 `move_all()`로 옮깁니다. 복사본 정리와 같은 확인이며, 남길 파일의 지문(`KeptVideo.fingerprint`)이 원본의 것이라는 점만 다릅니다.
- 원자 단위는 버릴 영상 하나입니다. 모든 위치를 옮겼을 때만 `merge_records()`, `excluded = 1`, 대기열 맞춤을 한 트랜잭션으로 커밋합니다.
  결과의 `DiscardState`는 합침(`MERGED`), 옮기지 못한 파일이 있음(`FILES_LEFT`), 병합 저장 실패(`NOT_MERGED`), 시작하지 않음(`STOPPED`)입니다.
- 버린 영상의 행과 기록은 지우지 않습니다. 옮긴 위치의 행만 지웁니다.
  옮겼지만 위치의 행을 지우지 못한 파일(`CleanupResult.unrecorded`)은 옮긴 파일이며, 옮기지 못한 파일(`failures`)과 따로 알립니다.
- 하이라이트가 같은지는 `highlights.same_highlight()`로 봅니다. 제안을 저장할 때와 같은 판정입니다. 버릴 영상을 합치기 직전의 원본 하이라이트와만 견주므로 버릴 영상 안에서 가까운 둘은 둘 다 옮겨집니다.
- 자막은 새 세대·줄 ID로 옮겨 적고, 옛 ID와 새 ID의 대응표로 검수·원본·모델·번역·제공자를 함께 옮깁니다. 화면 자막은 원본에서 줄이 없는 같은 자리(작은 쪽 넓이의 절반 이상 겹침)의 영역을 채우고, 없으면 새 영역으로 더합니다.
  어느 쪽이든 원본의 영역 묶음은 직접 정함이 되어, 같은 시리즈의 다른 화에서 시리즈 영역을 지워도 옮긴 자막이 남습니다.
  원본이 같은 종류의 자막을 기다리거나 만드는 중이면 그 요청을 빼거나 새 항목으로 바꿔 진행 중이던 결과가 옮긴 자막을 덮지 않게 합니다.
- 버릴 영상의 번역 요청이 지금 세대의 것이고 저장된 번역이 한 줄이라도 있으면 원본의 요청으로 이어 줍니다. `record_merge.py`가 대상 줄·저장된 번역·제공자를 새 줄 ID로 바꾸고,
  `Translations.continue_copied()`가 같은 트랜잭션에서 원본에 대기 요청을 만듭니다. 상태·오류·재시도 시각·한도 횟수·작업 옵션은 옮기지 않습니다.
  저장된 번역은 요청이 다 끝나야 확정되므로 `translation_lines`에 바로 넣지 않습니다. 번역 줄 수(`MergedSubtitles.translated`)는 확정 번역과 저장된 번역이 있는 줄을 한 번씩만 셉니다.
  이어 준 요청이 있으면 `GlossaryStore.begin_job()`이 옮긴 용어집을 지우지 않습니다.
  저장된 줄이 없는 요청은 옮기지 않습니다. 원본이 자동 번역 대상일 때만 새 요청이 생기므로, 한국어 다듬기나 이미 확정된 줄을 다시 번역하던 요청은 저장된 줄이 없으면 이어지지 않습니다.
- 옮겨 적은 시청은 두 영상에 모두 남습니다. 시작·갱신 시각, 길이, 재생한 구간, 건너뛴 구간이 모두 같으면 같은 시청입니다(`viewing.SAME_VIEWING`).
  이미 옮긴 시청인지, 통계와 취향 점수가 한 번만 셀 시청인지를 모두 이것으로 정합니다.
  통계와 취향 점수는 `ViewingSnapshot.without_repeats(preferred_owners)`로 읽습니다. 같은 시청은 제외하지 않은 영상의 것으로 세고, 그런 영상이 여럿이거나 없으면 가장 나중에 적은 쪽의 것으로 셉니다.
  어느 영상의 것인지는 저장하지 않고 읽을 때 정하므로 제외하거나 되돌린 직후에도 맞습니다.
  시청의 길이와 구간은 원본의 길이로 자르지 않습니다. 다 봤는지는 그 시청의 길이로 판정하므로 자르면 통계의 합이 달라집니다.
- 이어볼 위치를 합칠 때는 옮긴 시청 가운데 하나에만 남기고 원본의 길이를 넘지 않게 합니다.
- 시리즈 소속 이어받기는 원본이 아직 시리즈에 속해 있지 않을 때만 수행합니다.
  - 버릴 영상 중 수동·편집 시리즈(`series.edited = 1`)를 자동 시리즈(`series.edited = 0`)보다 우선 선택하고, 같은 우선순위에서는 `choice.discard` 순서의 첫 번째 영상을 고릅니다. 남은 버릴 영상에 수동·편집 시리즈가 있으면 앞선 자동 시리즈를 건너뛰는 `defer_auto` 판정을 `preview()`와 `clean()`이 같이 써 미리보기와 실행 결과를 일치시킵니다.
  - `series_videos`에서 자리를 넘긴 버릴 영상의 행을 원본으로 교체(`video_id` 갱신)해 제외를 되돌릴 때 같은 회차가 중복되지 않게 하며, 자리를 넘기지 않은 나머지 버릴 영상의 `series_videos` 행은 건드리지 않고 기존 `excluded = 1` 숨김을 유지합니다.
  - 자리를 이어받은 원본 영상과 자리를 넘긴 버릴 영상을 함께 `series_overrides`에 등록해 `SeriesStore.regroup()`에서 원본은 `edited = 0` 자동 시리즈를 포함한 기존 자리를 보존하고, 자리를 넘긴 버릴 영상은 파일을 되돌리고 제외를 해제해 다시 검사해도 자동 재편입으로 중복 회차가 생기지 않게 막습니다. 자리를 넘기지 않은 나머지 버릴 영상은 `series_overrides`에 넣지 않으며, 이어받은 시리즈 자체의 `edited` 플래그는 바꾸지 않습니다. `edited = 0` 자동 시리즈 재묶기 시 보호 구성원(`series_overrides`)은 예전 목록에서 살아남은 뒤 이웃 앞(없으면 앞 이웃 뒤, 둘 다 없으면 기존 순번)에 끼워 넣어 앞·중간·마지막 화가 새로 들어와도 순서를 유지하고, 일반 파일 없음·제외 구성원은 앞선 보호 구성원 수를 보정한 기존 저장 순번 기준으로 배치해 새로 추가된 화와 회차 순서를 맞춥니다.
  - `AppCore.clean_near_duplicates()`는 병합 전에 그룹 영상의 소속 스냅샷(`_onscreen_series.memberships()`, `_segments.memberships()`)을 잡아 `_follow_moved_files()` → `_regroup()`의 `follow_membership()`으로 넘깁니다. 이로써 원본의 시리즈 화면 자막 영역 상속(직접 정한 영역은 유지)과 자리를 넘긴 영상의 시리즈 구간 보존이 자연스럽게 이어집니다.
  - 알려진 한계: 다중 버릴 영상 정리에서 앞선 자동 시리즈 영상(`B1`)이 뒤의 수동·편집 시리즈 영상(`B2`)에 양보해 이미 병합·제외된 뒤 `B2`의 파일 이동이나 병합이 실패(`FILES_LEFT` 등)하면 `B1`의 자동 시리즈는 소급 이어받지 않습니다. `B2`의 실패 원인을 해결하고 다시 정리하면 그때 `B2`의 수동 시리즈를 이어받습니다. 반대로 우선 선택된 앞선 영상이 먼저 실패하면 남은 뒤 영상의 시리즈를 이어받을 수 있어 자막 복사 정책과 일관됩니다. 또한 원본이 이어받은 원래 회차 번호는 별도 저장하지 않으므로, 자동 시리즈에서 `E01, 원본(2화), E04` 사이에 `E03`이 나중에 들어오는 경우처럼 앞뒤 이웃만으로 원래 회차 번호를 구분할 수 없는 상황에서는 `E04` 바로 앞에 놓입니다.
- 합치지 않는 것: 화별 오프닝·엔딩 구간, 화별 음성 트랙 선택, 관심 없음, 자막 대기열, 저장된 번역이 없는 번역 요청, 읽기 체크포인트, 다시 만들기 구간.
- 웹은 `NearCleanupPreviews`가 미리보기를 뒤에서 계산해 `foldersNearCleanupPreviewed`로 보냅니다. 마지막에 물은 것만 답합니다. 실행은 복사본 정리와 같은 작업자를 씁니다.

## 검색 색인

미정규화 줄이 1만 개 이상이면 정규화 후 FTS5 `rebuild`를 한 번 실행하며,
소량 변경은 행별로 갱신합니다. 원문은 저장 트리거로 반영하고 정규화 값은 색인 준비 또는 검색 직전에
앱 코어가 채웁니다. `prepare_search()`와 `search_index_ready`로 준비와 상태를 조회할 수 있고,
화면 없이 `search()`를 직접 호출해도 필요한 준비를 수행합니다. 트리거는 SQLite 내장 기능만 사용하므로
앱 전용 함수를 등록하지 않은 구 빌드나 외부 도구에서도 저장·수정·삭제할 수 있습니다.
줄 수정·구간 교체(#9)를 포함한 모든 쓰기 경로에 트리거가 적용되므로 별도 색인 갱신 호출이 필요 없습니다.
장면 시각은 색인에 복사하지 않고 검색할 때 원어 자막 줄에서 읽으므로 번역 결과도 최신 시각을 표시합니다.
제목·파일 이름·태그·메모는 검색할 때 현재 값을 읽습니다.
`AppCore.search(query)`는 `SearchResponse(results, truncated)`를 반환하며,
각 결과는 원어(`transcript`)와 번역(`translation`) 출처, 일치한 원문, 장면 시각과 파일 없음 상태를 포함합니다.

## 장면 색인

`scene_index.SceneIndex`는 고른 영상만 백그라운드에서 색인합니다. 모델은 SigLIP 2 ViT-B/16 ONNX 내보내기
(`runtime_assets.SCENE_MODEL_FILES`, 커밋·크기·SHA-256 고정, 합계 약 1.5 GB)를 `runtime/scene-model`에
처음 색인할 때 받습니다. 받는 동안에는 `.partial` 폴더에만 쓰고, 실패하거나 멈추면 그 폴더를 지웁니다.
내려받기를 멈춘 뒤에 들어온 색인 요청은 멈춘 실행의 실패와 상관없이 남습니다.
모델을 열지 못하면 파일 해시를 다시 확인해, 다르면 완료 표시(`ready.json`)를 지워 다음 요청이 다시 받게 합니다.

프레임은 ffmpeg로 2초마다 224×224(늘이기, bicubic)로 읽고 스레드 2개·낮은 우선순위로 인코딩합니다.
이미지 모델의 입력은 고정 배치 1(`[1, 3, 224, 224]`)이라 한 장씩 추론하고, 출력이 한 장에 벡터 하나가 아니면
저장하지 않고 실패로 둡니다. DB 저장만 `SCENE_SAVE_BATCH`(16)장씩 묶습니다. 간격보다 짧아 한 장도 나오지 않는 영상은
첫 프레임 한 장을 0초 장면으로 씁니다. 그것도 없으면 그 영상은 실패이며, 장면이 없는 영상은 끝난 것으로 적지 않습니다.
재생 중에는 쉬었다가 `sampled_until`부터 이어 갑니다.

장면 색인 가속이 `auto`면 `adapters.scene_frames(hardware=True)`가 `-hwaccel d3d11va`로 먼저 읽습니다. 나머지 인자는 CPU와 같으므로 간격·크기·화소
형식이 그대로이고, ffmpeg가 말없이 CPU로 바꿔 풀어도 결과가 같습니다. 실패하거나 한 장도 나오지 않으면 이미 낸 장면은 두고
CPU로 같은 곳부터 다시 풀어 그다음 장면부터 냅니다(실패한 시각으로 탐색하면 끝이 깨진 영상에서 남은 부분이 모두 오류라 ffmpeg가 실패합니다). ffmpeg는 디코딩 오류가 나도 빈 구간을 앞 장면으로 메우고 종료 코드 0으로 끝날 수
있습니다. 그래서 GPU 읽기에는 `-xerror`를 붙이고, 오류 출력이 나오는 즉시 ffmpeg를 끝내 실패로 봅니다. GPU가 못 푸는 영상을 ffmpeg가 오류를
찍고 스스로 CPU로 푸는 때도 여기에 걸려, 끝까지 기다렸다 두 번 읽지 않습니다. CPU 읽기는 전처럼 오류를 넘어가며 끝까지 읽습니다. 이 전환은 그 읽기에만 머뭅니다. 다음 영상이나
쉬었다 이을 때는 다시 GPU로 시도하고, `_gpu_failed`와 진행 줄의 장치(이미지 모델의 장치)도 바꾸지 않습니다. 반대로 이미지 모델이 CPU로 바뀌어도
디코딩은 설정을 따릅니다. 까닭은 `GPU로 디코딩하지 못해` 경고로 로그에 남습니다.

이미지 모델(`visual.onnx`)을 돌릴 장치는 장면 색인 가속(`scene_index.acceleration` 설정, `auto`·`cpu`, 기본 `auto`)이 정합니다
([ADR-0011](../adr/0011-directml-as-the-single-onnxruntime.md)). `auto`는 `DmlExecutionProvider`로 GPU 세션을 열기 전에
`DirectML.dll`(개발 `.venv`의 `onnxruntime/capi/DirectML.dll`, 없으면 `GetSystemDirectoryW`로 얻은 시스템 폴더의 전체 경로)이 로드되고
`DMLCreateDevice1`을 내보내는지 먼저 확인합니다(`check_directml_dll`). 쓸 수 없으면 GPU를 시도하지 않고 경고를 로그에 남긴 뒤 CPU로 열어
지연 로드 시 네이티브 예외 종료를 막으며, 세션을 열다 실패해도 경고를 로그에 남긴 뒤 CPU로 엽니다. `cpu` 설정과 늘 CPU에서 여는
검색어 모델(`textual.onnx`)은 이 확인을 하지 않습니다. `SceneIndex`는 영상을 읽기 시작할 때와 쉬었다 이을 때마다 설정을 읽어
`SceneEncoder.prepare_images(acceleration)`에 넘기므로, 읽는 중에 바꾼 값은 다음 영상이나 다음에 이어 읽을 때부터 쓰입니다.
`prepare_images`는 연 세션의 실행기 목록으로 실제 장치(`gpu`·`cpu`)를 돌려주고, 이 값이 `SceneIndexStatus.device`를 거쳐 검색 화면의 진행 줄에 나옵니다.
모델 키에는 장치가 들어가지 않으므로 설정을 바꿔도 저장한 벡터를 지우지 않습니다.
`auto`에서 `DirectML.dll` 확인이나 GPU 세션 열기에 실패했거나, 연 뒤에 추론이 실패하거나 출력 모양·빈 벡터·차원 불일치나 숫자가 아닌 값(NaN·무한대)이 나오면(`SceneGpuError`) `SceneIndex`가
CPU로 바꿔 실패한 장면부터 같은 영상을 잇습니다. GPU 추론이 실패한 시점에 멈춤·종료·재생이 이미 들어와 있으면 `_gpu_failed`만 남기고
CPU 모델을 열지 않고 빠져나옵니다. CPU 모델을 여는 사이에 들어오면 다 연 뒤 재추론만 건너뜁니다. 다음에 이을 때는 두 경우 모두, 재생이면 앞서 인코딩한 장면을 저장해 두고 실패한 장면부터, 멈춤·종료면 마지막으로 저장한 묶음 다음부터 읽습니다. 앱을 다시 켜면 설정에 따라 장치를 다시 고르지만, 그 전까지는 설정이 `auto`여도 CPU로 엽니다(`_gpu_failed`, 저장하지 않음).
그동안 `SceneIndexStatus.gpu_failed`가 참이고 진행 줄에 "GPU를 쓸 수 없어 CPU로 진행 중"이 나옵니다. 설정이 `cpu`면 나오지 않습니다.
CPU에서도 추론이 실패하면 저장하지 않고 그 영상을 실패로 둡니다. 모델 파일이 손상되어 GPU와 CPU 모두 열지 못한 것은 GPU 실패로 치지 않습니다.

영상의 정체성은 지문입니다. 색인을 시작할 때와 쉬었다 이을 때마다 `Library.verified_location`으로 지금 위치의
파일 내용이 그 지문과 같은지 다시 확인합니다. 묶음을 저장하기 직전마다, 그리고 끝났다고 적기 직전에 제외 여부와
파일(크기·수정 시각·파일 식별자), 내용 지문을 다시 확인합니다(`SceneSource.check`, 묶음마다 64 KiB 세 곳 읽기).
크기·수정 시각이 같은 다른 파일로 바꾼 것은 파일 식별자로, 제자리에서 내용만 바꾼 것은 내용 지문으로 잡습니다.
그래서 저장소에 있는 장면은 모두 저장할 때 내용이 그 지문과 같았던 파일에서 읽은 것입니다. 확인이 실패하면 그 묶음은
저장하지 않고 그 영상을 실패로 둡니다. 멈춤·재생 시작·디코더나 모델 오류·종료로 끊겨도 확인하지 못한 장면은
저장되지 않으며, 이미 저장한 묶음은 남아 다음에 `sampled_until`부터 잇습니다. 실패는 영상별로 기억해(앱을 끄면 사라짐)
`SceneIndexStatus.failures`로 내보내고, 줄의 나머지 영상은 계속 색인합니다. 같은 영상을 다시 요청하면 실패를 지우고 다시 시도합니다.
멈춘 실행이 뒤늦게 낸 실패는 적지 않습니다.

벡터는 데이터 폴더의 `scene_index.sqlite`에 지문별 float16으로 저장합니다. 저장소 객체(경로 해석 포함)는 `SceneIndex`를
만들 때 만들고, DB 파일은 처음 읽거나 쓸 때 엽니다(만들기, WAL, 표). `status`·`request`·`stop`·`shutdown`이 쓰는 상태 잠금은
파일 시스템과 DB를 기다리지 않습니다. 표 만들기와 다른 모델의 옛 벡터 지우기는 한 트랜잭션입니다. 저장소의 모델 키는 모델 ID, 고정한 파일
해시, 전처리 버전(`SCENE_PREPROCESS_VERSION`)으로 만들며, 키가 다르면 이전 행을 지웁니다. 색인 작업이 끝날 때마다
라이브러리에 없는 지문의 장면을 지웁니다(`AppCore.prune_scene_index`). 지울 후보(저장된 지문)를 먼저 정한 뒤 라이브러리의
지문을 한 번의 조회로 읽으므로, 그 사이 등록하거나 제외를 되돌린 영상의 장면은 지우지 않습니다.
파일 없음·제외 상태의 영상은 되돌릴 수 있으므로 지우지 않습니다.

### 비슷한 영상 제안

`AppCore.similar_videos(tag_id)`는 태그가 붙은 영상(예시)과 화면이 닮은, 그 태그가 없는 영상을 점수 순으로 돌려줍니다.
영상마다 요약 벡터 하나를 견줍니다([ADR-0012](../adr/0012-video-summary-vector-for-similar-videos.md)). 요약은 장면 벡터를 평균 내
길이 1로 맞춘 것이고, `scene_index.sqlite`의 `scene_summaries`에 지문과 표현 버전(`SCENE_SUMMARY_VERSION`)으로 저장합니다.
`SceneStore.finish`가 색인을 끝냈다고 적는 트랜잭션에서 함께 저장하고, 장면을 더하거나 지우면 요약도 지웁니다.
요약이 없거나 버전이 다른 영상은 `SceneStore.summaries`가 처음 찾을 때 영상마다 한 트랜잭션으로 만듭니다. 도중에 창을 닫으면
만든 것은 남고 다음에 이어서 만듭니다. 이때 장면 검색의 벡터 캐시는 쓰지 않습니다.

`AppCore.attach_tag_to_videos`는 이번에 새로 붙은 영상 ID만 돌려주고, `detach_tag_from_videos`는 그 영상에서 태그를 뗍니다.
되돌릴 수 있는 마지막 일괄 부착 하나는 `web_dialogs_undo.TagUndo`가 메모리에 8초 동안 들고 있습니다. 다음 일괄 부착이 시작되거나
그 태그를 지우면 먼저 사라집니다. 안내는 태그 대화상자가 열려 있으면 그 안에, 대화상자가 없으면 셸 안내 묶음에 보입니다(`DialogSnapshot.tag_undo`).

제안 거절은 라이브러리 DB의 `dismissed_suggestions(tag_id, fingerprint)`에 남습니다. 영상 번호가 아니라 내용 지문([ADR-0002](../adr/0002-identify-videos-by-content-fingerprint.md))이라
파일 이름이나 위치가 바뀌어도 이어집니다. 태그 표처럼 `Tags`가 시작할 때 없으면 만들므로 DB 버전은 올리지 않습니다. 태그를 지우면 외래 키로 함께 지워집니다.
한 편씩 붙이는 `add_video_tag`는 같은 트랜잭션에서 그 태그의 거절을 지웁니다. 일괄 부착과 되돌리기는 거절을 만들지도 풀지도 않습니다.
창은 지금 보인 후보만 붙이므로 거절한 영상이 일괄 부착에 들어올 길은 없습니다. 거절한 뒤에는 빈자리에 다음 후보가 들도록 다시 찾습니다.

라이브러리의 배너는 `suggestion_banner.SuggestionBanner`가 맡습니다. 태그 편집에서 영상에 태그를 새로 붙이면 태그 번호를 적어 두고, 대화상자를 닫은 뒤의
라이브러리 갱신(`refreshed`)에서 한 번만 `AppCore.suggestion_offer`로 찾습니다. 여러 태그를 붙였으면 나중에 붙인 것부터 보고 처음으로 알릴 만한 하나만 보입니다.
보이는 배너도 라이브러리를 갱신할 때마다 다시 세고, 그 태그의 제안 창을 열면 거둡니다. 일괄 부착은 배너를 부르지 않습니다. 결과는 `LibraryData.suggestion`과 `librarySuggestionChanged`로 갑니다.
배너를 닫으면 그때의 예시를 `closed_suggestion_offers(tag_id, fingerprint)`에 남기고, 지금 예시가 모두 거기 있으면 다시 알리지 않습니다. 이 표도 `Tags`가 만들며 DB 버전은 올리지 않습니다.

`similar_videos`는 점수 기준을 넘은 영상을 모두(`matches`) 돌려주고 20편으로 자르는 것은 `SimilarVideos.candidates`입니다. 창의 "현재 폴더만"은 `candidates(그 폴더의 영상)`이라 다시 찾지 않고 바로 바뀌며,
전체에서 20편 밖이던 영상도 그 폴더 안에서는 나올 수 있습니다. 폴더는 `WebLibraryPage.current_folder`에서 읽습니다.

예시와 후보는 색인이 끝난(`done = 1`) 영상뿐이고, 제외 영상과 그 태그에서 제안 거절한 영상은 빠지며 파일 없음 영상은 남습니다. 예시가 `SIMILAR_MIN_EXAMPLES`(2)편보다
적으면 후보를 내지 않습니다. 후보의 점수는 가장 닮은 예시 두 편과의 코사인 평균이고, `SIMILAR_MIN_SCORE` 이상만
`SIMILAR_LIMIT`(20)편까지 냅니다.

`AppCore.attach_tag_to_videos`는 한 트랜잭션으로 태그를 붙이고 새로 붙은 영상 ID만 돌려줍니다. 한 편씩 붙이는 `add_video_tag`와 달리
자동 자막 규칙을 부르지 않습니다. 창(`web_dialogs_suggestions`)과 배너는 찾기를 `QThreadPool`에서 돌려(`suggestion_search`) 화면 스레드에서 장면 DB를 읽지 않습니다.
창을 닫거나 앱을 끄면 찾기를 취소하고, 앱은 라이브러리 DB를 닫기 전에 `MainWindow.wait_for_database_workers`에서 그 작업을 기다립니다.

### 장면 찾기

장면 찾기는 `SceneIndex.search(query)`가 뒤 작업자(`scene-search`)에 맡기고 `search_state()`로 읽습니다. 가장 새 검색어만
찾고, 더 새 요청이 온 검색어는 검색어 모델을 열거나 검색어를 추론하기 전에 그만두며 그 결과도 버립니다.
검색어 모델을 열기 직전의 모델 파일 확인이 끝난 뒤에도 교체됐는지(빈 검색어로 바뀐 것과 종료 포함) 다시 봅니다.
`refresh`는 그 호출 뒤에 라이브러리를 읽어 같은 검색어를 다시 찾게 합니다. 끝난 답이 있어도, 같은 검색어를 찾는 중이어도
그렇고(찾는 중인 것은 라이브러리를 이미 읽었을 수 있습니다), 아직 시작하지 않은 같은 검색어의 찾기에만 합칩니다. 그래서 장면의
제목과 파일 없음은 다시 찾는 시점의 라이브러리 상태에서 옵니다. `refresh` 없이 부르면 답이 지금 색인 버전과 지금 알려진 모델
준비 상태로 만든 것일 때 다시 찾지 않습니다. 모델 없이 낸 빈 답은 모델을 받았다고 알려지면 옛 답이 됩니다.
검색 화면은 탭이 보일 때마다 `refresh`로 요청합니다. 활성화와 재생 복귀·다시 보임의 갱신이 한 번의 보임에 함께 와도
`refresh` 요청은 한 번만 보내므로(`WebSearchPage.request_scenes`), 재생에서 돌아오거나 탭을 열 때 라이브러리를 한 번만 읽습니다.
보이는 동안에는 셸의 변경 번호가 오르거나 답이 실패로 끝난 뒤의 갱신이 다시 읽힙니다. 보이지 않는 동안에는 장면 때문에
라이브러리를 읽지 않습니다. 검색어 벡터와 영상별로 고른 장면을 기억해 장면이 바뀐 영상만 다시 읽으며,
읽은 벡터는 `SCENE_VECTOR_CACHE_LIMIT_BYTES`(256 MB) 안에서 가장 오래 안 쓴 것부터 내립니다. 결과는 영상당 최대 3개(20초 간격),
모두 합쳐 `SCENE_RESULT_LIMIT`(30)개이고 넘치면 `truncated`입니다. 검색 화면(`web_search_page`)은
`AppCore.request_scene_search`와 `scene_search_state`·`scene_index_status`만 부르며 화면 스레드에서 장면 DB·모델 파일·
검색어 모델을 건드리지 않습니다. 이 호출이 실패해도 그 까닭을 장면 줄에 적고 글자 결과는 그대로 보냅니다.
`select`·`play`는 순번이 아니라 결과 키(`SearchResult.key`)만 받고, 지금 목록에 없는 키만 거부합니다. 키는 영상·출처와
그 결과의 ID(자막 줄·태그·메모)나 이름(파일 이름)이며 장면은 시각입니다. 한국어 줄은 다듬어져 출처가 바뀌어도 키가 같습니다.
하이라이트·태그·외부 자막 줄의 ID는 SQLite가 다시 쓸 수 있는 정수라, `RunUniqueIds`(`run_unique_ids.py`)가 앱이 켜져 있는 동안 지운 번호를 새 행에
주지 않습니다. 그래서 목록이나 되돌리기가 기억한 ID가 나중에 만든 다른 행을 가리키지 않습니다.
같은 검색어의 새 답은 `in_shown_order`로 합칩니다. 보이던 결과는 자리를 지키고 내용만 새로워지며, 처음 보는 결과는 글자·장면
묶음 각각의 끝에 붙습니다. 가장 닮은 장면에서 밀려난 장면도 남으므로 장면은 30개를 넘을 수 있습니다. 같은 검색어를 다시 찾으면
더는 일치하지 않거나 라이브러리에서 빠진 글자 결과와 빠진 영상의 장면을 없앱니다. 500개 상한에서 밀려났을 뿐인 글자 결과는
`AppCore.still_found`로 가려 남깁니다. 새 검색어(`find`)는 목록과 선택을 처음부터 다시 만듭니다.

검색 미리보기는 메인 플레이어와 따로 만든 보조 `MpvPlayer`로 재생합니다([ADR-0013](../adr/0013-auxiliary-mpv-for-search-preview.md)).
`AppCore.search_preview(result)`가 보일 구간과 `H`로 저장할 구간을 `SearchPreview` 하나로 정하고(계산은 `search_preview.py`),
`PreviewPopup`(`web_search_preview.py`)이 엔진과 그 표면을 가집니다. 엔진은 첫 `Space`에 만들어 탭에 머무는 동안 다시 쓰고, 닫을 때는 파일만
내립니다. 검색 탭을 떠나거나 창을 숨기거나 끝낼 때 `release`가 `PlayerShutdown`에 넘겨 해제합니다. 파일을 내리지 못한 엔진도 그때 바로
넘기고 다시 쓰지 않습니다. mpv가 파일을 열지 못하면(`MpvPlayer.take_current_file_failure`) 미리보기를 닫고 상태 표시줄에 `미리보기 실패: `로 알립니다.
검색 탭이 보이지 않거나 창이 활성이 아닐 때 도착한 `preview`는 시작하지 않고 그 `run`의 닫힘만 알립니다. 위치 보고는 구간을 되풀이하는 데만 쓰고
`core.playback`에 넘기지 않으므로 시청 기록·이어볼 위치·재생 목록이 바뀌지 않습니다. 웹은 고른 행과 셸 안내 자리를 피한 곳을 정해
CSS 좌표로 보내고, Python이 배율을 곱해 셸 안으로 자릅니다. 웹이 미리보기마다 붙이는 번호(`run`)로 늦게 온 `previewClosed`를 새 미리보기와 가려 듣습니다.

`H`는 파일이 실제로 열린 뒤(첫 위치 보고)에만 저장합니다. 열리기 전에 누른 `H`는 기다렸다가, 열리면 저장하고 열지 못하면 미리보기 실패로
끝냅니다. 저장 직전에도 도착한 실패를 먼저 확인합니다. 열렸는지 모르는 채 닫히면 저장하지 않고 상태 표시줄에 그 까닭을 알립니다.

`AppCore.save_preview_highlight_unless_saved`는 재생 세션 없이 하이라이트를 저장하고, 비슷한 것이 있으면 `None`을 돌려줍니다. 중복 확인
(`highlights.already_saved`)과 저장은 한 트랜잭션입니다. 되돌릴 수 있는 시간은 셸의 `HighlightUndo`가 단조 시계로 재며 되돌리는 순간에도
확인합니다. 안내가 셸 상태(`ShellData.highlightUndo`)라 탭을 옮겨도 남습니다. `AppCore.delete_highlight_if_unchanged`는 저장한 뒤
바뀌었거나 태그가 붙은 하이라이트를 지우지 않고 `False`를 돌려줍니다. 이 확인과 삭제는 한 문장입니다.
저장과 되돌리기는 `WebShellHost.noteless_highlight_changed`로 다른 탭에 알립니다. 메모 없는 하이라이트는 검색에 나오지 않으므로 검색 목록은 다시 찾지 않습니다.

종료(`SceneIndex.shutdown`, 기한 `SCENE_SHUTDOWN_WAIT_SECONDS`)는 멈춤 신호를 듣지 않는 단계(파일 확인, 모델 로드, 추론,
다른 연결이 잠근 DB)에 걸린 작업자를 기한까지만 기다린 뒤 저장소를 닫습니다. 작업자는 모두 daemon 스레드이고, 닫힌 저장소는
다시 열리지 않아 늦게 깨어난 작업자의 읽기·쓰기는 `SceneStoreClosed`로 끝납니다.
기한은 `shutdown`에 들어서자마자 정하는 단조 시계의 절대 시각이고, 작업자를 기다리기 전에 저장소에 알립니다
(`SceneStore.close_by`). 모든 커밋은 시작하기 직전에 그 시각과 대조하므로, 작업자 기다리기나 경고 로그가 늦어져도 기한 뒤에는
어떤 쓰기도 새로 커밋을 시작하지 않습니다. 장면 DB의 연결은 SQLite 안에서 다른 연결의 잠금을 기다리지 않습니다(busy timeout 0).
잠겨 있으면(연결 열기, 쓰기를 시작하는 `BEGIN IMMEDIATE`, 읽기, COMMIT) `SCENE_LOCK_WAIT_SLICE_SECONDS`와 기한까지 남은 시간 중
짧은 쪽만 쉬었다가 기한을 다시 보고 다시 시도합니다. 그래서 잠금을 기다리던 COMMIT은 기한 뒤에 잠금이 풀려도 시작하지 않고
롤백합니다. 기한이 되면 트랜잭션 중인 연결의 실행 중인 문장을 끊습니다(`ThreadConnections.interrupt`). 기한 전에 시작해 저장
장치에 이미 넘긴 COMMIT만 끝날 수 있으며 그 결과는 온전한 묶음 하나입니다(`SceneStore.close`). 끝나지 않은 트랜잭션의 연결은
그 스레드가 트랜잭션을 끝낼 때 닫힙니다(`ThreadConnections.close(wait=False)`).
라이브러리로 나가는 콜백(`source`·`check`·`known`·`library`)은 닫은 뒤에는 부르지 않습니다. 그 안에 있던 작업자도
`database.entry_guard` 때문에 라이브러리 DB 연결을 새로 잡지 못하므로, `AppCore.close()` 뒤에 DB 파일이 다시 생기지 않습니다.
이 콜백들은 라이브러리 DB의 잠금을 `SCENE_LOCK_WAIT_SLICE_SECONDS`씩만 기다리고(연결을 여는 PRAGMA 포함) 끊길 때마다 닫혔는지 본 뒤
다시 부릅니다. 그래서 장면 작업자가 잠긴 라이브러리 DB를 읽는 중에도 `AppCore.close()`는 기한 안에 끝납니다.

점수 하한 `SCENE_MIN_SCORE`는 실제 모델로 아직 맞추지 않은 값입니다. `scripts/check_scene_model.py --model-directory <폴더>`가
합성 영상을 실제 모델로 색인하고 한국어·영어 검색어의 실제 점수를 이 값과 나란히 JSON으로 냅니다. 통과 여부는 공개 검색
결과의 1위가 기대한 구간인지로 정합니다. 재생은 장면 2초 앞에서 시작합니다.

## 외부 자막

인코딩 판정은 **BOM(UTF-8, UTF-16 LE/BE) → NUL 패턴으로 판별한 BOM 없는 UTF-16 →
UTF-8 → CP949 → EUC-KR** 순서이며, 엄격한 디코딩을 사용합니다. EUC-KR의 일반적인
문자는 CP949에도 포함되므로 이 경우 기록되는 인코딩 이름은 `cp949`입니다.
파일 끝 NUL은 인코딩 판별에서 제외하고, UTF-16 BOM 파일 끝에 추가된 홀수 NUL 바이트는 제거합니다.
확장자가 `.smi`여도 SYNC 태그가 없고 내용이 SRT이면 읽으며, ASS이면 지원하지 않는 형식임을 경고합니다.
SRT·VTT의 큐 설정과 태그는 검색 글자에서 빼고, SMI의 빈 싱크는 앞 큐의 끝 시각으로 씁니다.
SMI 싱크는 원래 시각순으로 안정 정렬하며 같은 시각끼리는 파일 순서를 유지한 뒤, 음수 시작 시각은 0초로 보정합니다.
SMI 마지막 큐의 끝은 영상 길이이며, 길이를 모르면 시작+5초를 씁니다.
다음 싱크는 같은 언어 클래스 기준이고, P 없이 쓴 대사는 기존 모든 클래스를 닫고 기본 클래스(`""`)로 읽습니다.
P도 대사도 없는 빈 싱크는 모든 클래스를 닫으며, 빈 P는 해당 클래스만 닫습니다.
잘못된 블록은 건너뛰고 개수를 경고에 남기며, 읽힌 줄이 하나도 없을 때 파일 실패로 처리합니다.

`AppCore.external_subtitles(video_id)`는 파일 경로·인코딩·경고와 언어별 자막 줄을 반환합니다.
경고가 없고 파일 크기·수정 시각이 같으면 다시 읽지 않으며, 경고가 있는 파일은 다음 검사에서 재시도합니다.
바뀐 파일을 다시 읽어도 언어·시각·글자가 같은 줄은 ID가 그대로입니다.
앱 업데이트로 자막 읽기 규칙이 바뀌면 다음 검사에서 외부 자막을 한 번 다시 읽습니다.
전체 검사에서 접근 가능한 범위를 갱신하고, 연결이 끊긴 드라이브는 다시 연결된 뒤 그 폴더만 다시 읽습니다.
접근하지 못한 영상·자막 경로도 따로 남겨 복구 후 다시 읽으며, 정상 파일은 반복해서 읽지 않습니다.
부분 검사만 했거나 전체 검사를 중단했으면 다음 전체 검사에서 갱신을 마칩니다.
바뀐 파일의 읽기 실패는 이전 검색 줄을 제거하고 경고로 남깁니다. 자막 파일 삭제도 검색에 반영합니다.
일부 블록만 실패한 파일은 읽힌 줄과 경고를 함께 보관하고, 서명이 같아도 다시 읽습니다.
파일별 저장·삭제를 커밋하므로 검사 중단 뒤 다음 검사에서 나머지 파일을 이어서 맞춥니다.
검색 결과의 출처는 `external`(외부 자막)이고 `video_id`, `start`, 선택적 `language`를 제공합니다.
원어·번역 자막, 검수·번역 대기열에는 영향을 주지 않습니다. 기존 DB 버전도 유지합니다.

상세 조회는 `external_subtitle_summaries(video_id)`로 자막 본문 없이 집계만 가져옵니다.

## 저장 공간 정리

`storage_cleanup.py`의 `StorageCleaner`가 재생성 가능한 **장면 색인**·썸네일·**미리보기 장면**의 집계와 수동 정리를 담당하며,
공개 코어 API는 `AppCore.storage_cleanup_summary()`(`StorageCleanupSummary`)와 `AppCore.clean_storage(categories)`(`StorageCleanupResult`)입니다.

- **상호 배타적 3분류(`StorageCleanupCategory`)**: `_classify_videos()`가 한 읽기 트랜잭션에서 `videos`와 `locations`를 조회해 영상을
  `EXCLUDED`(`excluded = 1`, 유사 중복 정리로 위치가 사라진 제외 영상 포함), `MISSING`(`excluded = 0`이고 위치 없음), `kept`(보존) 세 묶음으로 나눕니다.
  `ORPHAN`은 이 세 묶음 어디에도 연결되지 않은 장면 색인 지문, 앱 이름 규칙(`_APP_THUMBNAIL_PATTERN`, 임시 파일 제외)에 맞는 썸네일 파일,
  `PreviewCache.scan_entries()`의 64자리 16진수 `.preview.zip` 파일만 잡습니다. 심볼릭 링크·정션·하드 링크(`st_nlink > 1`)·임시 파일·사용자 파일은 제외하며,
  보존 영상(`kept`와 미선택 분류)이 함께 참조하는 썸네일·지문·미리보기 해시는 삭제 대상에서 뺍니다.
- **잠금 순서·배치 재분류와 작업 간 상호 배제**: `AppCore.clean_storage(categories)`는 `_enter_storage_cleanup()`으로 `AppCore._lock`(비차단 획득),
  `AppCore._ops_lock`(`_active_operation = "storage_cleanup"`, `_backup_active == 0` 확인), `SceneIndex.exclusive_cleanup()`을
  차례로 확보해 폴더 검사(`scan`), 중복 정리(`duplicate_cleanup`), 장면 색인(`SceneIndex.exclusive_cleanup()`이 진행 중·대기열을 거부하고 종료 직전 `prune()`과는 `_pruning` 카운트로 대기·배제하며 정리 중 `request()`도 거부),
  백업(`_backup_operation()`의 `_backup_active`)과 상호 배제합니다.
  `Library.location_lock()`은 정리 전체가 아니라 짧은 재분류·삭제 구간에만 쥐어, 정리 중에도 화면 스레드의 라이브러리 동작(`restore_video`, `exclude_video`, `rename_video`, `add_watched_folder`, `remove_watched_folder`, `set_minimum_duration`)이 `VACUUM`·체크포인트·백필 캡처·대량 파일 삭제를 기다리며 멈추지 않습니다.
  - **장면 색인**: `Library.location_lock()` 밖에서 `SceneIndex.storage_fingerprints()`로 저장된 지문 목록만 읽어(`scene_vectors`를 훑지 않음) 후보를 추린 뒤, 정리 연결의 `PRAGMA wal_autocheckpoint`를 일시적으로 끄고(`SceneIndex.defer_storage_autocheckpoint()`, 오류·종료 포함 모든 경로에서 복원) `SCENE_BATCH_SIZE`(1)편씩 묶음마다 한 `Library.location_lock()` 안에서 `WHERE v.fingerprint IN (...)`으로 해당 묶음 행만 다시 분류하고 `SceneIndex.forget_fingerprints()`로 지웁니다. 묶음 사이에서는 마지막으로 쉰 뒤 `_BATCH_TIME_BUDGET_SECONDS`(30ms)가 지났을 때만 짧게 쉬어(`_BATCH_YIELD_SECONDS`) 대기 중인 화면 스레드에 기회를 넘기며, 삭제가 끝난 뒤 `Library.location_lock()` 밖에서 `SceneIndex.compact_storage()`(`VACUUM`·`PRAGMA wal_checkpoint(TRUNCATE)`)를 실행합니다. 일부 묶음을 지운 뒤 장면 색인 저장소 오류가 나면 그때까지 지운 건수를 유지한 채 압축을 시도합니다. 장면 색인 저장소 오류 처리(`sqlite3.Error`, `OSError`)는 장면 색인 호출에만 적용해 라이브러리 DB 오류가 장면 색인 손상으로 가려지지 않게 합니다.
  - **썸네일**: 썸네일 정리 단계가 시작될 때 `ThumbnailBackfill.lock`을 먼저 확보한 뒤 `pinned_directory.PinnedDirectory`로 `thumbnails/` 핸들을 고정(Windows는 `FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES | SYNCHRONIZE`, `FILE_SHARE_DELETE` 미허용, 재파싱 지점 검증; POSIX는 `O_RDONLY | O_DIRECTORY | O_NOFOLLOW`)하고 스캔부터 모든 묶음 삭제가 끝날 때까지 유지합니다. `Library.location_lock()` 안에서 전체를 한 번 분류해 키별 영상 ID 색인(`_KeyVideoIndex`, 제외·위치 상태는 저장하지 않음)과 초기 후보를 만들고, `THUMBNAIL_BATCH_SIZE`(16)개 또는 `_BATCH_TIME_BUDGET_SECONDS`(30ms) 한도의 묶음마다 한 `Library.location_lock()` 안에서 새 행(`v.id > 마지막 id`) 반영과 묶음 키에 걸린 영상 ID 기본 키 재조회만으로 다시 분류한 뒤 고정한 폴더 핸들 기준 상대 열기·검증·삭제(`PinnedDirectory.open_file()` → `PinnedFile.delete()`)와 `finally`의 `videos.thumbnail` 비우기까지 함께 수행합니다(`ThumbnailBackfill`은 `Library.location_lock()`을 잡지 않으므로 교착이 없습니다). 묶음 사이에서는 짧은 양보로 대기 중인 화면 스레드에 기회를 넘겨, 정리 도중 제외 해제·재연결·새 파일 등록이 일어나도 분류와 삭제 사이에 끼어들지 않고 다음 묶음에서 즉시 보호됩니다. 각 폴더(`thumbnails/`, `previews/`)는 그 정리 단계가 시작될 때 고정하므로 그 폴더를 고정한 뒤의 교체(이름 변경·제자리 junction·상위 junction 교체)를 막으며, 고정할 때 이미 상위 경로가 다른 곳을 가리키고 있으면 막지 못합니다. Windows에서는 `AppCore`가 DB 경로를 `resolve()`하고 열린 DB 파일이 상위 폴더의 이름 변경을 막아 앞 단계의 상위 교체도 막히지만, POSIX에서는 앞 단계 동안 상위 폴더가 바뀌는 틈이 남습니다. 다만 Windows에서 단일 파일 삭제 호출 자체의 지연이나 대규모 디스크 I/O 경합은 묶음 크기로 막을 수 없는 OS·장치 한계입니다.
  - **미리보기 장면**: 미리보기 정리 단계가 시작될 때 `SeekPreviews.cleanup_session()`이 스캔 전에 `PinnedDirectory`로 `previews/` 핸들을 고정하고 끝까지 유지합니다. `SeekPreviews.scan_entries()`로 디스크 후보를 수집하고 `Library.location_lock()` 안에서 전체를 한 번 분류해 `_KeyVideoIndex`와 초기 후보를 만든 뒤, `PREVIEW_BATCH_SIZE`(16)개 묶음마다 한 `Library.location_lock()` 안에서 새 행(`v.id > 마지막 id`) 반영과 묶음 ID 기본 키 재조회만으로 다시 분류하고 `SeekPreviews.clean_preview_hashes()`로 고정 핸들 기준 상대 삭제를 함께 수행합니다.
  `AppCore.storage_cleanup_blocker()`는 디스크를 읽지 않고 메모리 상태만 확인하며, `web_storage.py`의 `StorageControls`는 설정 1초 갱신에서 디스크를 다시 훑지 않고 `sync_lock_reason()`으로 잠금 이유 변경만 알립니다.
  `SettingsPage`는 `shell.shellChanged`로 탭 복귀를 감지해 `저장 공간` 분류가 열린 채 설정 탭으로 돌아오면 체크박스 선택과 마지막 정리 결과를 유지한 채 자동으로 다시 집계합니다.
  정리 중 완전 종료는 `TrayControls.quit_blocker()`가 막고, 종료 시 `MainWindow.wait_for_database_workers()`가 작업자 종료를 기다립니다.
- **장면 색인 용량 추정·회수와 손상 복원력 (`scene_index.py`)**: `scene_index.sqlite`가 없으면 파일을 새로 만들지 않고 빈 결과를 돌려줍니다.
  `SceneStore.fingerprint_sizes()`는 `PRAGMA page_size`, `page_count`, `freelist_count`로 사용 중 페이지 바이트(`used_bytes`)를 구해 실제 디스크 크기(`scene_index.sqlite` + `-wal`) 이하로 상한을 두고, 단일 SQL 집계로 지문별 페이지 가중치를 계산해 BLOB을 메모리에 올리지 않고 비례 배분합니다.
  `_state` 조건 변수로 `_active_reads`·`_active_writes`·`_compacting`·`_checkpointing`을 관리하며, `forget()`이 대상 행을 한 쓰기 트랜잭션에서 지우고 캐시를 무효화(`_invalidate`)한 뒤 `compact()`가 트랜잭션 밖(`_run_autocommit`)에서 `VACUUM`을 실행합니다. `VACUUM` 중(`_compacting = True`, `_checkpointing = False`)에는 다른 쓰기만 대기시키고 동시 WAL 읽기(`_db(write=False)`)는 막지 않습니다.
  이어 짧은 체크포인트 구간(`_checkpointing = True`, 최대 1초와 `_deadline.remaining()` 중 짧은 쪽까지 진행 중인 읽기 종료 대기)에 `PRAGMA wal_checkpoint(TRUNCATE)`를 실행하고, 반환값의 첫 열(`busy`)이 0이 아니면 다른 연결의 읽기로 WAL이 완전히 비워지지 않았음을 한국어 `compaction_warning`에 담습니다. 모든 대기·문장 실행은 `_CloseDeadline`을 따라 종료 기한 안에 중단됩니다(`SceneStoreClosed`).
  `SceneIndex.forget_fingerprints()`는 삭제 건수가 있으면 `_version`을 올리고 `_scored`에서 해당 지문을 제거합니다.
  집계와 정리에서 `SceneStoreClosed`는 그대로 전파하되, 장면 색인 저장소 손상·접근 오류(`sqlite3.Error`, `OSError`)는 손상된 파일을 지우거나 다시 만들지 않은 채 한국어 경고(`StorageCleanupSummary.scene_index_warning` / `StorageCleanupResult.compaction_warning`)로 담고 썸네일과 미리보기 장면의 집계·정리를 계속합니다. `StorageControls.clean()` 작업자는 `clean_storage()`가 `_STORAGE_ERRORS`(`ValueError`, `OSError`, `sqlite3.Error`, `RuntimeError`)로 끝나면 다시 집계하고 `library.refresh(preserve_selection=True)`를 실행해 그때까지 지운 결과를 화면에 반영하며, 그 밖의 예상하지 못한 예외는 traceback을 남기고 집계는 건너뛰지만 `library.refresh(preserve_selection=True)`, 오류 안내, `busy` 해제는 수행합니다.
- **썸네일 비우기 및 자동 재생성**: `_clean_thumbnails()`는 `ThumbnailBackfill.lock`과 고정된 `PinnedDirectory` 핸들, 묶음별 `Library.location_lock()` 안에서 파일별 핸들 속성(재파싱 지점·폴더 아님, 링크 수 1)을 다시 확인한 뒤 상대 삭제하고,
  삭제했거나 이미 디스크에 없는 행은 `finally`에서 `UPDATE videos SET thumbnail = '' WHERE id = ? AND thumbnail = ?`로 비웁니다. 폴더를 고정할 수 없는 기타 `OSError`는 행을 비우지 않고 `failed=1`로 돌려줍니다.
  빈 문자열은 `library.thumbnail_path()`가 `None`으로 해석해 라이브러리·중복 정리·비슷한 영상 제안·백업·`web_library_data.thumbnail_url()`·`web_thumbnail.ThumbnailHandler`·`ThumbnailBackfill._step` 전반에서 빈 썸네일로 안전하게 처리합니다.
  `AppCore.restore_video()`(제외 해제), 파일 다시 연결, 다시 검사 경로가 `ThumbnailBackfill.retry_unavailable()`로 `thumbnail.cursor`를 초기화해 빈 썸네일을 백그라운드에서 다시 만듭니다.
  정리 완료 뒤 `StorageControls`는 `library.refresh(preserve_selection=True)`를 호출해 카드와 다른 탭에 즉시 반영합니다.
- **`SeekPreviews.clean_preview_hashes()` (`seek_preview.py`)**: `cleanup_session()`으로 `previews/`를 `PinnedDirectory`에 고정한 채 `PreviewCache.scan_entries()`로 64자리 16진수 `.preview.zip` 파일과 링크 여부를 확인하며, 폴더가 링크이면 전체를 건너뜁니다(`cleanup_session()` 밖에서 단독 호출하면 그 호출 동안만 스스로 고정합니다).
  파일마다 `_replace` → `_latest`와 같은 잠금 순서(`self._cache._lock(target)` → `self._lock`)를 써 교착을 막고, 저장분 잠금 안에서 파일을 열기 전에 `self._lock`으로 현재 재생 여부(`self._current`의 지문이 계산 중(`None`)이거나 해시가 일치하면 열지 않고 건너뜀)를 먼저 확인한 뒤 고정 핸들 기준 `open_file()`로 일반 파일·링크 수 1 여부를 검증하고 `self._lock` 안에서 재생 여부를 다시 확인합니다.
  삭제 직전 `self._lock` 안에서 `self._generation_by_preview_hash[preview_hash]` 세대 번호를 올려, 종료 직전인 작업자가 `finally: self._save(...)`에서 `_latest()` 거짓을 보고 지운 캐시 파일을 되살리지 못하게 막은 뒤 `PinnedFile.delete()`로 삭제합니다.

# 검색 미리보기에 메인 플레이어와 분리된 보조 mpv 인스턴스를 쓴다

검색 결과 목록에서 `Space`를 누르는 동안 5초 구간을 소리·자막과 함께 미리 볼 때, 기존 메인 `MpvPlayer`나 웹 `<video>`를 재사용하지 않고 검색 화면 위에 지연 생성되는 별도 보조 `MpvPlayer` 팝업을 사용한다. 메인 `MpvPlayer`는 `PlaybackHub`와 단일 재생 화면에 묶여 있어 전환 시 목록 문맥과 기존 재생 세션이 끊기고, 웹 `<video>`는 [ADR-0004](0004-web-ui-layer-with-shadcn-inside-qt.md)에서 정리한 대로 HEVC·AC3·DTS 로컬 영상을 재생하지 못하기 때문이다.

## Considered Options

- **메인 `MpvPlayer` 전환 후 복귀**: 추가 디코더 부담은 없지만 기존 재생 세션이 닫히고 검색 목록을 보며 빠르게 여러 후보를 훑는 흐름이 끊긴다.
- **웹 `<video>` 또는 정적 프레임 연속 표시**: 로컬 코덱 호환성(HEVC/AC3/DTS) 또는 음성 확인 요구를 충족하지 못한다.

## Consequences

- 시청 기록(`viewings`)과 이어볼 위치(`resume_point`)가 검색 미리보기로 오염되지 않는다.
- 검색 미리보기 시작 시 기존 메인 재생이 돌고 있으면 일시정지해 오디오 겹침을 막고, 보조 `MpvPlayer`는 첫 `Space` 때 생성해 검색 탭 이탈·앱 종료 시 즉시 해제해 평소 메모리와 GPU 디코더 점유를 0으로 유지한다.
- 미리보기 팝업에서 보조 mpv가 그리는 네이티브 표면은 [ADR-0004](0004-web-ui-layer-with-shadcn-inside-qt.md)가 Qt에 남긴 "mpv 재생" 예외에 든다. 팝업의 나머지 화면(테두리, 안내)은 웹이 그린다.

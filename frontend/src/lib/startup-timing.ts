// 앱을 켠 뒤 라이브러리 첫 목록을 그린 시각을 남긴다(#493). 이름은 src/my_video_manager/startup_timing.py의
// FIRST_LIST_MARK와 같아야 한다. 앱은 첫 화면 준비 알림 뒤 이 표시를 읽어 시작 단계 시간을 로그에 남긴다.
// 첫 데이터를 DOM에 반영한 effect 뒤 두 프레임을 기다려, 목록이 그려진 프레임 뒤의 시각을 잡는다(최대 두 프레임 늦음).
export const FIRST_LIST_MARK = "mvm-library-first-list"

export function markFirstList() {
  const marked = () => performance.getEntriesByName(FIRST_LIST_MARK).length > 0
  if (marked()) return
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (!marked()) performance.mark(FIRST_LIST_MARK)
  }))
}

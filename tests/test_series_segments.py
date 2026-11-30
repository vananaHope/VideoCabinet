"""시리즈 구간(#443): 한 화에서 정한 오프닝·엔딩 구간을 시리즈 전체에 적용하고, 화마다 직접 정함·이 화에는 없음·
시리즈 따르기로 되돌리기를 고른다. 주 이음새는 AppCore다(선례: 시리즈 화면 자막 영역 테스트)."""
from datetime import datetime, timezone

import pytest

from legacy_schema import replace_with_frozen
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.library import LIBRARY_DB_VERSION
from my_video_manager.segments import SegmentKind, SegmentOrigin, SeriesSegmentImpact, SeriesSegmentsChanged
from test_backup import apply

OPENING, ENDING = SegmentKind.OPENING, SegmentKind.ENDING
DIRECT, SERIES, ABSENT = SegmentOrigin.DIRECT, SegmentOrigin.SERIES, SegmentOrigin.ABSENT
# 3화만 40초 길다. 엔딩은 영상 끝에서 센 초라 길이가 다른 화에도 같은 자리를 가리킨다.
DURATIONS = {"드라마 03화": 1440}


class Media:
    def read(self, path):
        return MediaInfo(DURATIONS.get(path.stem, 1400), "matroska")

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


@pytest.fixture
def series(tmp_path):
    """드라마 1~3화(시리즈)와 시리즈 밖 영상 하나."""
    database = tmp_path / "data/library.sqlite3"

    def open_core():
        return AppCore(media=Media(), clock=lambda: datetime(2026, 11, 30, tzinfo=timezone.utc), database=database)

    core = open_core()
    folder = tmp_path / "videos"
    folder.mkdir()
    for title in ("드라마 01화", "드라마 02화", "드라마 03화", "따로"):
        (folder / f"{title}.mkv").write_bytes(title.encode())
    core.add_watched_folder(folder)
    core.scan()
    ids = {video.title: video.id for video in core.videos()}
    episodes = tuple(ids[f"드라마 0{n}화"] for n in (1, 2, 3))
    assert core.series_for_video(episodes[0]).video_ids == episodes
    return core, open_core, folder, episodes, ids["따로"]


def applied(core, video_id):
    return [(s.kind, s.start, s.end, s.origin) for s in core.segments(video_id)]


def origins(core, video_id):
    return [(state.kind, state.origin) for state in core.segment_states(video_id)]


def apply_series(core, video_id, opening=None, ending=None, **kwargs):
    core.apply_series_segments(video_id, {OPENING: opening, ENDING: ending}, **kwargs)


def test_series_segments_apply_to_every_following_episode_and_follow_the_episode_length(series):
    core, _, _, (first, second, third), other = series
    core.set_segment(first, OPENING, 60, 150)  # 1화에서 먼저 직접 정했다.
    assert core.series_segment_impact(first, {OPENING: (60, 150), ENDING: (1310, 1400)}) == SeriesSegmentImpact(2, False)
    apply_series(core, first, (60, 150), (1310, 1400))
    for video in (first, second):
        assert applied(core, video) == [(OPENING, 60, 150, SERIES), (ENDING, 1310, 1400, SERIES)]
    assert applied(core, third) == [(OPENING, 60, 150, SERIES), (ENDING, 1350, 1440, SERIES)]
    assert core.segments(other) == ()
    # 재생 중인 화에도 바로 쓰인다.
    core.switch_to(second, start=0)
    core.playback.report(70)
    assert core.segment_skip().kind == OPENING


def test_editing_one_episode_makes_it_direct_and_keeps_it_through_series_changes(series):
    core, _, _, (first, second, third), _ = series
    apply_series(core, first, (60, 150))
    core.set_segment(second, OPENING, 30, 100)
    assert origins(core, second) == [(OPENING, DIRECT), (ENDING, None)]
    impact = core.series_segment_impact(first, {OPENING: (50, 140), ENDING: None})
    assert impact == SeriesSegmentImpact(1, True)  # 직접 정한 2화는 세지 않는다.
    apply_series(core, first, (50, 140), expected_impact=impact)
    assert applied(core, second) == [(OPENING, 30, 100, DIRECT)]
    assert applied(core, third) == [(OPENING, 50, 140, SERIES)]


def test_absent_episode_has_no_button_and_reverting_follows_the_series_again(series):
    core, _, _, (first, second, _), other = series
    apply_series(core, first, (60, 150), (1310, 1400))
    core.mark_segment_absent(second, OPENING)
    assert applied(core, second) == [(ENDING, 1310, 1400, SERIES)]
    assert origins(core, second) == [(OPENING, ABSENT), (ENDING, SERIES)]
    core.switch_to(second, start=0)
    core.playback.report(70)
    assert core.segment_skip() is None
    core.clear_segment(second, OPENING)  # 시리즈 따르기로 되돌리기
    assert origins(core, second) == [(OPENING, SERIES), (ENDING, SERIES)]
    assert core.segment_skip().kind == OPENING
    core.set_segment(second, ENDING, 1300, 1390)
    core.clear_segment(second, ENDING)
    assert applied(core, second)[1] == (ENDING, 1310, 1400, SERIES)
    # 시리즈 밖 영상에는 이 화에는 없음과 시리즈 구간이 없다.
    with pytest.raises(ValueError, match="시리즈"):
        core.mark_segment_absent(other, OPENING)
    with pytest.raises(ValueError, match="시리즈"):
        core.series_segment_impact(other, {OPENING: (60, 150)})
    with pytest.raises(ValueError, match="시리즈"):
        apply_series(core, other, (60, 150))
    assert origins(core, other) == [(OPENING, None), (ENDING, None)]


def test_removing_a_series_segment_keeps_directly_set_episodes(series):
    core, _, _, (first, second, third), _ = series
    apply_series(core, first, (60, 150), (1310, 1400))
    core.set_segment(third, OPENING, 20, 80)
    core.mark_segment_absent(second, ENDING)
    impact = core.series_segment_impact(first, {OPENING: None, ENDING: (1310, 1400)})
    assert impact == SeriesSegmentImpact(1, True)
    assert impact.changes == ((OPENING, "delete"),)
    apply_series(core, first, None, (1310, 1400), expected_impact=impact)
    assert applied(core, first) == [(ENDING, 1310, 1400, SERIES)]
    assert applied(core, second) == []
    assert applied(core, third) == [(OPENING, 20, 80, DIRECT), (ENDING, 1350, 1440, SERIES)]


def test_series_change_seen_by_an_outdated_confirmation_changes_nothing(series):
    core, _, _, (first, second, third), _ = series
    apply_series(core, first, (60, 150))
    seen = core.series_segment_impact(first, {OPENING: (50, 140), ENDING: None})
    assert seen.other_videos == 2
    core.set_segment(third, OPENING, 20, 80)  # 확인 창을 보는 사이 3화를 직접 정했다.
    with pytest.raises(SeriesSegmentsChanged) as raised:
        apply_series(core, first, (50, 140), expected_impact=seen)
    assert raised.value.impact == SeriesSegmentImpact(1, True)
    assert applied(core, second) == [(OPENING, 60, 150, SERIES)]


def test_invalid_series_segment_is_refused_and_changes_nothing(series):
    core, _, _, (first, second, _), _ = series
    apply_series(core, first, (60, 150))
    with pytest.raises(ValueError, match="끝은 시작보다"):
        apply_series(core, first, (150, 60))
    with pytest.raises(ValueError, match="영상 길이"):
        core.series_segment_impact(first, {ENDING: (1300, 1500)})
    assert applied(core, second) == [(OPENING, 60, 150, SERIES)]


def test_episode_joining_later_follows_and_leaving_episode_keeps_what_it_followed(series):
    core, _, _, (first, second, third), other = series
    apply_series(core, first, (60, 150), (1310, 1400))
    core.mark_segment_absent(third, ENDING)
    current = core.series_for_video(first)
    core.update_series(current.id, name=current.name, video_ids=(first, second, other))
    assert applied(core, other) == [(OPENING, 60, 150, SERIES), (ENDING, 1310, 1400, SERIES)]
    # 빠진 3화는 받던 오프닝을 직접 정함으로 남기고, 이전 시리즈의 이 화에는 없음은 지운다.
    assert origins(core, third) == [(OPENING, DIRECT), (ENDING, None)]
    assert applied(core, third) == [(OPENING, 60, 150, DIRECT)]
    apply_series(core, first, (10, 20), (1310, 1400))
    assert applied(core, third) == [(OPENING, 60, 150, DIRECT)]


def test_series_removed_by_regrouping_leaves_its_episodes_directly_set(series):
    core, _, folder, episodes, _ = series
    apply_series(core, episodes[0], (60, 150))
    core.set_segment(episodes[1], OPENING, 30, 100)
    for number in (1, 2, 3):
        (folder / f"드라마 0{number}화.mkv").rename(folder / f"장면 {chr(64 + number)}.mkv")
    core.scan()
    assert core.series_for_video(episodes[0]) is None
    assert [applied(core, video) for video in episodes] == [
        [(OPENING, 60, 150, DIRECT)], [(OPENING, 30, 100, DIRECT)], [(OPENING, 60, 150, DIRECT)]]


def test_excluded_episode_keeps_no_segment_when_the_series_segment_is_first_set(series):
    core, _, _, (first, second, third), _ = series
    core.exclude_video(third)
    assert core.series_segment_impact(first, {OPENING: (60, 150)}) == SeriesSegmentImpact(1, False)
    apply_series(core, first, (60, 150))
    core.restore_video(third)
    assert applied(core, third) == [] and origins(core, third)[0] == (OPENING, ABSENT)
    assert applied(core, second) == [(OPENING, 60, 150, SERIES)]


def test_excluded_episode_keeps_the_segment_it_followed_when_the_series_changes(series):
    core, _, _, (first, second, third), _ = series
    apply_series(core, first, (60, 150))
    core.exclude_video(third)
    impact = core.series_segment_impact(first, {OPENING: (50, 140)})
    assert impact == SeriesSegmentImpact(1, True)  # 제외 영상은 세지 않는다.
    apply_series(core, first, (50, 140), expected_impact=impact)
    core.restore_video(third)
    assert applied(core, third) == [(OPENING, 60, 150, DIRECT)]
    assert applied(core, second) == [(OPENING, 50, 140, SERIES)]


def test_series_segments_survive_backup_restore(series, tmp_path):
    core, open_core, _, (first, second, third), _ = series
    apply_series(core, first, (60, 150))
    core.set_segment(second, OPENING, 30, 100)
    core.mark_segment_absent(third, OPENING)
    archive = core.create_backup(tmp_path / "series-segments.zip")
    apply_series(core, first)
    core.clear_segment(second, OPENING)
    core.clear_segment(third, OPENING)
    reopened = open_core()
    reopened.request_backup_restore(archive.path)
    assert apply(reopened.database).status == "applied"
    restored = open_core()
    assert [origins(restored, video)[0] for video in (first, second, third)] == [
        (OPENING, SERIES), (OPENING, DIRECT), (OPENING, ABSENT)]
    assert applied(restored, first) == [(OPENING, 60, 150, SERIES)]


def test_v14_library_migrates_keeping_episode_segments_as_direct(series):
    core, open_core, _, (first, second, third), _ = series
    core.set_segment(first, OPENING, 60, 150)
    replace_with_frozen(core.database, 14)
    upgraded = open_core()
    assert upgraded.inspect_backup(upgraded.automatic_backups()[0]).db_version == 14
    assert upgraded.create_backup(core.database.parent / "now.zip").metadata.db_version == LIBRARY_DB_VERSION
    assert applied(upgraded, first) == [(OPENING, 60, 150, DIRECT)]
    apply_series(upgraded, second, (10, 20))
    assert applied(upgraded, first) == [(OPENING, 60, 150, DIRECT)]
    assert applied(upgraded, third) == [(OPENING, 10, 20, SERIES)]

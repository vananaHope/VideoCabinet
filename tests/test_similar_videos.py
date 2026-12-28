import math
import sqlite3

import numpy as np
import pytest

from my_video_manager.core import AppCore
from my_video_manager.similar_videos import SIMILAR_LIMIT, SIMILAR_MIN_SCORE
from test_library import NOW, Media, video_file
from test_subtitles import FakeTranscriber

DIMENSION = 8


def toward(score: float, axis: int = 1):
    """첫 축과의 코사인이 score인 단위 벡터."""
    vector = np.zeros(DIMENSION, dtype=np.float32)
    vector[0], vector[axis] = score, math.sqrt(max(0.0, 1 - score * score))
    return vector


def axis(index: int):
    return toward(1.0) if index == 0 else np.eye(DIMENSION, dtype=np.float32)[index]


def open_core(tmp_path):
    return AppCore(media=Media(), clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3',
                   transcriber=FakeTranscriber())


def add_videos(core, tmp_path, count):
    for number in range(count):
        core.add_file(video_file(tmp_path / 'videos', f'{number:02}.mkv', f'video {number}'.encode()))
    return sorted(core.videos(), key=lambda video: video.title)


def index(core, video, scenes, *, finish=True):
    """장면 벡터를 저장하고 끝까지 색인했다고 적는다. finish가 거짓이면 색인 도중으로 둔다."""
    store = core._scenes.store()
    store.append(video.fingerprint, [2.0 * number for number in range(len(scenes))], scenes, 2.0 * len(scenes))
    if finish:
        assert store.finish(video.fingerprint, 2.0 * len(scenes))


def scene_database(tmp_path):
    return tmp_path / 'data/scene_index.sqlite'


def summary_rows(tmp_path):
    with sqlite3.connect(scene_database(tmp_path)) as db:
        return dict(db.execute('SELECT fingerprint, version FROM scene_summaries'))


def ids(result):
    return [candidate.video_id for candidate in result.candidates()]


@pytest.fixture
def core(tmp_path):
    core = open_core(tmp_path)
    yield core
    core.close()


def test_needs_two_finished_examples_before_suggesting(core, tmp_path):
    first, second, candidate = add_videos(core, tmp_path, 3)
    tag = core.create_tag('바다')
    for video in (first, second):
        core.add_video_tag(video.id, tag.name)
    index(core, first, [axis(0)] * 4)
    index(core, second, [axis(0)] * 4, finish=False)
    index(core, candidate, [axis(0)] * 4)
    result = core.similar_videos(tag.id)
    assert (result.tag_id, len(result.examples), result.indexed, result.candidates()) == (tag.id, 1, 2, ())
    core._scenes.store().finish(second.fingerprint, 8.0)
    result = core.similar_videos(tag.id)
    assert (len(result.examples), result.indexed, ids(result)) == (2, 3, [candidate.id])
    suggested, = result.candidates()
    assert (suggested.title, suggested.duration, suggested.thumbnail, suggested.missing) == (
        candidate.title, candidate.duration, candidate.thumbnail, False)
    assert suggested.score == pytest.approx(1.0)


def test_unknown_tag_is_an_error(core):
    with pytest.raises(ValueError):
        core.similar_videos(999)
    with pytest.raises(ValueError):
        core.attach_tag_to_videos(999, [])


def test_keeps_the_best_twenty_above_the_cutoff_in_score_order(core, tmp_path):
    videos = add_videos(core, tmp_path, 2 + SIMILAR_LIMIT + 4)
    examples, candidates = videos[:2], videos[2:]
    tag = core.create_tag('바다')
    for video in examples:
        core.add_video_tag(video.id, tag.name)
        index(core, video, [axis(0)] * 3)
    # 앞에서 셋째·넷째는 같은 점수이고, 마지막 둘은 컷오프 바로 아래와 바로 위다.
    scores = [0.985 if number in (2, 3) else 0.99 - number * 0.003 for number in range(len(candidates) - 2)]
    scores = dict(zip((video.id for video in candidates), scores + [SIMILAR_MIN_SCORE - 0.01, SIMILAR_MIN_SCORE + 0.001]))
    for video in candidates:
        index(core, video, [toward(scores[video.id])] * 3)
    below = candidates[-2]
    result = core.similar_videos(tag.id)
    expected = sorted((video_id for video_id, score in scores.items() if score >= SIMILAR_MIN_SCORE),
                      key=lambda video_id: (-round(scores[video_id], 6), video_id))[:SIMILAR_LIMIT]
    assert ids(result) == expected and len(expected) == SIMILAR_LIMIT
    assert below.id not in ids(result)
    assert [candidate.score for candidate in result.candidates()] == pytest.approx(
        [scores[video_id] for video_id in expected], abs=1e-3)
    tied = [candidates[2].id, candidates[3].id]
    assert ids(result)[2:4] == sorted(tied)
    assert result.indexed == len(videos)


def test_score_is_the_mean_of_the_two_closest_examples(core, tmp_path):
    *examples, close, far = add_videos(core, tmp_path, 5)
    tag = core.create_tag('바다')
    for video, scene in zip(examples, (axis(0), axis(0), axis(2))):
        core.add_video_tag(video.id, tag.name)
        index(core, video, [scene] * 4)
    # 예시 둘과 같고 하나와 다르면 1점이다. 세 예시 평균이었다면 컷오프 아래다.
    index(core, close, [axis(0)] * 4)
    # 절반만 예시와 같으면 평균 벡터의 코사인이 약 0.71이라 컷오프 아래다.
    index(core, far, [axis(0)] * 4 + [axis(3)] * 4)
    result = core.similar_videos(tag.id)
    assert ids(result) == [close.id]
    assert result.candidates()[0].score == pytest.approx(1.0)


def test_partial_unindexed_and_excluded_videos_are_left_out_but_missing_files_stay(core, tmp_path):
    first, second, excluded_example, partial, unindexed, excluded, missing = add_videos(core, tmp_path, 7)
    tag = core.create_tag('바다')
    for video in (first, second, excluded_example):
        core.add_video_tag(video.id, tag.name)
    for video in (first, second, excluded_example, excluded, missing):
        index(core, video, [axis(0)] * 4)
    index(core, partial, [axis(0)] * 4, finish=False)
    core.exclude_video(excluded_example.id)
    core.exclude_video(excluded.id)
    missing.locations[0].path.unlink()
    core.scan()
    reports = []
    result = core.similar_videos(tag.id, progress=lambda *report: reports.append(report))
    assert (len(result.examples), result.indexed, ids(result)) == (2, 3, [missing.id])
    assert reports == []
    assert result.candidates()[0].missing


def test_finishing_an_index_saves_the_summary_and_forgetting_scenes_removes_it(core, tmp_path):
    first, second, third = add_videos(core, tmp_path, 3)
    for video in (first, second, third):
        index(core, video, [axis(0)] * 4)
    assert summary_rows(tmp_path) == {video.fingerprint: 1 for video in (first, second, third)}
    tag = core.create_tag('바다')
    for video in (first, second):
        core.add_video_tag(video.id, tag.name)
    reports = []
    assert ids(core.similar_videos(tag.id, progress=lambda *report: reports.append(report))) == [third.id]
    assert reports == []
    core._scenes.store().forget([third.fingerprint])
    assert third.fingerprint not in summary_rows(tmp_path)
    core._scenes.store().append(second.fingerprint, [100.0], [axis(1)], 102.0)
    assert set(summary_rows(tmp_path)) == {first.fingerprint}


@pytest.mark.parametrize('damage', [
    # 요약 표가 생기기 전 스키마로 만든 파일
    'DROP TABLE scene_summaries',
    'UPDATE scene_summaries SET version = version + 1',
])
def test_summaries_missing_from_an_older_database_are_made_once(tmp_path, damage):
    core = open_core(tmp_path)
    videos = add_videos(core, tmp_path, 4)
    tag = core.create_tag('바다')
    for video in videos[:2]:
        core.add_video_tag(video.id, tag.name)
    scenes = [[axis(0)] * 4, [axis(0)] * 4, [toward(0.95)] * 4, [axis(5)] * 4]
    for video, vectors in zip(videos, scenes):
        index(core, video, vectors)
    expected = core.similar_videos(tag.id)
    core.close()
    with sqlite3.connect(scene_database(tmp_path)) as db:
        db.execute(damage)
    core = open_core(tmp_path)
    try:
        reports = []
        assert core.similar_videos(tag.id, progress=lambda *report: reports.append(report)) == expected
        assert reports == [(0, 4), (1, 4), (2, 4), (3, 4), (4, 4)]
        assert summary_rows(tmp_path) == {video.fingerprint: 1 for video in videos}
        reports.clear()
        assert core.similar_videos(tag.id, progress=lambda *report: reports.append(report)) == expected
        assert reports == []
    finally:
        core.close()


def test_a_backfill_cancelled_midway_keeps_what_it_made_and_resumes(tmp_path):
    core = open_core(tmp_path)
    videos = add_videos(core, tmp_path, 4)
    tag = core.create_tag('바다')
    for video in videos[:2]:
        core.add_video_tag(video.id, tag.name)
    for video in videos:
        index(core, video, [axis(0)] * 4)
    expected = core.similar_videos(tag.id)
    core.close()
    with sqlite3.connect(scene_database(tmp_path)) as db:
        db.execute('DELETE FROM scene_summaries')
    core = open_core(tmp_path)
    try:
        reports = []
        result = core.similar_videos(tag.id, progress=lambda *report: reports.append(report),
                                     cancelled=lambda: len(reports) > 1)
        assert result is None and reports == [(0, 4), (1, 4)]
        assert len(summary_rows(tmp_path)) == 1
        reports.clear()
        assert core.similar_videos(tag.id, progress=lambda *report: reports.append(report)) == expected
        assert reports == [(0, 3), (1, 3), (2, 3), (3, 3)]
    finally:
        core.close()


def test_backfill_leaves_the_search_vector_cache_alone(tmp_path):
    core = open_core(tmp_path)
    videos = add_videos(core, tmp_path, 3)
    for video in videos:
        index(core, video, [axis(0)] * 4)
    core.close()
    with sqlite3.connect(scene_database(tmp_path)) as db:
        db.execute('DELETE FROM scene_summaries')
    core = open_core(tmp_path)
    try:
        store = core._scenes.store()
        cached = store.vectors(videos[0].fingerprint)
        before = store.cached_bytes
        tag = core.create_tag('바다')
        core.add_video_tag(videos[0].id, tag.name)
        core.add_video_tag(videos[1].id, tag.name)
        assert ids(core.similar_videos(tag.id)) == [videos[2].id]
        assert len(summary_rows(tmp_path)) == 3
        assert store.cached_bytes == before
        assert store.vectors(videos[0].fingerprint) is cached
    finally:
        core.close()


def test_no_scene_database_is_not_created(core, tmp_path):
    first, second = add_videos(core, tmp_path, 2)
    tag = core.create_tag('바다')
    core.add_video_tag(first.id, tag.name)
    result = core.similar_videos(tag.id)
    assert (len(result.examples), result.indexed, result.candidates()) == (0, 0, ())
    assert not scene_database(tmp_path).exists()


def test_attaching_to_many_returns_only_new_links_and_skips_others(core, tmp_path):
    attached, fresh, other, excluded, single = add_videos(core, tmp_path, 5)
    tag = core.create_tag('바다')
    core.add_video_tag(attached.id, tag.name)
    core.set_auto_subtitle_rule(tag_id=tag.id, spoken_language='en')
    assert [entry.video_id for entry in core.subtitle_queue()] == []
    core.exclude_video(excluded.id)
    core.switch_to(fresh.id)
    core.playback.report(20)
    core.execute_highlight_command(core.command_for_key('Insert'))
    highlight, = core.highlights(fresh.id)
    core.add_highlight_tag(highlight.id, '하이라이트')
    locations = core.video(fresh.id).locations
    assert core.attach_tag_to_videos(tag.id, [attached.id, fresh.id, 999, excluded.id, other.id, fresh.id]) == (
        fresh.id, other.id)
    assert core.subtitle_queue() == ()
    assert {video.id for video in core.videos_for_tag(tag.id)} == {attached.id, fresh.id, other.id}
    assert tag.id not in {tag.id for tag in core.video_tags(excluded.id)}
    assert [tag.name for tag in core.highlight_tags(highlight.id)] == ['하이라이트']
    assert core.video(fresh.id).locations == locations
    assert core.attach_tag_to_videos(tag.id, [fresh.id]) == ()
    # 단건 부착은 같은 규칙으로 자막 작업을 만든다.
    core.add_video_tag(single.id, tag.name)
    assert [entry.video_id for entry in core.subtitle_queue()] == [single.id]


def test_undoing_a_batch_removes_only_its_new_links(core, tmp_path):
    already, first, second, taken_off = add_videos(core, tmp_path, 4)
    tag, other = core.create_tag('바다'), core.create_tag('여름')
    core.add_video_tag(already.id, tag.name)
    core.add_video_tag(first.id, other.name)
    core.set_auto_subtitle_rule(tag_id=tag.id)
    batch = core.attach_tag_to_videos(tag.id, [already.id, first.id, second.id, taken_off.id])
    assert batch == (first.id, second.id, taken_off.id)
    # 그 사이 사용자가 직접 뗀 영상은 다시 뗄 것이 없다.
    core.remove_video_tag(taken_off.id, tag.id)
    assert core.detach_tag_from_videos(tag.id, batch) == (first.id, second.id)
    assert {video.id for video in core.videos_for_tag(tag.id)} == {already.id}
    assert [tag.name for tag in core.video_tags(first.id)] == ['여름']
    assert core.subtitle_queue() == ()
    # 두 번 되돌리거나 태그가 이미 지워졌어도 그대로다.
    assert core.detach_tag_from_videos(tag.id, batch) == ()
    core.delete_tag(tag.id)
    assert core.detach_tag_from_videos(tag.id, batch) == ()


def suggested_library(core, tmp_path, candidates, tag_names=('바다',)):
    """태그마다 예시가 되는 두 편과 그와 닮은 후보. 후보의 점수는 앞에서부터 높다."""
    first, second, *rest = add_videos(core, tmp_path, 2 + candidates)
    tags = [core.create_tag(name) for name in tag_names]
    for video in (first, second):
        index(core, video, [axis(0)] * 3)
        for tag in tags:
            core.add_video_tag(video.id, tag.name)
    for number, video in enumerate(rest):
        index(core, video, [toward(0.99 - number * 0.003)] * 3)
    return tags, rest


def test_a_dismissed_video_stays_out_of_that_tag_only(tmp_path):
    core = open_core(tmp_path)
    (sea, summer), (close, far) = suggested_library(core, tmp_path, 2, ('바다', '여름'))
    before = core.video(close.id)
    core.dismiss_suggestion(sea.id, close.id)
    core.dismiss_suggestion(sea.id, close.id)
    assert ids(core.similar_videos(sea.id)) == [far.id]
    assert ids(core.similar_videos(summer.id)) == [close.id, far.id]
    # 제안에서만 빠진다. 제외 상태·위치·태그와 디스크의 파일은 그대로다.
    assert core.video(close.id) == before and not before.excluded
    assert before.locations[0].path.is_file()
    assert core.video_tags(close.id) == ()
    core.close()
    core = open_core(tmp_path)
    try:
        assert ids(core.similar_videos(sea.id)) == [far.id]
    finally:
        core.close()


def test_a_dismissal_follows_the_content_to_a_new_name_and_place(core, tmp_path):
    (tag,), (close, far) = suggested_library(core, tmp_path, 2)
    core.dismiss_suggestion(tag.id, close.id)
    old = close.locations[0].path
    new = tmp_path / 'moved' / '다른 이름.mkv'
    new.parent.mkdir()
    old.rename(new)
    core.add_file(new)
    core.scan()
    assert [location.path for location in core.video(close.id).locations] == [new]
    assert ids(core.similar_videos(tag.id)) == [far.id]


def test_attaching_the_tag_by_hand_clears_only_its_own_dismissal(core, tmp_path):
    (sea, summer), (close, far) = suggested_library(core, tmp_path, 2, ('바다', '여름'))
    for tag in (sea, summer):
        core.dismiss_suggestion(tag.id, close.id)
    core.dismiss_suggestion(sea.id, far.id)
    core.add_video_tag(close.id, ' 바다 ')
    core.remove_video_tag(close.id, sea.id)
    assert ids(core.similar_videos(sea.id)) == [close.id]
    assert ids(core.similar_videos(summer.id)) == [far.id]


def test_a_batch_and_its_undo_leave_dismissals_alone(core, tmp_path):
    (tag,), (dismissed, chosen, other) = suggested_library(core, tmp_path, 3)
    core.dismiss_suggestion(tag.id, dismissed.id)
    core.detach_tag_from_videos(tag.id, core.attach_tag_to_videos(tag.id, [chosen.id]))
    assert ids(core.similar_videos(tag.id)) == [chosen.id, other.id]


def test_dismissing_makes_room_for_the_next_best_video(core, tmp_path):
    (tag,), candidates = suggested_library(core, tmp_path, SIMILAR_LIMIT + 1)
    assert ids(core.similar_videos(tag.id)) == [video.id for video in candidates[:-1]]
    core.dismiss_suggestion(tag.id, candidates[0].id)
    assert ids(core.similar_videos(tag.id)) == [video.id for video in candidates[1:]]


def test_deleting_a_tag_forgets_its_dismissals(core, tmp_path):
    (tag,), (close,) = suggested_library(core, tmp_path, 1)
    examples = [video.id for video in core.videos_for_tag(tag.id)]
    core.dismiss_suggestion(tag.id, close.id)
    core.delete_tag(tag.id)
    same_run = core.create_tag('산')
    assert same_run.id != tag.id
    core.attach_tag_to_videos(same_run.id, examples)
    assert ids(core.similar_videos(same_run.id)) == [close.id]
    core.delete_tag(same_run.id)
    core.close()
    core = open_core(tmp_path)
    try:
        again = core.create_tag('산')
        assert again.id == tag.id
        core.attach_tag_to_videos(again.id, examples)
        assert ids(core.similar_videos(again.id)) == [close.id]
    finally:
        core.close()


def test_dismissing_an_unknown_tag_or_video_is_an_error(core, tmp_path):
    video, = add_videos(core, tmp_path, 1)
    tag = core.create_tag('바다')
    with pytest.raises(ValueError):
        core.dismiss_suggestion(999, video.id)
    with pytest.raises(ValueError):
        core.dismiss_suggestion(tag.id, 999)


def offered(core, *tags):
    offer = core.suggestion_offer([tag.id for tag in tags])
    return offer and (offer.tag.name, offer.count)


def test_an_offer_needs_two_finished_examples_and_a_candidate_left(core, tmp_path):
    first, second, close, far = add_videos(core, tmp_path, 4)
    tag = core.add_video_tag(first.id, '바다')
    for video in (first, close):
        index(core, video, [axis(0)] * 3)
    index(core, second, [axis(0)] * 3, finish=False)
    index(core, far, [axis(3)] * 3)
    assert offered(core, tag) is None
    core.add_video_tag(second.id, tag.name)
    assert offered(core, tag) is None
    core._scenes.store().finish(second.fingerprint, 6.0)
    assert offered(core, tag) == ('바다', 1)
    core.dismiss_suggestion(tag.id, close.id)
    assert offered(core, tag) is None


def test_the_first_tag_worth_offering_wins(core, tmp_path):
    (sea, summer), _ = suggested_library(core, tmp_path, 2, ('바다', '여름'))
    empty = core.create_tag('빈 태그')
    gone = core.create_tag('지운 태그')
    core.delete_tag(gone.id)
    assert offered(core, gone, empty, summer, sea) == ('여름', 2)
    assert offered(core, sea, summer) == ('바다', 2)
    core.close_suggestion_offer(core.suggestion_offer([sea.id]))
    assert offered(core, sea, summer) == ('여름', 2)
    assert offered(core, empty) is None and core.suggestion_offer([]) is None


def test_a_closed_offer_comes_back_only_with_a_new_example(core, tmp_path):
    (tag,), candidates = suggested_library(core, tmp_path, 3)
    example = core.videos_for_tag(tag.id)[0]
    core.close_suggestion_offer(core.suggestion_offer([tag.id]))
    core.close()
    core = open_core(tmp_path)
    try:
        assert offered(core, tag) is None
        # 뗐다가 다시 붙인 예시와 색인하지 않은 영상은 새 예시가 아니다.
        core.remove_video_tag(example.id, tag.id)
        core.add_video_tag(example.id, tag.name)
        unindexed = add_videos(core, tmp_path, 6)[-1]
        core.add_video_tag(unindexed.id, tag.name)
        assert offered(core, tag) is None
        # 닫아도 직접 여는 제안은 그대로다.
        assert len(core.similar_videos(tag.id).candidates()) == 3
        core.add_video_tag(candidates[0].id, tag.name)
        assert offered(core, tag) == ('바다', 2)
        # 예시 수가 닫을 때와 같아도 다른 영상이면 새 예시다.
        core.remove_video_tag(example.id, tag.id)
        assert offered(core, tag) == ('바다', 3)
    finally:
        core.close()


def test_a_reused_tag_number_does_not_inherit_a_closed_offer(core, tmp_path):
    (tag,), _ = suggested_library(core, tmp_path, 1)
    examples = [video.id for video in core.videos_for_tag(tag.id)]
    offer = core.suggestion_offer([tag.id])
    core.close_suggestion_offer(offer)
    core.delete_tag(tag.id)
    with pytest.raises(ValueError):
        core.close_suggestion_offer(offer)
    same_run = core.create_tag('산')
    assert same_run.id != tag.id
    core.attach_tag_to_videos(same_run.id, examples)
    assert offered(core, same_run) == ('산', 1)
    core.delete_tag(same_run.id)
    core.close()
    core = open_core(tmp_path)
    try:
        again = core.create_tag('산')
        assert again.id == tag.id
        core.attach_tag_to_videos(again.id, examples)
        assert offered(core, again) == ('산', 1)
    finally:
        core.close()


def test_a_scope_picks_its_own_best_twenty(core, tmp_path):
    (tag,), candidates = suggested_library(core, tmp_path, SIMILAR_LIMIT + 3)
    result = core.similar_videos(tag.id)
    inside = {video.id for video in candidates[2:]}
    # 전체에서 20편 밖이던 영상도 좁힌 범위에서는 순위에 든다.
    assert [video.video_id for video in result.candidates(inside)] == [video.id for video in candidates[2:SIMILAR_LIMIT + 2]]
    assert result.candidates(set()) == ()

"""화면 자막 읽기 이어 읽기(#548): 중단·오류 뒤 중단 지점부터 읽고, 한 번에 읽은 결과와 같은 줄을 만든다.

영상은 100초, 초당 4장이라 장 번호는 0~399다. 체크포인트는 CHECKPOINT_SAMPLES장(60초)마다 남으므로 첫 체크포인트는
장 240(60초) 앞에서 끝난다.
"""
from contextlib import closing
import sqlite3

import pytest

from legacy_schema import replace_with_frozen
from my_video_manager.database import busy_timeout
from my_video_manager.library import LIBRARY_DB_VERSION
from my_video_manager.onscreen_subtitles import CHECKPOINT_SAMPLES, RegionEdit, RegionRect
from my_video_manager.subtitle_queue_kind import ONSCREEN_SUBTITLE
from test_onscreen_subtitles import BAND, lines, reopen, setup  # noqa: F401 (setup은 픽스처다)

TOP = RegionRect(0.6, 0.02, 0.38, 0.1)
SAVED = CHECKPOINT_SAMPLES  # 첫 체크포인트에 든 장 수
# 줄 하나가 체크포인트 경계(60초)를 걸치고, 그 앞뒤에도 줄이 있다.
CAPTIONS = ((1, 3, "Hello"), (57, 63, "Goodbye for now"), (70, 72, "Next one"), (95, 100, "The end"))


def crash_at(index, *, region=None, media=None):
    """그 장을 읽기 직전에 앱이 꺼진다. region을 주면 그 영역을 읽을 때만 꺼진다."""
    def hook(current):
        if current == index and (region is None or media.calls[-1][1] == region):
            raise KeyboardInterrupt
    return hook


def interrupt(core, media, ocr, index, **options):
    """장 index에서 앱이 꺼지고 다시 켠다."""
    media.hook = crash_at(index, media=media, **options)
    with pytest.raises(KeyboardInterrupt):
        core.process_next_onscreen_subtitle()
    media.hook = None
    forget(media)
    return reopen(core, media, ocr)


def reads(media):
    """(영역, 시작, 끝, 건너뛴 장 수)"""
    return [(*interval, skip) for interval, skip in zip(media.intervals, media.skipped)]


def forget(media):
    media.intervals.clear()
    media.skipped.clear()


def checkpoints(core):
    with closing(sqlite3.connect(core.database)) as db:
        return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                     for table in ("onscreen_subtitle_checkpoints", "onscreen_subtitle_checkpoint_samples"))


def read_at_once(core, ocr, video_id, regions=((BAND, "en"),)):
    """중단 없이 읽은 줄과 그때의 OCR 횟수."""
    core.set_onscreen_subtitle_regions(video_id, regions)
    before = ocr.calls
    assert core.process_next_onscreen_subtitle().state == "completed"
    return lines(core, video_id), ocr.calls - before


@pytest.mark.parametrize("misread", [
    {},
    {239: "Goodbye f0r now", 240: "Goodbye f0r now"},  # 경계를 걸친 잡음 두 장
    {238: "Goodby for now", 239: "Goodby for now", 240: "Goodby for now", 241: "Goodby for now"},  # 경계를 걸친 흔들림
    {240: "Goodby for now", 241: "Goodby for now", 242: "Goodby for now"},  # 경계 바로 뒤에서 시작한 흔들림
    {237: "Flash", 238: "Flash", 239: "Flash", 240: "Flash"},  # 경계에서 끊기면 짧아서 버려질 줄
], ids=["line", "noise", "jitter", "jitter-after", "short-line"])
@pytest.mark.parametrize("crash", [240, 241, 300, 399])
def test_a_long_region_resumes_from_the_checkpoint_with_the_lines_of_an_uninterrupted_reading(setup, misread, crash):
    core, media, ocr, (a, b) = setup
    media.captions, media.misread = CAPTIONS, misread
    expected, _ = read_at_once(core, ocr, b.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, crash)
    assert core.onscreen_subtitles(a.id) == ()  # 부분 결과는 화면 자막으로 보이지 않는다.
    result = core.process_next_onscreen_subtitle()
    assert (result.state, result.line_count) == ("completed", len(expected))
    assert reads(media) == [(BAND, None, None, SAVED)]
    assert lines(core, a.id) == expected


def test_saved_samples_are_not_read_by_ocr_again(setup):
    """체크포인트 직후에 꺼지면 OCR을 한 번도 되풀이하지 않는다. 경계를 걸쳐 멈춰 있는 그림도 다시 읽지 않는다."""
    core, media, ocr, (a, b) = setup
    media.captions = CAPTIONS
    _, once = read_at_once(core, ocr, b.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    before = ocr.calls
    core = interrupt(core, media, ocr, CHECKPOINT_SAMPLES)
    core.process_next_onscreen_subtitle()
    assert ocr.calls - before == once


def test_a_reading_interrupted_twice_keeps_adding_to_the_checkpoint(setup):
    core, media, ocr, (a, b) = setup
    media.duration = 200.0
    media.captions = (*CAPTIONS, (118, 123, "Across the second"), (150, 155, "Last"))
    expected, _ = read_at_once(core, ocr, b.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    core = interrupt(core, media, ocr, 500)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, 2 * SAVED)]
    assert lines(core, a.id) == expected


def test_a_finished_region_is_not_read_again_when_the_next_region_is_interrupted(setup):
    core, media, ocr, (a, b) = setup
    media.captions_by_region = {BAND: CAPTIONS, TOP: ((2, 4, "Corner"), (59, 62, "Top line"))}
    regions = [(BAND, "en"), (TOP, "en")]
    expected, once = read_at_once(core, ocr, b.id, regions)
    core.set_onscreen_subtitle_regions(a.id, regions)
    before = ocr.calls
    core = interrupt(core, media, ocr, CHECKPOINT_SAMPLES, region=TOP)
    assert core.onscreen_subtitles(a.id) == ()  # 끝난 영역도 전체가 끝나기 전에는 보이지 않는다.
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(TOP, None, None, SAVED)]
    assert ocr.calls - before == once
    assert lines(core, a.id) == expected


def test_retry_after_a_failure_resumes(setup):
    core, media, ocr, (a, b) = setup
    media.captions = CAPTIONS
    expected, _ = read_at_once(core, ocr, b.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    media.error_at = 300
    assert core.process_next_onscreen_subtitle().state == "failed"
    assert core.onscreen_subtitles(a.id) == ()
    media.error_at = None
    forget(media)
    assert core.retry_failed_subtitles(kind=ONSCREEN_SUBTITLE).retried == 1
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, SAVED)]
    assert lines(core, a.id) == expected


def test_stopping_the_app_normally_resumes_too(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    media.hook = lambda index: index == 300 and core.stop_onscreen_subtitle_processing()
    assert core.process_next_onscreen_subtitle().state == "queued"
    media.hook = None
    forget(media)
    core = reopen(core, media, ocr)
    assert core.process_next_onscreen_subtitle().line_count == len(CAPTIONS)
    assert reads(media) == [(BAND, None, None, SAVED)]


def test_progress_starts_where_the_reading_stopped(setup):
    core, media, ocr, (a, _) = setup
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    shown, region_frames = [], media.region_frames

    def before_the_first_image(*args, **options):
        shown.append(core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0].progress)
        yield from region_frames(*args, **options)
    media.region_frames = before_the_first_image
    core.process_next_onscreen_subtitle()
    assert shown == [SAVED / 400]


def test_no_text_is_still_a_completed_result_after_resuming(setup):
    core, media, ocr, (a, _) = setup
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    result = core.process_next_onscreen_subtitle()
    assert (result.state, result.no_text) == ("completed", True)
    assert reads(media) == [(BAND, None, None, SAVED)]
    subtitle, = core.onscreen_subtitles(a.id)
    assert subtitle.no_text


def test_the_checkpoint_disappears_when_the_reading_is_saved(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en"), (TOP, "en")])
    core = interrupt(core, media, ocr, 300, region=TOP)
    assert checkpoints(core)[0] == 2 and checkpoints(core)[1] > 0
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert checkpoints(core) == (0, 0)
    # 끝난 뒤의 다시 읽기는 남은 중간 결과 없이 처음부터 읽는다.
    forget(media)
    region = core.onscreen_subtitle_regions(a.id)[0]
    core.update_onscreen_subtitle_region(region.id, region.rect, "en", mode=RegionEdit.REREAD)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, 0)]


def test_an_interrupted_range_resumes_inside_the_range_and_changes_only_that_range(setup):
    core, media, ocr, (a, b) = setup
    media.captions = CAPTIONS
    results = {}
    for video, crash in ((b, None), (a, 390)):
        media.captions = CAPTIONS
        read_at_once(core, ocr, video.id)
        region, = core.onscreen_subtitle_regions(video.id)
        media.captions = ((1, 3, "Outside"), (30, 34, "New"), (66, 74, "Across"), (91, 93, "Tail"), (95, 100, "Outside"))
        core.request_onscreen_subtitle_range(region.id, 10.1, 94)
        forget(media)
        if crash is not None:
            core = interrupt(core, media, ocr, 330)
        assert core.process_next_onscreen_subtitle().state == "completed"
        results[video.id] = lines(core, video.id)
    assert reads(media)[-1] == (BAND, 10.1, 94, SAVED)
    assert results[a.id] == results[b.id]
    assert [text for _, _, text in results[a.id]] == ["Hello", "New", "Across", "Tail", "The end"]


def test_an_interrupted_reread_resumes_and_keeps_reviewed_lines(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    read_at_once(core, ocr, a.id)
    subtitle, = core.onscreen_subtitles(a.id)
    core.edit_onscreen_subtitle_line(subtitle.lines[1].id, "Goodbye, friend")
    core.update_onscreen_subtitle_region(subtitle.region.id, TOP, "en", mode=RegionEdit.REREAD)
    core = interrupt(core, media, ocr, 300)
    assert lines(core, a.id)[1][2] == "Goodbye, friend"
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(TOP, None, None, SAVED)]
    after, = core.onscreen_subtitles(a.id)
    assert [line.id for line in after.lines] == [line.id for line in subtitle.lines]
    assert after.lines[1].text == "Goodbye, friend"


def _change_language(core, ocr, region):
    ocr.languages.add("ja")
    core.update_onscreen_subtitle_region(region.id, region.rect, "ja", mode=RegionEdit.REBUILD)


def _change_rect(core, ocr, region):
    core.update_onscreen_subtitle_region(region.id, TOP, region.language, mode=RegionEdit.REBUILD)


def _change_engine(core, ocr, region):
    ocr.version = "fake 2"


def _replace_file(core, ocr, region):
    """라이브러리를 다시 검사하기 전에 같은 자리의 파일이 다른 영상으로 바뀌었다."""
    core.playback_location(region.video_id).path.write_bytes(b"another video")


@pytest.mark.parametrize("change", [_change_language, _change_rect, _change_engine, _replace_file])
def test_a_checkpoint_of_other_conditions_is_not_mixed_in(setup, change):
    core, media, ocr, (a, _) = setup
    media.captions = ((1, 3, "Old reading"),)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    region, = core.onscreen_subtitle_regions(a.id)
    change(core, ocr, region)
    media.captions = ((5, 7, "New reading"),)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert [read[1:] for read in reads(media)] == [(None, None, 0)]
    assert lines(core, a.id) == [(5, 7, "New reading")]


@pytest.mark.parametrize("start, end", [(20, 94), (10, 80)])
def test_a_checkpoint_of_another_range_is_not_mixed_in(setup, start, end):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    read_at_once(core, ocr, a.id)
    region, = core.onscreen_subtitle_regions(a.id)
    core.request_onscreen_subtitle_range(region.id, 10, 94)
    core = interrupt(core, media, ocr, 330)
    core.remove_from_subtitle_queue(a.id, kind=ONSCREEN_SUBTITLE)
    core.request_onscreen_subtitle_range(region.id, start, end)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, start, end, 0)]


def test_a_checkpoint_of_the_full_length_range_is_not_used_for_a_reread(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    read_at_once(core, ocr, a.id)
    region, = core.onscreen_subtitle_regions(a.id)
    core.request_onscreen_subtitle_range(region.id, 0, media.duration)
    core = interrupt(core, media, ocr, 330)
    core.update_onscreen_subtitle_region(region.id, BAND, "en", mode=RegionEdit.REREAD)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, 0)]


def test_the_first_checkpoint_of_other_conditions_replaces_the_old_one(setup):
    """조건이 바뀐 뒤 다시 멈춰도 새 조건으로 읽은 장만 남아 있다."""
    core, media, ocr, (a, b) = setup
    media.captions = CAPTIONS
    expected, _ = read_at_once(core, ocr, b.id)
    media.captions = ((1, 3, "Old reading"),)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    ocr.version, media.captions = "fake 2", CAPTIONS
    core = interrupt(core, media, ocr, 300)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, SAVED)]
    assert lines(core, a.id) == expected


def test_a_busy_database_skips_the_checkpoint_but_not_the_reading(setup, caplog):
    """체크포인트를 남기지 못해도 읽기는 끝까지 간다. 장마다 다시 해 보며 기다리지 않는다."""
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    with closing(sqlite3.connect(core.database, isolation_level=None)) as other:
        def hold(index):
            if index == CHECKPOINT_SAMPLES - 1:
                other.execute("BEGIN IMMEDIATE")
            elif index == 390:
                other.execute("ROLLBACK")
        media.hook = hold
        with busy_timeout(0.01):
            result = core.process_next_onscreen_subtitle()
    assert (result.state, result.line_count) == ("completed", len(CAPTIONS))
    assert len([record for record in caplog.records if "체크포인트" in record.getMessage()]) == 1


def test_v18_library_upgrades_and_its_queued_reading_can_be_resumed(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    replace_with_frozen(core.database, 18)
    core = reopen(core, media, ocr)
    with closing(sqlite3.connect(core.database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == LIBRARY_DB_VERSION
    assert core.inspect_backup(core.automatic_backups()[0]).db_version == 18
    core = interrupt(core, media, ocr, 300)
    assert core.process_next_onscreen_subtitle().line_count == len(CAPTIONS)
    assert reads(media) == [(BAND, None, None, SAVED)]

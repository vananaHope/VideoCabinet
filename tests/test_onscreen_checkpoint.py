"""화면 자막 읽기 이어 읽기(#548): 중단·오류 뒤 중단 지점부터 읽고, 한 번에 읽은 결과와 같은 줄을 만든다.

영상은 100초, 초당 4장이라 장 번호는 0~399다. 체크포인트는 CHECKPOINT_SAMPLES장(60초)마다 남으므로 첫 체크포인트는
장 240(60초) 앞에서 끝난다.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import sqlite3
from threading import Event

import pytest

from legacy_schema import replace_with_frozen
from my_video_manager import onscreen_subtitles
from my_video_manager.database import busy_timeout
from my_video_manager.library import LIBRARY_DB_VERSION
from my_video_manager.onscreen_subtitles import CHECKPOINT_SAMPLES, RegionEdit, RegionRect
from my_video_manager.subtitle_queue_kind import ONSCREEN_SUBTITLE, TRANSCRIPTION
from my_video_manager.translation_source import ONSCREEN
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
    for video, crash in ((b, None), (a, 330)):
        media.captions = CAPTIONS
        read_at_once(core, ocr, video.id)
        region, = core.onscreen_subtitle_regions(video.id)
        media.captions = ((1, 3, "Outside"), (30, 34, "New"), (66, 74, "Across"), (91, 93, "Tail"), (95, 100, "Outside"))
        core.request_onscreen_subtitle_range(region.id, 10.1, 94)
        forget(media)
        if crash is not None:
            core = interrupt(core, media, ocr, crash)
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


@contextmanager
def _observe_resumed(core, media):
    seen = []
    region_frames = media.region_frames

    def wrapped(path, region, *args, **options):
        entry = core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0]
        item = next(i for i in core.subtitle_queue_items() if i.queue_kind == ONSCREEN_SUBTITLE)
        seen.append((region, "start", entry.resumed, item.resumed))
        for frame in region_frames(path, region, *args, **options):
            yield frame
        entry = core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0]
        item = next(i for i in core.subtitle_queue_items() if i.queue_kind == ONSCREEN_SUBTITLE)
        seen.append((region, "end", entry.resumed, item.resumed))

    media.region_frames = wrapped
    try:
        yield seen
    finally:
        media.region_frames = region_frames


def test_resumed_flag_reflects_checkpoint_use_across_fresh_resumed_and_mismatched_readings(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    with _observe_resumed(core, media) as seen:
        result = core.process_next_onscreen_subtitle()
    assert result.state == "completed" and result.resumed is False
    assert seen == [(BAND, "start", False, False), (BAND, "end", False, False)]
    assert all(item.resumed is False for item in core.subtitle_queue_items())

    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    with _observe_resumed(core, media) as seen:
        result = core.process_next_onscreen_subtitle()
    assert result.state == "completed" and result.resumed is False
    assert seen == [(BAND, "start", True, True), (BAND, "end", True, True)]

    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    ocr.version = "fake 2"
    with _observe_resumed(core, media) as seen:
        result = core.process_next_onscreen_subtitle()
    assert result.state == "completed" and result.resumed is False
    assert seen == [(BAND, "start", False, False), (BAND, "end", False, False)]


def test_resumed_flag_in_multi_region_turns_true_only_once_a_checkpointed_region_is_reached(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    read_at_once(core, ocr, a.id, [(BAND, "en"), (TOP, "en")])
    band_region, top_region = core.onscreen_subtitle_regions(a.id)
    core.request_onscreen_subtitle_range(top_region.id, 10, 94)
    core = interrupt(core, media, ocr, 330)
    core.update_onscreen_subtitle_region(band_region.id, BAND, "en", mode=RegionEdit.REBUILD)
    with _observe_resumed(core, media) as seen:
        assert core.process_next_onscreen_subtitle().state == "completed"
    assert seen == [
        (BAND, "start", False, False), (BAND, "end", False, False),
        (TOP, "start", True, True), (TOP, "end", True, True),
    ]

    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en"), (TOP, "en")])
    core = interrupt(core, media, ocr, 10, region=TOP)
    with _observe_resumed(core, media) as seen:
        assert core.process_next_onscreen_subtitle().state == "completed"
    assert seen == [(TOP, "start", True, True), (TOP, "end", True, True)]


def test_resumed_flag_is_false_when_queued_failed_or_completed(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)

    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0].resumed is False
    assert core.subtitle_queue_items()[0].resumed is False

    media.hook = lambda index: index == SAVED + 5 and core.stop_onscreen_subtitle_processing()
    assert core.process_next_onscreen_subtitle().state == "queued"
    media.hook = None
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0].resumed is False
    assert core.subtitle_queue_items()[0].resumed is False

    core.resume_subtitle_processing()
    media.error_at = SAVED + 5
    failed = core.process_next_onscreen_subtitle()
    assert (failed.state, failed.resumed) == ("failed", False)
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0].resumed is False
    assert core.subtitle_queue_items()[0].resumed is False

    media.error_at = None
    assert core.retry_failed_subtitles(kind=ONSCREEN_SUBTITLE).retried == 1
    completed = core.process_next_onscreen_subtitle()
    assert (completed.state, completed.resumed) == ("completed", False)
    assert all(item.resumed is False for item in core.subtitle_queue_items())


def _mismatch_fingerprint(core, ocr, region):
    core.playback_location(region.video_id).path.write_bytes(b"another video")


def _mismatch_rect(core, ocr, region):
    with closing(sqlite3.connect(core.database)) as db:
        db.execute("UPDATE onscreen_subtitle_checkpoints SET x = x + 0.01 WHERE region_id = ?", (region.id,))
        db.commit()


def _mismatch_language(core, ocr, region):
    with closing(sqlite3.connect(core.database)) as db:
        db.execute("UPDATE onscreen_subtitle_checkpoints SET language = 'ja' WHERE region_id = ?", (region.id,))
        db.commit()


def _mismatch_engine(core, ocr, region):
    ocr.version = "fake 2"


def _mismatch_range(core, ocr, region):
    with closing(sqlite3.connect(core.database)) as db:
        db.execute("UPDATE onscreen_subtitle_checkpoints SET whole = 0, start = 10.0, end = 90.0 WHERE region_id = ?",
                   (region.id,))
        db.commit()


@pytest.mark.parametrize("mismatch", [
    _mismatch_fingerprint, _mismatch_rect, _mismatch_language, _mismatch_engine, _mismatch_range,
], ids=["fingerprint", "rect", "language", "engine", "range"])
def test_mismatched_checkpoint_is_discarded_before_the_first_frame_even_if_interrupted_early(setup, mismatch):
    core, media, ocr, (a, _) = setup
    media.captions = ((1, 3, "Old"),)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    assert checkpoints(core)[0] == 1
    region, = core.onscreen_subtitle_regions(a.id)
    mismatch(core, ocr, region)

    seen_before_first_frame = []

    def check_then_fail(index):
        if index == 0:
            seen_before_first_frame.append(checkpoints(core))
        elif index == 5:
            raise RuntimeError("early failure")

    media.hook = check_then_fail
    media.captions = ((5, 7, "Fresh"),)
    assert core.process_next_onscreen_subtitle().state == "failed"
    media.hook = None
    assert seen_before_first_frame == [(0, 0)]
    assert checkpoints(core) == (0, 0)
    assert reads(media) == [(BAND, None, None, 0)]

    forget(media)
    assert core.retry_failed_subtitles(kind=ONSCREEN_SUBTITLE).retried == 1
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, 0)]
    assert lines(core, a.id) == [(5, 7, "Fresh")]


def test_stale_checkpoints_of_all_regions_are_discarded_before_reading_the_first_region(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en"), (TOP, "en")])
    core = interrupt(core, media, ocr, 300, region=TOP)
    assert checkpoints(core)[0] == 2
    ocr.version = "fake 2"
    core = interrupt(core, media, ocr, 5, region=BAND)
    assert checkpoints(core) == (0, 0)


def test_matching_checkpoint_resume_does_not_open_a_write_lock(setup, caplog):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    with closing(sqlite3.connect(core.database, isolation_level=None)) as other:
        locked = False
        original_version = ocr.engine_version

        def lock_before_resume():
            nonlocal locked
            if not locked:
                other.execute("BEGIN IMMEDIATE")
                locked = True
            return original_version()

        def release_after_resume(index):
            if index == SAVED + 5:
                other.execute("ROLLBACK")

        ocr.engine_version = lock_before_resume
        media.hook = release_after_resume
        with busy_timeout(0.01):
            result = core.process_next_onscreen_subtitle()
    ocr.engine_version = original_version
    media.hook = None
    assert locked
    assert result.state == "completed"
    assert reads(media) == [(BAND, None, None, SAVED)]
    assert not [record for record in caplog.records if "체크포인트" in record.getMessage()]


def test_busy_database_during_stale_discard_warns_and_continues_reading_from_zero(setup, caplog):
    core, media, ocr, (a, b) = setup
    media.captions = CAPTIONS
    expected, _ = read_at_once(core, ocr, b.id)
    media.captions = ((1, 3, "Old"),)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    ocr.version, media.captions = "fake 2", CAPTIONS
    with closing(sqlite3.connect(core.database, isolation_level=None)) as other:
        locked = False
        original_version = ocr.engine_version

        def lock_before_resume():
            nonlocal locked
            if not locked:
                other.execute("BEGIN IMMEDIATE")
                locked = True
            return original_version()

        ocr.engine_version = lock_before_resume
        media.hook = lambda index: index == 5 and other.execute("ROLLBACK")
        with busy_timeout(0.01):
            result = core.process_next_onscreen_subtitle()
    ocr.engine_version = original_version
    media.hook = None
    assert locked
    assert result.state == "completed"
    assert reads(media) == [(BAND, None, None, 0)]
    assert lines(core, a.id) == expected
    assert len([record for record in caplog.records if "체크포인트" in record.getMessage()]) == 1


def test_incremental_save_does_not_write_orphan_samples_or_advance_saved_when_header_disappears(setup):
    core, media, ocr, (a, b) = setup
    media.duration = 200.0
    media.captions = (*CAPTIONS, (118, 123, "Second"), (150, 155, "Last"))
    expected, _ = read_at_once(core, ocr, b.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])

    observed_after_second_save = []

    def delete_header_mid_reading(index):
        if index == CHECKPOINT_SAMPLES + 10:
            assert checkpoints(core)[0] == 1
            with closing(sqlite3.connect(core.database)) as db:
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("DELETE FROM onscreen_subtitle_checkpoints")
                db.commit()
            assert checkpoints(core) == (0, 0)
        elif index == 2 * CHECKPOINT_SAMPLES + 10:
            observed_after_second_save.append(checkpoints(core))
            raise KeyboardInterrupt

    media.hook = delete_header_mid_reading
    with pytest.raises(KeyboardInterrupt):
        core.process_next_onscreen_subtitle()
    media.hook = None
    assert observed_after_second_save == [(0, 0)]
    assert checkpoints(core) == (0, 0)

    forget(media)
    core = reopen(core, media, ocr)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, 0)]
    assert lines(core, a.id) == expected


@pytest.mark.parametrize("corrupt", [
    "missing_front", "missing_middle", "non_positive_count", "empty_incomplete",
])
def test_discontinuous_checkpoint_samples_are_discarded_immediately_and_reread_from_zero(setup, corrupt):
    core, media, ocr, (a, b) = setup
    media.captions = CAPTIONS
    expected, _ = read_at_once(core, ocr, b.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    with closing(sqlite3.connect(core.database)) as db:
        rows = db.execute("SELECT first, count FROM onscreen_subtitle_checkpoint_samples ORDER BY first").fetchall()
        assert len(rows) >= 3
        if corrupt == "missing_front":
            db.execute("DELETE FROM onscreen_subtitle_checkpoint_samples WHERE first = ?", (rows[0][0],))
        elif corrupt == "missing_middle":
            db.execute("DELETE FROM onscreen_subtitle_checkpoint_samples WHERE first = ?", (rows[1][0],))
        elif corrupt == "non_positive_count":
            db.execute("UPDATE onscreen_subtitle_checkpoint_samples SET count = 0 WHERE first = ?", (rows[0][0],))
        else:
            db.execute("DELETE FROM onscreen_subtitle_checkpoint_samples")
        db.commit()

    before_first_frame = []
    media.hook = lambda index: index == 0 and before_first_frame.append(checkpoints(core))
    result = core.process_next_onscreen_subtitle()
    media.hook = None
    assert result.state == "completed"
    assert before_first_frame == [(0, 0)]
    assert reads(media) == [(BAND, None, None, 0)]
    assert lines(core, a.id) == expected


def test_fingerprint_oserror_fails_with_korean_notice_and_keeps_checkpoint(setup, monkeypatch):
    core, media, ocr, (a, b) = setup
    media.captions = CAPTIONS
    expected, _ = read_at_once(core, ocr, b.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    before = checkpoints(core)
    assert before[0] == 1

    def fail_fingerprint(path):
        raise OSError("장치에 접근할 수 없습니다")

    monkeypatch.setattr(onscreen_subtitles, "_fingerprint", fail_fingerprint)
    failed = core.process_next_onscreen_subtitle()
    assert failed.state == "failed"
    assert "화면 자막을 만들지 못했습니다" in failed.error
    assert "영상 파일을 읽을 수 없습니다" in failed.error_detail
    assert checkpoints(core) == before

    monkeypatch.undo()
    assert core.retry_failed_subtitles(kind=ONSCREEN_SUBTITLE).retried == 1
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, SAVED)]
    assert lines(core, a.id) == expected


def test_skipping_first_checkpoint_on_busy_db_still_saves_all_frames_on_the_next_checkpoint(setup, caplog):
    core, media, ocr, (a, b) = setup
    media.duration = 200.0
    media.captions = (*CAPTIONS, (118, 123, "Across the second"), (150, 155, "Last"))
    expected, _ = read_at_once(core, ocr, b.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])

    with closing(sqlite3.connect(core.database, isolation_level=None)) as other:
        def busy_first_then_crash(index):
            if index == CHECKPOINT_SAMPLES - 1:
                other.execute("BEGIN IMMEDIATE")
            elif index == CHECKPOINT_SAMPLES + 5:
                other.execute("ROLLBACK")
            elif index == 2 * CHECKPOINT_SAMPLES + 20:
                raise KeyboardInterrupt

        media.hook = busy_first_then_crash
        with busy_timeout(0.01), pytest.raises(KeyboardInterrupt):
            core.process_next_onscreen_subtitle()
    media.hook = None
    assert len([record for record in caplog.records if "체크포인트" in record.getMessage()]) == 1
    assert checkpoints(core)[0] == 1

    forget(media)
    core = reopen(core, media, ocr)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, 2 * SAVED)]
    assert lines(core, a.id) == expected


def checkpoint_region_ids(core):
    with closing(sqlite3.connect(core.database)) as db:
        return {row[0] for row in db.execute("SELECT region_id FROM onscreen_subtitle_checkpoints")}


@pytest.mark.parametrize("action", [
    "rebuild_changed", "rebuild_same", "reread_changed", "reread_same",
    "move_changed", "range_changed", "range_same",
])
def test_condition_changing_entry_points_discard_region_checkpoint_immediately(setup, action):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    if action in ("rebuild_changed", "rebuild_same"):
        core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
        core = interrupt(core, media, ocr, 300)
    else:
        read_at_once(core, ocr, a.id)
        region, = core.onscreen_subtitle_regions(a.id)
        core.request_onscreen_subtitle_range(region.id, 10, 94)
        if action in ("range_changed", "range_same"):
            media.error_at = 330
            assert core.process_next_onscreen_subtitle().state == "failed"
            media.error_at = None
        else:
            core = interrupt(core, media, ocr, 330)
    region, = core.onscreen_subtitle_regions(a.id)
    assert checkpoint_region_ids(core) == {region.id}

    if action == "rebuild_changed":
        core.update_onscreen_subtitle_region(region.id, TOP, "en", mode=RegionEdit.REBUILD)
    elif action == "rebuild_same":
        core.update_onscreen_subtitle_region(region.id, BAND, "en", mode=RegionEdit.REBUILD)
    elif action == "reread_changed":
        core.update_onscreen_subtitle_region(region.id, TOP, "en", mode=RegionEdit.REREAD)
    elif action == "reread_same":
        core.update_onscreen_subtitle_region(region.id, BAND, "en", mode=RegionEdit.REREAD)
    elif action == "move_changed":
        core.update_onscreen_subtitle_region(region.id, TOP, "en", mode=RegionEdit.MOVE)
    elif action == "range_changed":
        core.request_onscreen_subtitle_range(region.id, 20, 94)
    else:
        core.request_onscreen_subtitle_range(region.id, 10, 94)

    assert checkpoints(core) == (0, 0)
    forget(media)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert all(skip == 0 for *_, skip in reads(media))


def test_move_with_same_rect_preserves_checkpoint_and_resumes(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    read_at_once(core, ocr, a.id)
    region, = core.onscreen_subtitle_regions(a.id)
    core.request_onscreen_subtitle_range(region.id, 10, 94)
    core = interrupt(core, media, ocr, 330)
    assert checkpoint_region_ids(core) == {region.id}

    core.update_onscreen_subtitle_region(region.id, BAND, "en", mode=RegionEdit.MOVE)
    assert checkpoint_region_ids(core) == {region.id}
    forget(media)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, 10, 94, SAVED)]


def test_add_region_preserves_existing_regions_checkpoint(setup):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core = interrupt(core, media, ocr, 300)
    band_region, = core.onscreen_subtitle_regions(a.id)
    assert checkpoint_region_ids(core) == {band_region.id}

    core.add_onscreen_subtitle_region(a.id, TOP, "en")
    assert checkpoint_region_ids(core) == {band_region.id}
    forget(media)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, None, None, SAVED), (TOP, None, None, 0)]


@pytest.mark.parametrize("other_action", ["rebuild", "reread", "move", "delete", "range"])
def test_other_regions_checkpoint_is_preserved_when_editing_deleting_or_requesting_range(setup, other_action):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    read_at_once(core, ocr, a.id, [(BAND, "en")])
    core.add_onscreen_subtitle_region(a.id, TOP, "en")
    if other_action == "range":
        media.error_at = 300
        assert core.process_next_onscreen_subtitle().state == "failed"
        media.error_at = None
    else:
        core = interrupt(core, media, ocr, 300)
    band_region, top_region = core.onscreen_subtitle_regions(a.id)
    assert checkpoint_region_ids(core) == {top_region.id}

    moved = RegionRect(0.2, 0.7, 0.6, 0.2)
    if other_action == "rebuild":
        core.update_onscreen_subtitle_region(band_region.id, moved, "en", mode=RegionEdit.REBUILD)
    elif other_action == "reread":
        core.update_onscreen_subtitle_region(band_region.id, moved, "en", mode=RegionEdit.REREAD)
    elif other_action == "move":
        core.update_onscreen_subtitle_region(band_region.id, moved, "en", mode=RegionEdit.MOVE)
    elif other_action == "delete":
        core.delete_onscreen_subtitle_region(band_region.id)
    else:
        core.request_onscreen_subtitle_range(band_region.id, 10, 94)

    assert checkpoint_region_ids(core) == {top_region.id}
    forget(media)
    assert core.process_next_onscreen_subtitle().state == "completed"
    top_reads = [entry for entry in reads(media) if entry[0] == TOP]
    assert top_reads == [(TOP, None, None, SAVED)]


@pytest.mark.parametrize("mode, rect, kept", [
    (RegionEdit.MOVE, BAND, True),
    (RegionEdit.MOVE, TOP, False),
    (RegionEdit.REREAD, BAND, False),
    (RegionEdit.REBUILD, BAND, False),
], ids=["move-same", "move-changed", "reread-same", "rebuild-same"])
def test_series_region_update_applies_checkpoint_policy_to_other_episodes(tmp_path, mode, rect, kept):
    from my_video_manager.core import AppCore
    from test_onscreen_subtitles import FakeMedia, FakeOcr, NOW

    folder = tmp_path / "시리즈"
    folder.mkdir()
    for name in ("드라마 01화.mkv", "드라마 02화.mkv"):
        (folder / name).write_bytes(name.encode())
    media, ocr = FakeMedia(), FakeOcr(("en",))
    media.captions = CAPTIONS
    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, database=tmp_path / "data/library.sqlite3")
    core.add_watched_folder(folder)
    core.scan()
    videos = {v.title: v.id for v in core.videos()}
    ep1, ep2 = videos["드라마 01화"], videos["드라마 02화"]
    assert core.series_for_video(ep1) is not None

    core.add_onscreen_subtitle_region(ep1, BAND, "en", series=True)
    assert core.process_next_onscreen_subtitle().video_id == ep1
    core = interrupt(core, media, ocr, 300)
    ep1_region, = core.onscreen_subtitle_regions(ep1)
    ep2_region, = core.onscreen_subtitle_regions(ep2)
    assert checkpoint_region_ids(core) == {ep2_region.id}

    core.update_onscreen_subtitle_region(ep1_region.id, rect, "en", mode=mode, series=True)
    if kept:
        assert checkpoint_region_ids(core) == {ep2_region.id}
    else:
        assert checkpoints(core) == (0, 0)


def review_range_count(core, video_id):
    with closing(sqlite3.connect(core.database)) as db:
        return db.execute(
            "SELECT COUNT(*) FROM onscreen_subtitle_review_ranges rr "
            "JOIN onscreen_subtitle_regions r ON r.id = rr.region_id WHERE r.video_id = ?",
            (video_id,)).fetchone()[0]


def hidden_entries(core, video_id):
    with closing(sqlite3.connect(core.database)) as db:
        return db.execute("SELECT kind FROM subtitle_queue_hidden WHERE video_id = ?", (video_id,)).fetchall()


@pytest.mark.parametrize("action", ["remove", "exclude"])
@pytest.mark.parametrize("state", ["queued", "failed"])
def test_remove_and_exclude_discard_checkpoint_and_range_when_queued_or_failed(setup, action, state):
    core, media, ocr, (a, _) = setup
    media.captions = CAPTIONS
    read_at_once(core, ocr, a.id)
    region, = core.onscreen_subtitle_regions(a.id)
    core.request_onscreen_subtitle_range(region.id, 10, 94)
    if state == "queued":
        core = interrupt(core, media, ocr, 330)
    else:
        media.error_at = 330
        assert core.process_next_onscreen_subtitle().state == "failed"
        media.error_at = None
    assert checkpoints(core)[0] == 1 and review_range_count(core, a.id) == 1
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0].state == state

    if action == "remove":
        core.remove_from_subtitle_queue(a.id, kind=ONSCREEN_SUBTITLE)
    else:
        core.exclude_video(a.id)

    assert checkpoints(core) == (0, 0)
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()
    assert review_range_count(core, a.id) == 0
    if action == "exclude":
        assert hidden_entries(core, a.id) == []
        core.restore_video(a.id)

    forget(media)
    core.request_onscreen_subtitle_range(region.id, 10, 94)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, 10, 94, 0)]


@pytest.mark.parametrize("action", ["remove", "exclude"])
def test_remove_and_exclude_during_reading_same_thread_hook_clear_and_prevent_recreation(setup, action):
    core, media, ocr, (a, _) = setup
    media.duration = 200.0
    media.captions = (*CAPTIONS, (118, 123, "Second"))
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    seen_immediately = []
    last_index = None

    def act_mid_reading(index):
        nonlocal last_index
        last_index = index
        if index == CHECKPOINT_SAMPLES + 10:
            assert checkpoints(core)[0] == 1
            if action == "remove":
                core.remove_from_subtitle_queue(a.id, kind=ONSCREEN_SUBTITLE)
            else:
                core.exclude_video(a.id)
            seen_immediately.append(checkpoints(core))

    media.hook = act_mid_reading
    core.process_next_onscreen_subtitle()
    media.hook = None
    assert last_index == CHECKPOINT_SAMPLES + 10
    assert seen_immediately == [(0, 0)]
    assert checkpoints(core) == (0, 0)
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()


@pytest.mark.parametrize("action", ["remove", "exclude"])
def test_remove_and_exclude_during_reading_from_another_thread_clear_and_prevent_recreation(setup, action):
    core, media, ocr, (a, _) = setup
    media.duration = 200.0
    media.captions = (*CAPTIONS, (118, 123, "Second"))
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    after_first_checkpoint = Event()
    action_done = Event()
    last_index = None

    def pause_after_checkpoint(index):
        nonlocal last_index
        last_index = index
        if index == CHECKPOINT_SAMPLES + 10:
            after_first_checkpoint.set()
            assert action_done.wait(5)

    media.hook = pause_after_checkpoint
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(core.process_next_onscreen_subtitle)
        try:
            assert after_first_checkpoint.wait(5)
            assert checkpoints(core)[0] == 1
            if action == "remove":
                core.remove_from_subtitle_queue(a.id, kind=ONSCREEN_SUBTITLE)
            else:
                core.exclude_video(a.id)
            assert checkpoints(core) == (0, 0)
        finally:
            action_done.set()
        future.result(timeout=5)
    media.hook = None
    assert last_index == CHECKPOINT_SAMPLES + 10
    assert checkpoints(core) == (0, 0)
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()


@pytest.mark.parametrize("action", ["remove", "exclude"])
def test_late_save_after_remove_or_exclude_does_not_recreate_checkpoint(setup, action):
    core, media, ocr, (a, _) = setup
    media.captions = ((59.75, 62.0, "At checkpoint boundary"),)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    entered_boundary_ocr = Event()
    action_done = Event()
    original_read_text = ocr.read_text

    def pause_at_boundary_ocr(img, language):
        text = original_read_text(img, language)
        if text.strip() == "At checkpoint boundary":
            entered_boundary_ocr.set()
            assert action_done.wait(5)
        return text

    ocr.read_text = pause_at_boundary_ocr
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(core.process_next_onscreen_subtitle)
            try:
                assert entered_boundary_ocr.wait(5)
                if action == "remove":
                    core.remove_from_subtitle_queue(a.id, kind=ONSCREEN_SUBTITLE)
                else:
                    core.exclude_video(a.id)
                assert checkpoints(core) == (0, 0)
            finally:
                action_done.set()
            future.result(timeout=5)
    finally:
        ocr.read_text = original_read_text
    assert checkpoints(core) == (0, 0)
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()


def test_exclude_video_preserves_other_records_and_unknown_video_raises_without_changes(tmp_path):
    from my_video_manager.core import AppCore
    from test_onscreen_subtitles import FakeMedia, FakeOcr, NOW
    from test_onscreen_translation import Translator

    folder = tmp_path / "영상"
    folder.mkdir()
    for name in ("a", "b"):
        (folder / f"{name}.mkv").write_bytes(name.encode())
    media, ocr = FakeMedia(), FakeOcr(("en",))
    media.captions = CAPTIONS
    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, translator=Translator(),
                   database=tmp_path / "data/library.sqlite3")
    core.add_watched_folder(folder)
    core.scan()
    a, b = core.videos()

    read_at_once(core, ocr, a.id)
    assert core.process_next_translation().state == "completed"
    subtitle, = core.onscreen_subtitles(a.id)
    core.edit_onscreen_translation_line(subtitle.lines[0].id, "고친 번역")
    core.edit_onscreen_subtitle_line(subtitle.lines[1].id, "Edited original")
    core.request_subtitles(a.id, "en")
    core.request_onscreen_subtitle_range(subtitle.region.id, 10, 94)
    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, translator=Translator(), database=core.database)
    media.hook = crash_at(330, media=media)
    with pytest.raises(KeyboardInterrupt):
        core.process_next_onscreen_subtitle()
    media.hook = None
    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, translator=Translator(), database=core.database)

    core.set_onscreen_subtitle_regions(b.id, [(BAND, "en")])
    core.promote_subtitle(b.id, kind=ONSCREEN_SUBTITLE)
    media.hook = crash_at(300, media=media)
    with pytest.raises(KeyboardInterrupt):
        core.process_next_onscreen_subtitle()
    media.hook = None
    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, translator=Translator(), database=core.database)
    b_region, = core.onscreen_subtitle_regions(b.id)
    assert checkpoint_region_ids(core) == {subtitle.region.id, b_region.id}

    before_subtitles = core.onscreen_subtitles(a.id)
    before_translation = core.translation(a.id, source=ONSCREEN)
    before_reviewed = core.onscreen_translation_reviewed_lines(a.id)
    before_tr_queue = [e for e in core.translation_queue() if e.video_id == a.id and e.source == ONSCREEN]
    before_speech_queue = [e for e in core.subtitle_queue(kind=TRANSCRIPTION) if e.video_id == a.id]
    assert before_translation is not None and before_reviewed and before_tr_queue and before_speech_queue

    with pytest.raises(ValueError):
        core.exclude_video(999999)
    assert checkpoint_region_ids(core) == {subtitle.region.id, b_region.id}

    core.exclude_video(a.id)
    assert checkpoint_region_ids(core) == {b_region.id}
    assert [e for e in core.subtitle_queue(kind=ONSCREEN_SUBTITLE) if e.video_id == a.id] == []
    assert review_range_count(core, a.id) == 0
    assert hidden_entries(core, a.id) == []
    assert core.onscreen_subtitles(a.id) == before_subtitles
    assert core.translation(a.id, source=ONSCREEN) == before_translation
    assert core.onscreen_translation_reviewed_lines(a.id) == before_reviewed
    assert [e for e in core.translation_queue() if e.video_id == a.id and e.source == ONSCREEN] == before_tr_queue
    assert [e for e in core.subtitle_queue(kind=TRANSCRIPTION) if e.video_id == a.id] == before_speech_queue

    core.restore_video(a.id)
    core.remove_from_subtitle_queue(b.id, kind=ONSCREEN_SUBTITLE)
    forget(media)
    core.request_onscreen_subtitle_range(subtitle.region.id, 10, 94)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == [(BAND, 10, 94, 0)]


def test_exclude_forgets_deleted_failed_reading_outcome_but_keeps_finished_or_translation_outcomes(tmp_path):
    from my_video_manager.core import AppCore
    from my_video_manager.translation import TranslationError
    from test_onscreen_subtitles import FakeMedia, FakeOcr, NOW
    from test_onscreen_translation import Translator

    folder = tmp_path / "영상"
    folder.mkdir()
    for name in ("a", "b", "c", "d"):
        (folder / f"{name}.mkv").write_bytes(name.encode())
    media, ocr, translator = FakeMedia(), FakeOcr(("en",)), Translator()
    media.captions = CAPTIONS
    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, translator=translator,
                   database=tmp_path / "data/library.sqlite3")
    core.add_watched_folder(folder)
    core.scan()
    a, b, c, d = core.videos()

    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    media.error_at = 300
    assert core.process_next_onscreen_subtitle().state == "failed"
    media.error_at = None
    core.exclude_video(a.id)
    assert hidden_entries(core, a.id) == []
    assert all(item.video_id != a.id for item in core.subtitle_queue_items())

    core.set_onscreen_subtitle_regions(b.id, [(BAND, "en")])
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert core.process_next_translation().state == "completed"
    completion = core.take_subtitle_queue_completion()
    assert (completion.completed, completion.failed) == (1, 0)
    assert [item.video_id for item in core.subtitle_queue_items()] == [b.id]

    core.set_onscreen_subtitle_regions(c.id, [(BAND, "en")])
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert core.process_next_translation().state == "completed"
    core.exclude_video(c.id)
    assert any(item.video_id == c.id and item.state == "completed" for item in core.subtitle_queue_items())
    completion = core.take_subtitle_queue_completion()
    assert (completion.completed, completion.failed) == (1, 0)

    core.set_onscreen_subtitle_regions(d.id, [(BAND, "en")])
    assert core.process_next_onscreen_subtitle().state == "completed"
    translator.action = lambda *_: (_ for _ in ()).throw(TranslationError("other", "번역 실패"))
    assert core.process_next_translation().state == "failed"
    translator.action = None
    core.exclude_video(d.id)
    assert any(item.video_id == d.id and item.state == "failed" for item in core.subtitle_queue_items())
    completion = core.take_subtitle_queue_completion()
    assert (completion.completed, completion.failed) == (0, 1)


@pytest.mark.parametrize("action", ["remove", "exclude"])
def test_error_after_remove_or_exclude_during_reading_is_not_counted_as_failed(tmp_path, action):
    from my_video_manager.core import AppCore
    from test_onscreen_subtitles import FakeMedia, FakeOcr, NOW
    from test_onscreen_translation import Translator

    folder = tmp_path / "영상"
    folder.mkdir()
    for name in ("a", "b"):
        (folder / f"{name}.mkv").write_bytes(name.encode())
    media, ocr = FakeMedia(), FakeOcr(("en",))
    media.captions = CAPTIONS
    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, translator=Translator(),
                   database=tmp_path / "data/library.sqlite3")
    core.add_watched_folder(folder)
    core.scan()
    a, b = core.videos()

    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])

    def drop_then_fail(index):
        if index == 10:
            if action == "remove":
                core.remove_from_subtitle_queue(a.id, kind=ONSCREEN_SUBTITLE)
            else:
                core.exclude_video(a.id)
            raise RuntimeError("interrupted by external error")

    media.hook = drop_then_fail
    result = core.process_next_onscreen_subtitle()
    media.hook = None
    assert result.state != "failed"
    assert all(item.video_id != a.id for item in core.subtitle_queue_items())

    core.set_onscreen_subtitle_regions(b.id, [(BAND, "en")])
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert core.process_next_translation().state == "completed"
    completion = core.take_subtitle_queue_completion()
    assert (completion.completed, completion.failed) == (1, 0)
    assert [item.video_id for item in core.subtitle_queue_items()] == [b.id]


def test_completed_checkpoint_regions_report_monotonic_progress_and_resumed_immediately(setup, monkeypatch):
    core, media, ocr, (a, b) = setup
    media.captions = CAPTIONS
    real_merge = onscreen_subtitles.merge_samples

    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en"), (TOP, "en")])
    core = interrupt(core, media, ocr, 10, region=TOP)
    seen = []

    def spy_merge(*args, **kwargs):
        entry = core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0]
        seen.append(("merge", entry.progress, entry.resumed))
        return real_merge(*args, **kwargs)

    region_frames = media.region_frames

    def spy_frames(*args, **kwargs):
        entry = core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0]
        seen.append(("frames", entry.progress, entry.resumed))
        yield from region_frames(*args, **kwargs)

    monkeypatch.setattr(onscreen_subtitles, "merge_samples", spy_merge)
    media.region_frames = spy_frames
    try:
        assert core.process_next_onscreen_subtitle().state == "completed"
    finally:
        media.region_frames = region_frames
    assert seen == [("merge", 0.5, True), ("frames", 0.5, True), ("merge", 0.99, True)]

    monkeypatch.undo()
    core.set_onscreen_subtitle_regions(b.id, [(BAND, "en"), (TOP, "en")])
    merges = 0

    def crash_before_commit(*args, **kwargs):
        nonlocal merges
        merges += 1
        if merges == 2:
            raise KeyboardInterrupt
        return real_merge(*args, **kwargs)

    monkeypatch.setattr(onscreen_subtitles, "merge_samples", crash_before_commit)
    with pytest.raises(KeyboardInterrupt):
        core.process_next_onscreen_subtitle()
    monkeypatch.undo()
    forget(media)
    core = reopen(core, media, ocr)
    assert core.onscreen_subtitles(b.id) == ()

    all_done_seen = []

    def spy_all_done(*args, **kwargs):
        entry = core.subtitle_queue(kind=ONSCREEN_SUBTITLE)[0]
        all_done_seen.append((entry.progress, entry.resumed))
        return real_merge(*args, **kwargs)

    monkeypatch.setattr(onscreen_subtitles, "merge_samples", spy_all_done)
    assert core.process_next_onscreen_subtitle().state == "completed"
    assert reads(media) == []
    assert all_done_seen == [(0.5, True), (0.99, True)]

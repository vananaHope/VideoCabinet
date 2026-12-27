"""화면 자막: 가짜 미디어(영역 이미지 순서열)와 가짜 OCR 엔진을 끼운 실제 DB·대기열의 공개 동작."""
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import shutil

import pytest

from legacy_schema import replace_with_frozen
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.library import LIBRARY_DB_VERSION
from my_video_manager.onscreen_subtitles import (NO_TEXT_NOTICE, OcrLanguageUnavailable, RegionEdit, RegionImage,
                                                 RegionRect, SAMPLES_PER_SECOND, images_similar)
from my_video_manager.subtitle_queue_kind import ONSCREEN_SUBTITLE, TRANSCRIPTION
from test_backup import apply


NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)
BAND = RegionRect(0.1, 0.75, 0.8, 0.2)
WIDTH, HEIGHT = 16, 4


# 그림 → 그 그림에 보이는 글자. 가짜 OCR 엔진이 이 대응으로 읽는다.
SHOWN = {}


def image(text):
    """글자마다 화소가 크게 다른 영역 이미지(글자의 해시로 칠함). 빈 글자는 검은 그림이다."""
    pixels = hashlib.shake_256(text.encode()).digest(WIDTH * HEIGHT) if text else bytes(WIDTH * HEIGHT)
    SHOWN[pixels] = text
    return RegionImage(WIDTH, HEIGHT, pixels)


class FakeMedia:
    """영상 시각마다 그때 보이는 자막의 영역 이미지를 내보낸다."""

    def __init__(self, duration=100.0):
        self.duration = duration
        self.captions = ()  # (보이기 시작, 사라짐, 글자)
        self.captions_by_region = {}  # 영역 → 그 영역의 captions. 없는 영역은 captions를 쓴다.
        self.misread = {}  # 장 번호 → 다르게 읽히는 글자(잡음)
        self.hook = None  # 장마다 부르는 함수(장 번호)
        self.error_at = None  # 이 장 번호(영상 처음부터 센다)에서 읽기 실패
        self.calls = []
        self.intervals = []  # (영역, 시작, 끝). 구간 없이 읽으면 시작·끝이 None이다.
        self.skipped = []  # 읽기마다 이어 읽느라 건너뛴 장 수

    def read(self, path):
        return MediaInfo(self.duration, "matroska", 1280, 720)

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")

    def region_frames(self, path, region, *, fps, cancellation, start=None, end=None, skip=0):
        self.calls.append((Path(path), region, fps))
        self.intervals.append((region, start, end))
        self.skipped.append(skip)
        first, last = round((start or 0) * fps), round((self.duration if end is None else end) * fps)
        for index in range(first + skip, last):
            if cancellation.is_set():
                return
            if self.error_at == index:
                raise RuntimeError("Invalid data found when processing input")
            if self.hook:
                self.hook(index)
            seconds = index / fps
            captions = self.captions_by_region.get(region, self.captions)
            text = self.misread.get(index) or next((t for start, end, t in captions if start <= seconds < end), "")
            yield seconds, image(text)


class FakeOcr:
    def __init__(self, languages=("en",)):
        self.languages = set(languages)
        self.version = "fake 1"
        self.calls = 0
        self.readings = set()  # (읽은 글자, 읽을 언어)

    def language_available(self, language):
        return language in self.languages

    def missing_language_guidance(self, language):
        return f"{language} 언어 팩을 설치하세요."

    def engine_version(self):
        return self.version

    def read_text(self, image, language):
        self.calls += 1
        self.readings.add((SHOWN[image.pixels], language))
        return "  " + SHOWN[image.pixels] + " \n"  # 정규화를 거쳐 저장되는지도 본다.


@pytest.fixture
def setup(tmp_path):
    folder = tmp_path / "영상"
    folder.mkdir()
    for name in ("a", "b"):
        (folder / f"{name}.mkv").write_bytes(name.encode())
    media, ocr = FakeMedia(), FakeOcr()
    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, database=tmp_path / "data/library.sqlite3")
    core.add_watched_folder(folder)
    core.scan()
    return core, media, ocr, core.videos()


def reopen(core, media, ocr):
    return AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, database=core.database)


def lines(core, video_id):
    return [(line.start, line.end, line.text) for subtitle in core.onscreen_subtitles(video_id)
            for line in subtitle.lines]


def test_update_asks_only_while_a_screen_subtitle_is_being_read(setup):
    core, media, _, (a, b) = setup
    for video in (a, b):
        core.set_onscreen_subtitle_regions(video.id, [(BAND, 'en')])
    queued = core.busy_reasons_for_update()
    during = []
    def inspect_first_frame(index):
        if index == 0:
            during.append(core.busy_reasons_for_update())

    media.hook = inspect_first_frame
    assert core.process_next_onscreen_subtitle().state == 'completed'
    reading, = during
    assert reading.blocking == (ONSCREEN_SUBTITLE,)
    assert reading.waiting_onscreen == 1 and reading.waiting_transcriptions == 0
    assert queued.blocking == () and queued.waiting_onscreen == 2
    after = core.busy_reasons_for_update()
    assert after.blocking == () and after.waiting_onscreen == 1


def test_same_text_frames_merge_into_lines_within_quarter_second_and_survive_restart(setup):
    from test_onscreen_translation import Translator
    core, media, ocr, (a, _) = setup
    shown = ((1.1, 2.9, "Hello"), (4.3, 6.05, "World"))
    media.captions = shown
    entry = core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    assert (entry.state, entry.queue_kind) == ("queued", ONSCREEN_SUBTITLE)
    item, = core.subtitle_queue_items()
    assert (item.queue_kind, item.task_label, item.state) == (ONSCREEN_SUBTITLE, "화면 자막", "queued")

    result = core.process_next_onscreen_subtitle()
    assert (result.state, result.line_count) == ("completed", 2)
    saved = lines(core, a.id)
    assert [text for _, _, text in saved] == ["Hello", "World"]
    for (start, end, _), (visible, hidden, _) in zip(saved, shown):
        assert abs(start - visible) <= 1 / SAMPLES_PER_SECOND and abs(end - hidden) <= 1 / SAMPLES_PER_SECOND
    assert media.calls == [(a.locations[0].path, BAND, SAMPLES_PER_SECOND)]
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()
    item, = core.subtitle_queue_items()
    assert (item.state, item.task_label, item.error) == ("queued", "화면 번역", None)
    assert core.take_subtitle_queue_completion() is None  # 자동 요청한 화면 번역까지 끝나야 알린다.

    core = AppCore(media=media, clock=lambda: NOW, ocr_engine=ocr, database=core.database, translator=Translator())
    region, = core.onscreen_subtitle_regions(a.id)
    assert (region.rect, region.language) == (BAND, "en")
    assert lines(core, a.id) == saved
    assert core.process_next_translation().state == 'completed'
    item, = core.subtitle_queue_items()
    assert (item.state, item.task_label, item.error) == ('completed', '화면 번역', '화면 자막 2줄')


def test_unchanged_frames_reuse_the_previous_reading(setup):
    core, media, ocr, (a, _) = setup
    media.captions = ((1, 3, "Hello"), (4, 6, "World"))
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    # 400장 가운데 그림이 바뀐 다섯 번(빈 화면 → Hello → 빈 화면 → World → 빈 화면)만 읽는다.
    assert ocr.calls == 5
    assert [text for _, _, text in lines(core, a.id)] == ["Hello", "World"]


@pytest.mark.parametrize("changed,similar", [(0, True), (1, True), (2, True), (3, False), (40, False)])
def test_compression_noise_is_the_same_picture_but_new_strokes_are_not(changed, similar):
    """200×50 영역: 압축 잡음 같은 작은 밝기 변화는 같은 그림이고, 크게 바뀐 화소가 1/5000(2개)을 넘으면 다르다."""
    base = bytes((index * 7) % 200 for index in range(200 * 50))
    noisy = bytearray(value + (index % 21) for index, value in enumerate(base))  # 모든 화소 +0~20
    for index in range(changed):
        noisy[index * 97] = (noisy[index * 97] + 128) % 256
    assert images_similar(RegionImage(200, 50, base), RegionImage(200, 50, bytes(noisy))) is similar


@pytest.mark.parametrize("noise,expected", [
    (1, ["Hello"]), (2, ["Hello"]), (3, ["Hello", "Hell0", "Hello"])])
def test_one_or_two_misread_frames_between_the_same_text_are_bridged(setup, noise, expected):
    core, media, _, (a, _) = setup
    media.captions = ((1, 5, "Hello"),)
    media.misread = {12 + index: "Hell0" for index in range(noise)}
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    saved = lines(core, a.id)
    assert [text for _, _, text in saved] == expected
    assert (saved[0][0], saved[-1][1]) == (1, 5)


def test_neighbouring_readings_of_almost_the_same_text_are_one_line(setup):
    core, media, _, (a, _) = setup
    # 실제 Windows OCR에서 본 경우: 자막이 처음 보인 세 장만 글자 하나를 빠뜨리고 읽었다.
    media.captions = ((2, 4, "Round 1"), (4, 6, "Round 2"), (17, 21, "Goodbye for now"))
    media.misread = {68: "Goodby for now", 69: "Goodby for now", 70: "Goodby for now", 73: "Goodbye for n0w"}
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    assert lines(core, a.id) == [(2, 4, "Round 1"), (4, 6, "Round 2"), (17, 21, "Goodbye for now")]


def test_same_text_on_both_sides_of_a_long_misread_is_one_line(setup):
    core, media, _, (a, _) = setup
    # 0–2초 바른 글자, 2–2.75초(3장) 오인식, 다시 바른 글자 5초까지: 흔들림을 흡수한 뒤 같은 글자끼리 잇는다.
    media.captions = ((1, 5, "Goodbye for now"),)
    media.misread = {8: "Goodby for now", 9: "Goodby for now", 10: "Goodby for now"}
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    assert lines(core, a.id) == [(1, 5, "Goodbye for now")]


def test_long_lasting_similar_captions_stay_separate_lines(setup):
    core, media, _, (a, _) = setup
    # 거의 같은 글자라도 각각 충분히 오래 보였으면 OCR 흔들림이 아니라 다른 자막이다.
    media.captions = ((1, 4, "Player 1 wins"), (4, 7, "Player 2 wins"))
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    assert lines(core, a.id) == [(1, 4, "Player 1 wins"), (4, 7, "Player 2 wins")]


@pytest.mark.parametrize("frames,kept", [(2, False), (3, True)])
def test_very_short_lines_are_dropped(setup, frames, kept):
    core, media, _, (a, _) = setup
    # 앞뒤 글자가 달라 잡음 잇기가 적용되지 않는 사이에 잠깐 보인 줄이다.
    flash = (2, 2 + frames / SAMPLES_PER_SECOND, "Flash")
    media.captions = ((1, 2, "Before"), flash, (flash[1], 4, "After"))
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    assert lines(core, a.id) == [(1, 2, "Before"), *([flash] if kept else []), (flash[1], 4, "After")]


def test_no_text_is_a_completed_result_not_a_failure(setup):
    core, media, _, (a, _) = setup
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    result = core.process_next_onscreen_subtitle()
    assert (result.state, result.no_text, result.error) == ("completed", True, None)
    subtitle, = core.onscreen_subtitles(a.id)
    assert subtitle.no_text
    item, = core.subtitle_queue_items()
    assert (item.state, item.error) == ("completed", NO_TEXT_NOTICE)
    assert core.take_subtitle_queue_completion() == (0, 0, 0, 1)


def test_missing_language_pack_warns_and_changes_nothing(setup):
    core, media, ocr, (a, _) = setup
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    before = (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id))
    assert not core.onscreen_language_available("ja")
    with pytest.raises(OcrLanguageUnavailable, match="일본어.*ja 언어 팩을 설치하세요"):
        core.set_onscreen_subtitle_regions(a.id, [(RegionRect(0, 0, 0.5, 0.2), "ja")])
    with pytest.raises(ValueError, match="한국어"):
        core.set_onscreen_subtitle_regions(a.id, [(BAND, "ko")])
    assert (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id)) == before
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()


def test_language_pack_removed_after_request_fails_with_guidance_and_retries(setup):
    core, media, ocr, (a, _) = setup
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    ocr.languages.clear()
    result = core.process_next_onscreen_subtitle()
    assert result.state == "failed" and "en 언어 팩을 설치하세요" in result.error_detail
    ocr.languages.add("en")
    assert core.retry_failed_subtitles(kind=ONSCREEN_SUBTITLE).retried == 1
    assert core.process_next_onscreen_subtitle().state == "completed"


def test_direct_request_precedes_automatic_targets_and_kinds_queue_separately(setup):
    core, media, _, (a, b) = setup
    core.request_automatic_subtitles(b.id)
    core.request_automatic_subtitles(a.id)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    assert [(e.video_id, e.queue_kind) for e in core.subtitle_queue(kind=None)] == [
        (a.id, ONSCREEN_SUBTITLE), (b.id, TRANSCRIPTION), (a.id, TRANSCRIPTION)]
    assert [(i.video_id, i.task_label) for i in core.subtitle_queue_items()] == [
        (a.id, "화면 자막"), (b.id, "받아쓰기"), (a.id, "받아쓰기")]


def test_stopping_returns_the_job_to_the_queue_and_resume_reads_again(setup):
    core, media, ocr, (a, _) = setup
    media.captions = ((1, 3, "Hello"),)
    media.hook = lambda index: index == 5 and core.stop_onscreen_subtitle_processing()
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    assert core.process_next_onscreen_subtitle().state == "queued"
    assert [e.state for e in core.subtitle_queue(kind=ONSCREEN_SUBTITLE)] == ["queued"]
    assert core.onscreen_subtitles(a.id) == ()
    assert core.process_next_onscreen_subtitle() is None  # 멈춘 동안에는 다시 시작하지 않는다.
    media.hook = None
    core.resume_subtitle_processing()
    assert core.process_next_onscreen_subtitle().line_count == 1


def test_removing_during_reading_cancels_without_saving(setup):
    core, media, _, (a, _) = setup
    media.captions = ((1, 3, "Hello"),)
    media.hook = lambda index: index == 5 and core.remove_from_subtitle_queue(a.id, kind=ONSCREEN_SUBTITLE)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()
    assert core.onscreen_subtitles(a.id) == ()
    assert core.subtitle_queue_items() == ()


def test_failure_shows_reason_and_retry_reads_again(setup):
    core, media, _, (a, _) = setup
    media.captions = ((1, 3, "Hello"),)
    media.error_at = 3
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    result = core.process_next_onscreen_subtitle()
    assert result.state == "failed" and result.retry_guidance
    item, = core.subtitle_queue_items()
    assert (item.state, item.error) == ("failed", "Invalid data found when processing input")
    assert core.take_subtitle_queue_completion() == (0, 1, 0, 0)
    assert core.process_next_onscreen_subtitle() is None  # 실패는 저절로 다시 읽지 않는다.
    media.error_at = None
    assert core.retry_failed_subtitles(kind=ONSCREEN_SUBTITLE).retried == 1
    assert core.process_next_onscreen_subtitle().line_count == 1


def test_interrupted_reading_returns_to_queued_after_restart(setup):
    core, media, ocr, (a, _) = setup

    def crash(index):
        if index == 2:
            raise KeyboardInterrupt

    media.captions, media.hook = ((1, 3, "Hello"),), crash
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    with pytest.raises(KeyboardInterrupt):
        core.process_next_onscreen_subtitle()
    media.hook = None
    core = reopen(core, media, ocr)
    assert [e.state for e in core.subtitle_queue(kind=ONSCREEN_SUBTITLE)] == ["queued"]
    assert core.process_next_onscreen_subtitle().line_count == 1


def test_missing_file_fails_like_transcription_and_retry_is_skipped(setup):
    core, media, _, (a, _) = setup
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    a.locations[0].path.unlink()
    assert core.process_next_onscreen_subtitle().state == "failed"
    result = core.retry_failed_subtitles(kind=ONSCREEN_SUBTITLE)
    assert (result.retried, [s.queue_kind for s in result.skipped]) == (0, [ONSCREEN_SUBTITLE])
    with pytest.raises(ValueError):
        core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])


def test_new_region_replaces_the_old_region_and_its_lines(setup):
    core, media, _, (a, b) = setup
    media.captions = ((1, 3, "Hello"),)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.set_onscreen_subtitle_regions(b.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    core.process_next_onscreen_subtitle()
    old, = core.onscreen_subtitles(a.id)
    other = core.onscreen_subtitles(b.id)
    top = RegionRect(0.6, 0.02, 0.38, 0.1)
    core.set_onscreen_subtitle_regions(a.id, [(top, "en")])
    region, = core.onscreen_subtitle_regions(a.id)
    assert region.rect == top and core.onscreen_subtitles(a.id) == ()
    media.captions = ((2, 4, "Corner"),)
    core.process_next_onscreen_subtitle()
    new, = core.onscreen_subtitles(a.id)
    assert [line.text for line in new.lines] == ["Corner"]
    assert new.id != old.id and {line.id for line in new.lines}.isdisjoint(line.id for line in old.lines)
    assert core.onscreen_subtitles(b.id) == other


@pytest.mark.parametrize("rect", [(0.5, 0.5, 0.6, 0.2), (-0.1, 0, 0.5, 0.5), (0, 0, 0.005, 0.5),
                                  (0, 0, float("nan"), 0.5)])
def test_region_outside_the_frame_or_too_small_is_rejected(rect):
    with pytest.raises(ValueError):
        RegionRect(*rect)


def test_region_and_lines_follow_video_content_when_moved_or_copied(setup, tmp_path):
    core, media, ocr, (a, _) = setup
    media.captions = ((1, 3, "Hello"),)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    expected = (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id))
    elsewhere = tmp_path / "옮긴 곳"
    elsewhere.mkdir()
    copy = shutil.copy2(a.locations[0].path, elsewhere / "복사본.mkv")
    core.add_file(Path(copy))
    a.locations[0].path.unlink()
    core.scan()
    video = core.video(a.id)
    assert [location.path for location in video.locations] == [Path(copy).resolve()]
    assert (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id)) == expected
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    assert media.calls[-1][0] == Path(copy).resolve()


def test_backup_restore_round_trip_keeps_regions_and_lines(setup, tmp_path):
    core, media, ocr, (a, _) = setup
    media.captions = ((1, 3, "Hello"),)
    core.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    core.process_next_onscreen_subtitle()
    expected = (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id))
    archive = core.create_backup(tmp_path / "onscreen.zip").path
    media.captions = ((5, 7, "Changed"),)
    core.set_onscreen_subtitle_regions(a.id, [(RegionRect(0, 0, 0.5, 0.2), "en")])
    core.process_next_onscreen_subtitle()
    core.request_backup_restore(archive)
    assert apply(core.database).status == "applied"
    restored = reopen(core, media, ocr)
    assert (restored.onscreen_subtitle_regions(a.id), restored.onscreen_subtitles(a.id)) == expected


def test_v7_library_migrates_with_automatic_backup_and_accepts_regions(setup):
    core, media, ocr, (a, _) = setup
    core.request_subtitles(a.id)
    replace_with_frozen(core.database, 7)
    migrated = reopen(core, media, ocr)
    automatic, = migrated.automatic_backups()
    assert migrated.inspect_backup(automatic).db_version == 7
    assert [e.video_id for e in migrated.subtitle_queue()] == [a.id]
    media.captions = ((1, 3, "Hello"),)
    migrated.set_onscreen_subtitle_regions(a.id, [(BAND, "en")])
    assert migrated.process_next_onscreen_subtitle().line_count == 1
    assert migrated.create_backup(core.database.parent / "after.zip").metadata.db_version == LIBRARY_DB_VERSION


# #283 한 영상의 화면 자막 영역 여러 개: 영역 하나씩 더하기·고치기·지우기.
TOP = RegionRect(0.6, 0.02, 0.38, 0.1)


def read_bottom_and_top(core, media, ocr, video_id):
    """아래 자막 띠(영어)와 위 코너 제목(일본어) 두 영역을 하나씩 더해 읽는다."""
    ocr.languages.add("ja")
    media.captions_by_region = {BAND: ((1, 3, "Bottom band"), (10, 12, "Bottom again")),
                                TOP: ((5, 7, "Corner title"),)}
    core.add_onscreen_subtitle_region(video_id, BAND, "en")
    core.add_onscreen_subtitle_region(video_id, TOP, "ja")
    assert core.process_next_onscreen_subtitle().state == "completed"
    return core.onscreen_subtitles(video_id)


def texts(subtitles):
    return [(s.region.rect, [line.text for line in s.lines]) for s in subtitles]


def test_each_added_region_gets_its_own_lines_read_in_its_own_language(setup):
    core, media, ocr, (a, b) = setup
    ocr.languages.add("ja")
    media.captions_by_region = {BAND: ((1, 3, "Bottom band"),), TOP: ((5, 7, "Corner title"),)}
    first = core.add_onscreen_subtitle_region(a.id, BAND, "en")
    second = core.add_onscreen_subtitle_region(a.id, TOP, "ja")
    assert (first.state, second.state, second.queue_kind) == ("queued", "queued", ONSCREEN_SUBTITLE)
    # 대기열 항목은 (영상, 작업 종류) 하나다. 영역마다 줄을 서지 않는다.
    assert [e.video_id for e in core.subtitle_queue(kind=ONSCREEN_SUBTITLE)] == [a.id]
    assert [(r.rect, r.language) for r in core.onscreen_subtitle_regions(a.id)] == [(BAND, "en"), (TOP, "ja")]
    assert core.process_next_onscreen_subtitle().line_count == 2
    # 아래 자막 띠와 코너 제목이 한 줄로 섞이지 않는다.
    assert texts(core.onscreen_subtitles(a.id)) == [(BAND, ["Bottom band"]), (TOP, ["Corner title"])]
    assert {("Bottom band", "en"), ("Corner title", "ja")} <= ocr.readings
    assert not {("Bottom band", "ja"), ("Corner title", "en")} & ocr.readings
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()
    assert core.onscreen_subtitle_regions(b.id) == ()


def test_adding_a_region_reads_only_the_new_region(setup):
    core, media, ocr, (a, _) = setup
    media.captions_by_region = {BAND: ((1, 3, "Bottom band"),), TOP: ((5, 7, "Corner title"),)}
    core.add_onscreen_subtitle_region(a.id, BAND, "en")
    core.process_next_onscreen_subtitle()
    bottom, = core.onscreen_subtitles(a.id)
    media.calls.clear()
    core.add_onscreen_subtitle_region(a.id, TOP, "en")
    assert core.onscreen_subtitles(a.id) == (bottom,)
    core.process_next_onscreen_subtitle()
    assert [region for _, region, _ in media.calls] == [TOP]
    assert core.onscreen_subtitles(a.id)[0] == bottom
    assert texts(core.onscreen_subtitles(a.id)) == [(BAND, ["Bottom band"]), (TOP, ["Corner title"])]


@pytest.mark.parametrize("change", ["move", "language"])
def test_updating_one_region_rereads_only_that_region(setup, change):
    core, media, ocr, (a, _) = setup
    bottom, top = read_bottom_and_top(core, media, ocr, a.id)
    moved = RegionRect(0.1, 0.55, 0.8, 0.2) if change == "move" else TOP
    language = "en" if change == "language" else "ja"
    media.captions_by_region[moved] = ((20, 22, "Changed corner"),)
    entry = core.update_onscreen_subtitle_region(top.region.id, moved, language, mode=RegionEdit.REBUILD)
    assert (entry.video_id, entry.state) == (a.id, "queued")
    # 고친 영역은 같은 영역으로 남고, 화면 자막은 다시 읽을 때까지 없다. 다른 영역은 그대로다.
    assert [(r.id, r.rect, r.language) for r in core.onscreen_subtitle_regions(a.id)] == [
        (bottom.region.id, BAND, "en"), (top.region.id, moved, language)]
    assert core.onscreen_subtitles(a.id) == (bottom,)
    media.calls.clear()
    ocr.readings.clear()
    assert core.process_next_onscreen_subtitle().line_count == 1
    assert [region for _, region, _ in media.calls] == [moved]
    assert ocr.readings == {("Changed corner", language), ("", language)}
    again_bottom, new_top = core.onscreen_subtitles(a.id)
    assert again_bottom == bottom
    assert [line.text for line in new_top.lines] == ["Changed corner"] and new_top.id != top.id


def test_updating_or_adding_with_an_unreadable_language_changes_nothing(setup):
    core, media, ocr, (a, _) = setup
    bottom, top = read_bottom_and_top(core, media, ocr, a.id)
    before = (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id))
    with pytest.raises(OcrLanguageUnavailable, match="ru 언어 팩을 설치하세요"):
        core.update_onscreen_subtitle_region(top.region.id, BAND, "ru", mode=RegionEdit.REBUILD)
    with pytest.raises(ValueError, match="한국어"):
        core.add_onscreen_subtitle_region(a.id, TOP, "ko")
    assert (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id)) == before
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()


def test_deleting_one_region_removes_only_its_lines_even_after_restart(setup):
    core, media, ocr, (a, _) = setup
    bottom, top = read_bottom_and_top(core, media, ocr, a.id)
    core.delete_onscreen_subtitle_region(bottom.region.id)
    assert core.onscreen_subtitle_regions(a.id) == (top.region,)
    assert core.onscreen_subtitles(a.id) == (top,)
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()
    reopened = reopen(core, media, ocr)
    assert reopened.onscreen_subtitles(a.id) == (top,)
    with pytest.raises(ValueError):
        reopened.delete_onscreen_subtitle_region(bottom.region.id)
    with pytest.raises(ValueError):
        reopened.update_onscreen_subtitle_region(bottom.region.id, BAND, "en", mode=RegionEdit.REBUILD)
    reopened.delete_onscreen_subtitle_region(top.region.id)
    assert reopened.onscreen_subtitle_regions(a.id) == () and reopened.onscreen_subtitles(a.id) == ()


def test_deleting_a_waiting_region_keeps_the_queue_only_while_other_regions_wait(setup):
    core, media, ocr, (a, _) = setup
    media.captions_by_region = {BAND: ((1, 3, "Bottom band"),), TOP: ((5, 7, "Corner title"),)}
    core.add_onscreen_subtitle_region(a.id, BAND, "en")
    core.add_onscreen_subtitle_region(a.id, TOP, "en")
    _, top = core.onscreen_subtitle_regions(a.id)
    core.delete_onscreen_subtitle_region(top.id)
    assert [e.state for e in core.subtitle_queue(kind=ONSCREEN_SUBTITLE)] == ["queued"]
    core.process_next_onscreen_subtitle()
    assert texts(core.onscreen_subtitles(a.id)) == [(BAND, ["Bottom band"])]
    core.add_onscreen_subtitle_region(a.id, TOP, "en")
    waiting = core.onscreen_subtitle_regions(a.id)[1]
    core.delete_onscreen_subtitle_region(waiting.id)
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()
    # 남은 아래 자막 띠의 화면 번역 단계만 대기열에 보인다.
    assert [(i.task_label, i.state) for i in core.subtitle_queue_items()] == [("화면 번역", "queued")]


@pytest.mark.parametrize("change", ["update", "delete"])
def test_changing_a_region_while_it_is_read_discards_that_reading(setup, change):
    core, media, ocr, (a, _) = setup
    media.captions_by_region = {BAND: ((1, 3, "Bottom band"),), TOP: ((5, 7, "Corner title"),)}
    core.add_onscreen_subtitle_region(a.id, BAND, "en")
    core.add_onscreen_subtitle_region(a.id, TOP, "en")
    _, top = core.onscreen_subtitle_regions(a.id)
    moved = RegionRect(0.1, 0.55, 0.8, 0.2)
    media.captions_by_region[moved] = ((20, 22, "Moved corner"),)

    def edit(index):
        if index == 5 and len(media.calls) == 2:  # 두 번째 영역(코너)을 읽는 중
            media.hook = None
            if change == "update":
                core.update_onscreen_subtitle_region(top.id, moved, "en", mode=RegionEdit.REBUILD)
            else:
                core.delete_onscreen_subtitle_region(top.id)
    media.hook = edit
    core.process_next_onscreen_subtitle()
    assert core.onscreen_subtitles(a.id) == ()
    assert [e.state for e in core.subtitle_queue(kind=ONSCREEN_SUBTITLE)] == ["queued"]
    core.process_next_onscreen_subtitle()
    assert texts(core.onscreen_subtitles(a.id)) == [(BAND, ["Bottom band"])] + (
        [(moved, ["Moved corner"])] if change == "update" else [])


@pytest.mark.parametrize("change", ["update", "delete"])
def test_a_change_that_saw_an_outdated_reviewed_count_is_refused_without_changing_anything(setup, change):
    from my_video_manager.onscreen_subtitles import OnScreenRegionChanged
    core, media, ocr, (a, _) = setup
    media.captions = ((1, 3, "Hello"),)
    core.add_onscreen_subtitle_region(a.id, BAND, "en")
    region, = core.onscreen_subtitle_regions(a.id)
    core.process_next_onscreen_subtitle()  # 확인 창이 '아직 화면 자막 없음(None)'을 본 뒤 읽기가 끝났다
    before = (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id), core.subtitle_queue(kind=None))
    apply_change = ((lambda seen: core.update_onscreen_subtitle_region(region.id, TOP, "en", expected_reviewed_line_count=seen, mode=RegionEdit.REBUILD))
                    if change == "update" else
                    (lambda seen: core.delete_onscreen_subtitle_region(region.id, expected_reviewed_line_count=seen)))
    with pytest.raises(OnScreenRegionChanged) as refused:
        apply_change(None)
    assert refused.value.reviewed_line_count == 0
    assert (core.onscreen_subtitle_regions(a.id), core.onscreen_subtitles(a.id), core.subtitle_queue(kind=None)) == before
    apply_change(0)
    assert core.onscreen_subtitles(a.id) == ()
    assert [r.rect for r in core.onscreen_subtitle_regions(a.id)] == ([TOP] if change == "update" else [])


# #285 구간 다시 생성: 그 영역의 줄 경계까지 넓힌 구간만 다시 읽는다.
def test_range_bounds_widen_over_that_regions_lines_and_invalid_ranges_are_rejected(setup):
    core, media, ocr, (a, _) = setup
    top = RegionRect(0.1, 0.02, 0.8, 0.1)
    media.captions_by_region = {BAND: ((10, 12, "Hello"), (12, 14, "World"), (40, 42, "Later")),
                                top: ((9, 15, "Corner"),)}
    core.add_onscreen_subtitle_region(a.id, BAND, "en")
    core.add_onscreen_subtitle_region(a.id, top, "en")
    assert core.process_next_onscreen_subtitle().state == "completed"
    bottom, corner = core.onscreen_subtitles(a.id)
    bounds = core.onscreen_subtitle_range_bounds
    # 경계에 걸친 줄과 그 줄에 이어 걸친 줄까지 넓힌다. 다른 영역의 줄은 넓히지 않는다.
    assert bounds(bottom.region.id, 11.5, 12.5) == (10, 14)
    assert bounds(bottom.region.id, 50, 60) == (50, 60)
    assert bounds(corner.region.id, 11.5, 12.5) == (9, 15)
    for start, end in ((-1, 5), (90, 100.5), (5, 5), (6, 5), (float("nan"), 5), (0, float("inf"))):
        for call in (bounds, core.request_onscreen_subtitle_range):
            with pytest.raises(ValueError):
                call(bottom.region.id, start, end)
    assert core.subtitle_queue(kind=ONSCREEN_SUBTITLE) == ()
    assert core.onscreen_subtitles(a.id) == (bottom, corner)


def test_range_of_a_region_not_read_yet_is_refused(setup):
    core, media, ocr, (a, _) = setup
    core.add_onscreen_subtitle_region(a.id, BAND, "en")
    waiting, = core.onscreen_subtitle_regions(a.id)
    with pytest.raises(ValueError, match="화면 자막"):
        core.request_onscreen_subtitle_range(waiting.id, 0, 10)

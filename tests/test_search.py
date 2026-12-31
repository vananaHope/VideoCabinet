from my_video_manager.translation_source import TRANSCRIPT
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import unicodedata

import pytest

from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.onscreen_subtitles import RegionEdit, RegionRect
from my_video_manager.translation import TranslatedLine
from my_video_manager.search import SEARCH_LIMIT
from my_video_manager.web_search_data import result_data
from test_onscreen_subtitles import BAND
from test_onscreen_translation import read_screen, screen  # noqa: F401
from test_translation import finish


class Media:
    def read(self, path):
        return MediaInfo(100, "matroska")

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


class Transcriber:
    result = TranscriberResult("ko", (
        TranscriptSegment(12.25, 15, "체중이동을 연습하세요"),
        TranscriptSegment(42.5, 45, 'Hello WORLD: 100%_ "quoted"'),
        TranscriptSegment(60, 63, "체중 이동은 천천히"),
    ), model="large-v3")

    def transcribe(self, path, spoken_language, *, cancellation, progress=None):
        return self.result


@pytest.fixture
def library(tmp_path):
    folder = tmp_path / "videos"
    folder.mkdir()
    (folder / "야구 Lesson.mkv").write_bytes(b"one")
    (folder / "other.mp4").write_bytes(b"two")
    transcriber = Transcriber()
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc),
                   database=tmp_path / "data/library.sqlite3", transcriber=transcriber)
    core.add_watched_folder(folder)
    core.scan()
    video = next(v for v in core.videos() if v.title == "야구 Lesson")
    core.request_subtitles(video.id)
    assert core.process_next_subtitle().state == "completed"
    core.prepare_search()
    return core, video, transcriber


def note(core, video_id, text, start=25):
    core.switch_to(video_id, start=start)
    core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
    highlight = core.highlights(video_id)[-1]
    core.playback.end()
    return core.update_highlight(highlight.id, start=start, end=None, note=text)


def test_title_and_filename_include_extension_and_all_locations(library, tmp_path):
    core, video, _ = library
    copy = tmp_path / "videos" / "복사본.MKV"
    copy.write_bytes(b"one")
    core.scan()
    assert {(r.video_id, r.source) for r in core.search("LESSON").results} == {
        (video.id, "title"), (video.id, "filename")}
    assert [(r.video_id, r.text, r.start) for r in core.search("복사본.mkv").results] == [
        (video.id, "복사본.MKV", None)]
    assert core.search("videos").results == ()  # 디렉터리 이름은 파일 이름이 아니다.


def test_video_and_highlight_tags_rename_detach_and_delete(library):
    core, video, _ = library
    h = note(core, video.id, "연습")
    tag = core.add_video_tag(video.id, "태그 검색")
    core.add_highlight_tag(h.id, "태그 검색")
    assert [(r.video_id, r.source, r.start) for r in core.search("태그검색").results] == [(video.id, "tag", None)]
    core.remove_video_tag(video.id, tag.id)
    assert len(core.search("태그검색").results) == 1
    core.rename_tag(tag.id, "새이름")
    assert core.search("태그검색").results == ()
    assert core.search("새이름").results[0].text == "새이름"
    core.remove_highlight_tag(h.id, tag.id)
    assert core.search("새이름").results == ()
    core.add_highlight_tag(h.id, "새이름")
    core.delete_tag(tag.id)
    assert core.search("새이름").results == ()


def test_note_edit_time_change_and_delete_are_immediate(library):
    core, video, _ = library
    h = note(core, video.id, "메모 부분검색")
    result, = core.search("부분 검색").results
    assert (result.video_id, result.source, result.start, result.text) == (video.id, "note", 25, "메모 부분검색")
    core.update_highlight(h.id, start=33.5, end=40, note="바뀐 메모")
    assert core.search("부분검색").results == ()
    assert core.search("바뀐메모").results[0].start == 33.5
    core.delete_highlight(h.id)
    assert core.search("바뀐메모").results == ()


@pytest.mark.parametrize("query", ["체중 이동", "체중이동", "체중", "이동", "중", unicodedata.normalize("NFD", "체중")])
def test_korean_substrings_and_short_queries(library, query):
    core, video, _ = library
    results = core.search(query).results
    assert [(r.video_id, r.title, r.source, r.start) for r in results] == [
        (video.id, video.title, "transcript", 12.25), (video.id, video.title, "transcript", 60)]
    assert results[0].text == "체중이동을 연습하세요"


@pytest.mark.parametrize("query", ["hello world", "WORLD", "OR", "100%_", '"quoted"', "%_", '"', "_"])
def test_english_case_and_punctuation_are_literal(library, query):
    core, video, _ = library
    results = core.search(query).results
    assert len(results) == 1
    assert (results[0].video_id, results[0].start) == (video.id, 42.5)


@pytest.mark.parametrize("query", ["", " \t\n", "존재하지않는문장", "NOT", '" OR *'])
def test_empty_or_unmatched_query_has_no_results(library, query):
    core, _, _ = library
    assert core.search(query).results == ()


def test_subtitle_regeneration_removes_old_lines_and_reopen_preserves_results(library):
    core, video, adapter = library
    note(core, video.id, "저장된 메모")
    adapter.result = TranscriberResult("en", (TranscriptSegment(5.5, 8, "Replacement line"),), model="large-v3")
    core.request_subtitles(video.id)
    assert core.process_next_subtitle().state == "completed"
    assert core.search("체중").results == ()
    result, = core.search("replacement").results
    assert (result.start, result.text, result.source) == (5.5, "Replacement line", "transcript")
    reopened = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=core.database)
    assert reopened.search("replacement").results == (result,)
    assert reopened.search("저장된메모").results == core.search("저장된메모").results


@pytest.mark.parametrize("query, expected", [("체중", 12.25), ("나의메모", 25), ("LESSON", 47), ("야구태그", 47)])
def test_scene_results_start_exactly_and_other_results_resume(library, query, expected):
    core, video, _ = library
    note(core, video.id, "나의 메모")
    core.add_video_tag(video.id, "야구태그")
    core.switch_to(video.id, start=0)
    core.playback.report(50)
    core.playback.end()
    result = core.search(query).results[0]
    assert core.switch_to(result.video_id, start=result.start) == expected
    assert core.playback.position == expected
    core.playback.report(expected + 1)
    core.playback.end()
    assert core.viewings(video.id)[-1].played_seconds == 1


def test_scene_switch_closes_previous_viewing_and_open_highlight(library):
    core, video, _ = library
    other = next(v for v in core.videos() if v.id != video.id)
    core.switch_to(other.id, start=10)
    core.execute_highlight_command(Command(CommandType.RANGE_HIGHLIGHT))
    core.playback.report(20)
    result = core.search("체중").results[0]
    core.switch_to(result.video_id, start=result.start)
    assert core.highlights(other.id)[0].end == 20
    assert core.viewings(other.id)[0].last_position == 20
    assert core.playback.session.video_id == video.id


@pytest.mark.parametrize("start", [-1, 101, float("nan"), float("inf")])
def test_invalid_scene_time_does_not_interrupt_current_playback(library, start):
    core, video, _ = library
    core.switch_to(video.id, start=10)
    with pytest.raises(ValueError):
        core.switch_to(video.id, start=start)
    assert core.playback.position == 10


def test_zero_scene_time_overrides_resume(library):
    core, video, _ = library
    core.switch_to(video.id)
    core.playback.report(50)
    core.playback.end()
    assert core.switch_to(video.id, start=0) == 0


@pytest.mark.parametrize("with_translation", [False, True])
@pytest.mark.parametrize("old_search", [False, True])
def test_pre_search_database_backfills_original_and_translation(tmp_path, with_translation, old_search):
    database = tmp_path / "legacy.sqlite3"
    fixtures = Path(__file__).parent / "fixtures"
    with sqlite3.connect(database) as db:
        db.executescript((fixtures / "search_d692c23.sql").read_text(encoding="utf-8"))
        if with_translation:
            db.executescript((fixtures / "search_f81ea11.sql").read_text(encoding="utf-8"))
        if old_search:
            db.executescript((fixtures / "search_85d4118.sql").read_text(encoding="utf-8"))
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=database)
    # 색인 준비가 아직 시작되지 않아도 구 빌드의 함수 의존 트리거는 교체돼야 한다.
    with sqlite3.connect(database) as db:
        db.execute("UPDATE transcript_lines SET text='Legacy weight shift' WHERE id='legacy-line'")
        db.execute("INSERT INTO transcript_lines VALUES ('before-ready', 'legacy-transcript', 1, 20, 22, 'New before ready')")
    original, = core.search("weightshift").results
    assert (original.source, original.start, original.missing) == ("transcript", 12.5, True)
    assert not core.search("weightshift").truncated
    assert core.search("newbeforeready").results[0].start == 20
    if with_translation:
        translated, = core.search("체중 이동").results
        assert (translated.source, translated.start, translated.title) == ("translation", 12.5, "기존 영상")
    else:
        # 원어 색인이 이미 있는 DB에 구 빌드가 번역을 저장한 뒤 다시 열어도 검색된다.
        with sqlite3.connect(database) as db:
            db.execute("INSERT INTO translation_lines VALUES (?, ?, ?, ?)", ("legacy-line", "뒤늦은 번역", original.video_id, TRANSCRIPT))
        core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=database)
        assert core.search("뒤늦은번역").results[0].source == "translation"
    with sqlite3.connect(database) as db:
        db.execute("UPDATE transcript_lines SET text='Legacy edited' WHERE id='legacy-line'")
    assert core.search("legacyedited").results[0].source == "transcript"


@pytest.mark.parametrize("recursive_triggers", [0, 1])
def test_connections_without_app_functions_can_write_update_and_cascade_delete(library, recursive_triggers):
    core, video, _ = library
    transcript = core.transcript(video.id)
    # 다른 빌드/외부 도구의 연결 계약을 검증한다. 앱 함수는 등록하지 않는다.
    with sqlite3.connect(core.database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"PRAGMA recursive_triggers={recursive_triggers}")
        db.execute("INSERT INTO transcript_lines VALUES (?, ?, ?, ?, ?, ?)",
                   ("external-line", transcript.id, 99, 70, 75, "External phrase"))
        db.execute("INSERT INTO translation_lines VALUES (?, ?, ?, ?)", ("external-line", "외부 번역문", video.id, TRANSCRIPT))
    assert core.search("externalphrase").results[0].start == 70
    assert core.search("외부번역문").results[0].start == 70
    with sqlite3.connect(core.database) as db:
        db.execute("UPDATE transcript_lines SET text=?, start=? WHERE id=?", ("Changed phrase", 71.5, "external-line"))
        db.execute("UPDATE translation_lines SET text=? WHERE line_id=?", ("수정된 번역문", "external-line"))
    assert core.search("externalphrase").results == ()
    assert core.search("외부번역문").results == ()
    assert core.search("changedphrase").results[0].start == 71.5
    assert core.search("수정된번역문").results[0].start == 71.5
    # 텍스트를 건드리지 않고 원어 시각만 바꿔도 양쪽 결과가 즉시 따라간다.
    with sqlite3.connect(core.database) as db:
        db.execute("UPDATE transcript_lines SET start=72 WHERE id='external-line'")
    assert core.search("changedphrase").results[0].start == 72
    assert core.search("수정된번역문").results[0].start == 72
    with sqlite3.connect(core.database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"PRAGMA recursive_triggers={recursive_triggers}")
        db.execute("DELETE FROM transcript_lines WHERE id='external-line'")
    assert core.search("changedphrase").results == ()
    assert core.search("수정된번역문").results == ()


def test_translation_generation_retranslation_and_transcript_replacement(library):
    core, video, transcriber = library

    class Translator:
        text = "번역된 체중 이동"

        def translate(self, lines, language, **kwargs):
            return tuple(TranslatedLine(line.id, self.text) for line in lines)

    translator = Translator()
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=core.database,
                   transcriber=transcriber, translator=translator)
    transcriber.result = TranscriberResult("en", (TranscriptSegment(20, 22, "Weight shift"),), model="large-v3")
    core.request_subtitles(video.id)
    core.process_next_subtitle()
    assert core.process_next_translation().state == "completed"
    result, = core.search("번역된체중").results
    assert (result.source, result.start, result.video_id) == ("translation", 20, video.id)
    assert core.switch_to(result.video_id, start=result.start) == 20
    core.playback.end()
    translator.text = "새로 번역한 줄"
    core.request_translation(video.id)
    assert core.process_next_translation().state == "completed"
    assert not core.search("번역된체중").results
    assert core.search("새로번역한줄").results[0].start == 20
    core.request_subtitles(video.id)
    core.process_next_subtitle()
    assert not core.search("새로번역한줄").results


@pytest.mark.parametrize("count", [499, 500, 501, 5000])
@pytest.mark.parametrize("query", ["이", "체중", "체중 이동"])
def test_result_limit_and_truncation_for_short_and_fts_queries(library, count, query):
    core, video, transcriber = library
    transcriber.result = TranscriberResult("ko", tuple(
        TranscriptSegment(i / 100, i / 100 + 1, f"체중이동 {i}") for i in range(count)), model="large-v3")
    core.request_subtitles(video.id)
    assert core.process_next_subtitle().state == "completed"
    response = core.search(query)
    assert len(response.results) == min(count, 500)
    assert response.truncated == (count > 500)
    assert response == core.search(query)


def test_limit_is_shared_across_scopes(library):
    core, video, transcriber = library
    core.add_video_tag(video.id, "체중")
    note(core, video.id, "체중")
    transcriber.result = TranscriberResult("ko", tuple(
        TranscriptSegment(i / 10, i / 10 + 1, "체중") for i in range(499)), model="large-v3")
    core.request_subtitles(video.id)
    core.process_next_subtitle()
    response = core.search("체중")
    assert len(response.results) == 500 and response.truncated
    assert {r.source for r in response.results} == {"tag", "note", "transcript"}


def test_metadata_results_are_also_bounded(library):
    core, video, _ = library
    for i in range(501):
        core.add_video_tag(video.id, f"공통태그{i}")
    response = core.search("공통태그")
    assert len(response.results) == 500 and response.truncated
    assert all(result.source == "tag" for result in response.results)


def test_missing_and_excluded_state_and_title_changes_follow_library(library):
    core, video, _ = library
    core.rename_video(video.id, "새로운 이름")
    assert core.search("새로운이름").results[0].source == "title"
    assert all(result.source != "title" for result in core.search("Lesson").results)
    video.locations[0].path.unlink()
    core.scan()
    result, = core.search("새로운이름").results
    assert result.missing
    assert core.search("체중").results[0].missing
    core.exclude_video(video.id)
    assert not core.search("새로운이름").results
    assert not core.search("체중").results
    core.restore_video(video.id)
    assert core.search("새로운이름").results[0].missing


@pytest.mark.parametrize("query", ["공통", "공통 자막"])
def test_subtitles_stay_in_video_and_time_order_after_line_edits(library, query):
    core, _, transcriber = library
    transcriber.result = TranscriberResult("en", tuple(
        TranscriptSegment(start, start + 1, "공통 자막 원어") for start in (10, 20, 30)), model="large-v3")
    videos = core.videos()
    for video in reversed(videos):
        core.request_subtitles(video.id)
        core.process_next_subtitle()
        with sqlite3.connect(core.database) as db:
            db.executemany("INSERT INTO translation_lines VALUES (?, ?, ?, ?)",
                           [(line.id, "공통 자막 번역", video.id, TRANSCRIPT) for line in core.transcript(video.id).lines])

    def order():
        return [(r.video_id, r.start, r.source) for r in core.search(query).results]

    expected = sorted((video.id, start, source) for video in videos
                      for start in (10, 20, 30) for source in ("transcript", "translation"))
    assert order() == expected
    first_line = core.transcript(videos[0].id).lines[0]
    with sqlite3.connect(core.database) as db:
        db.execute("UPDATE transcript_lines SET text=? WHERE id=?", ("공통 자막 원어 수정", first_line.id))
        db.execute("UPDATE translation_lines SET text=? WHERE line_id=?", ("공통 자막 번역 수정", first_line.id))
    assert order() == expected
    with sqlite3.connect(core.database) as db:
        db.execute("UPDATE transcript_lines SET start=35, end=36 WHERE id=?", (first_line.id,))
    expected = sorted((vid, 35 if vid == videos[0].id and start == 10 else start, source)
                      for vid, start, source in expected)
    assert order() == expected


def test_prepare_can_run_concurrently_before_search_and_preserves_backfill(library):
    core, _, _ = library
    reopened = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=core.database)
    assert not reopened.search_index_ready
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [executor.submit(reopened.prepare_search) for _ in range(3)]
        for future in futures:
            future.result(timeout=10)
    assert reopened.search_index_ready
    assert reopened.search("체중") == core.search("체중")


def test_bulk_preparation_preserves_existing_results_and_later_external_edits(library):
    core, video, transcriber = library
    other = next(v for v in core.videos() if v.id != video.id)
    transcriber.result = TranscriberResult("ko", tuple(
        TranscriptSegment(i / 200, i / 200 + 1, f"대량체중 {i}") for i in range(10005)), model="large-v3")
    core.request_subtitles(other.id)
    assert core.process_next_subtitle().state == "completed"
    assert len(core.search("대량체중").results) == 500
    assert core.search("대량체중").truncated
    assert core.search("HELLO").results[0].video_id == video.id
    last, = core.search("대량체중10004").results
    assert last.start == 10004 / 200
    line = core.transcript(other.id).lines[-1]
    with sqlite3.connect(core.database) as db:
        db.execute("UPDATE transcript_lines SET text=? WHERE id=?", ("대량갱신성공", line.id))
    assert core.search("대량체중10004").results == ()
    assert core.search("대량갱신성공").results[0].start == line.start
    with sqlite3.connect(core.database) as db:
        db.execute("DELETE FROM transcript_lines WHERE id=?", (line.id,))
    assert core.search("대량갱신성공").results == ()


def test_onscreen_subtitles_and_translations_are_found_with_their_source_and_line_time(screen):
    core, media, *_ = screen
    video = core.videos()[0]
    original = read_screen(core, media, video.id, captions=((10, 12, "Jon show"), (20, 22, "Corner title")))
    finish(core)
    # 화면 번역 자막은 "번역 " + 원문이라 원문으로 찾으면 둘 다 같은 시각에 나온다.
    shown, also = core.search("jon show").results
    assert (shown.video_id, shown.source, shown.text, shown.start) == (video.id, "onscreen", "Jon show", 10)
    assert (also.source, also.text, also.start) == ("onscreen_translation", "번역 Jon show", 10)
    assert (shown.end, also.end) == (12, 12)
    translated, = core.search("번역 corner").results
    assert (translated.video_id, translated.source, translated.text, translated.start) == (
        video.id, "onscreen_translation", "번역 Corner title", 20)
    # 결과의 출처 표시는 용어집 이름이며 원어·번역 자막과 구별된다.
    assert result_data(shown, "jon show")["source"] == "화면 자막"
    assert result_data(translated, "번역 corner")["source"] == "화면 번역 자막"
    assert core.switch_to(translated.video_id, start=translated.start) == 20
    core.playback.end()
    # 고친 화면 번역 줄을 바로 찾고, 고치기 전 문장은 찾지 않는다.
    core.edit_onscreen_translation_line(original[1].id, "고친 코너 제목")
    assert core.search("번역 corner").results == ()
    edited, = core.search("고친코너").results
    assert (edited.source, edited.start) == ("onscreen_translation", 20)
    # 화면 자막을 다시 만들면 이전 세대의 화면 자막·화면 번역 자막은 검색되지 않는다.
    read_screen(core, media, video.id, captions=((40, 42, "New caption"),))
    assert core.search("jon show").results == ()
    assert core.search("고친코너").results == ()
    assert core.search("번역 corner").results == ()
    finish(core)
    assert [(r.source, r.start) for r in core.search("new caption").results] == [
        ("onscreen", 40), ("onscreen_translation", 40)]
    reopened = AppCore(media=media, clock=lambda: datetime.now(timezone.utc), database=core.database)
    assert reopened.search("new caption").results == core.search("new caption").results


def test_onscreen_lines_of_every_region_are_found_in_time_order(screen):
    core, media, *_ = screen
    video = core.videos()[0]
    top = RegionRect(0.1, 0.0, 0.8, 0.15)
    media.captions_by_region = {BAND: ((30, 32, "Caption bottom"),), top: ((5, 7, "Caption top"),)}
    read_screen(core, media, video.id, captions=(), regions=((BAND, "en"), (top, "en")))
    assert [(r.text, r.start) for r in core.search("caption").results] == [
        ("Caption top", 5), ("Caption bottom", 30)]


def test_deleted_or_updated_region_lines_leave_search_and_other_regions_stay(screen):
    core, media, *_ = screen
    video = core.videos()[0]
    top = RegionRect(0.1, 0.0, 0.8, 0.15)
    media.captions_by_region = {BAND: ((30, 32, "Caption bottom"),), top: ((5, 7, "Caption top"),)}
    core.add_onscreen_subtitle_region(video.id, BAND, "en")
    core.add_onscreen_subtitle_region(video.id, top, "en")
    core.process_next_onscreen_subtitle()
    finish(core)
    bottom_region, top_region = core.onscreen_subtitle_regions(video.id)
    assert {r.text for r in core.search("caption").results} == {
        "Caption top", "Caption bottom", "번역 Caption top", "번역 Caption bottom"}
    core.delete_onscreen_subtitle_region(top_region.id)
    assert [(r.source, r.text) for r in core.search("caption").results] == [
        ("onscreen", "Caption bottom"), ("onscreen_translation", "번역 Caption bottom")]
    moved = RegionRect(0.1, 0.5, 0.8, 0.15)
    media.captions_by_region[moved] = ((40, 42, "Moved caption"),)
    core.update_onscreen_subtitle_region(bottom_region.id, moved, "en", mode=RegionEdit.REBUILD)
    assert core.search("caption bottom").results == ()
    core.process_next_onscreen_subtitle()
    finish(core)
    reopened = AppCore(media=media, clock=lambda: datetime.now(timezone.utc), database=core.database)
    assert [(r.source, r.text, r.start) for r in reopened.search("caption").results] == [
        ("onscreen", "Moved caption", 40), ("onscreen_translation", "번역 Moved caption", 40)]


def test_edited_onscreen_line_is_found_by_its_new_text_only(screen):
    core, media, *_ = screen
    video = core.videos()[0]
    original = read_screen(core, media, video.id, captions=((10, 12, "Jon show"), (20, 22, "Corner title")))
    finish(core)
    core.edit_onscreen_subtitle_line(original[1].id, "Fixed corner")
    assert [r.source for r in core.search("corner title").results] == ["onscreen_translation"]  # 다시 번역 전 번역
    edited, = core.search("fixed corner").results
    assert (edited.video_id, edited.source, edited.text, edited.start) == (video.id, "onscreen", "Fixed corner", 20)
    finish(core)
    assert core.search("corner title").results == ()
    assert [(r.source, r.text) for r in core.search("fixed corner").results] == [
        ("onscreen", "Fixed corner"), ("onscreen_translation", "번역 Fixed corner")]
    reopened = AppCore(media=media, clock=lambda: datetime.now(timezone.utc), database=core.database)
    assert reopened.search("fixed corner").results == core.search("fixed corner").results


def keys(response):
    return [result.key for result in response.results]


def subtitle_file(video, suffix, *cues):
    path = video.locations[0].path.with_suffix(suffix)
    path.write_text("\n\n".join(f"{n}\n00:00:{start:02},000 --> 00:00:{end:02},000\n{text}"
                                for n, (start, end, text) in enumerate(cues, 1)), encoding="utf-8")


def test_every_result_has_its_own_key_even_when_source_and_time_are_the_same(library):
    core, video, _ = library
    subtitle_file(video, ".ko.srt", (12, 15, "겹침 하나"), (12, 14, "겹침 둘"))
    subtitle_file(video, ".en.srt", (12, 15, "겹침 하나"))
    core.scan()
    for name in ("겹침 태그", "겹침 다른 태그"):
        core.add_video_tag(video.id, name)
    note(core, video.id, "겹침 메모", 25)
    note(core, video.id, "겹침 메모", 25)
    found = core.search("겹침")
    assert len(found.results) == 7
    assert len(set(keys(found))) == 7


def test_result_keys_stay_when_other_results_come_and_go_or_the_result_itself_changes(library):
    core, video, _ = library
    h = note(core, video.id, "연습 메모")
    core.add_video_tag(video.id, "연습 태그")
    before = {result.source: result.key for result in core.search("연습").results}
    assert set(before) == {"note", "tag", "transcript"}
    core.update_highlight(h.id, start=2, end=None, note="연습 메모를 고침")
    note(core, video.id, "연습 새 메모", 30)
    core.rename_video(video.id, "연습 영상")
    after = keys(core.search("연습"))
    assert set(before.values()) < set(after) and len(after) == 5


def test_a_new_note_or_tag_does_not_take_the_key_of_a_deleted_one(library):
    core, video, _ = library
    h = note(core, video.id, "표적 메모", 25)
    tag = core.add_video_tag(video.id, "표적 태그")
    before = {result.source: result.key for result in core.search("표적").results}
    assert set(before) == {"note", "tag"}
    core.delete_highlight(h.id)
    core.delete_tag(tag.id)
    note(core, video.id, "표적 메모", 60)
    core.add_video_tag(video.id, "표적 다른 태그")
    after = {result.source: result.key for result in core.search("표적").results}
    assert set(after) == {"note", "tag"} and not set(before.values()) & set(after.values())


def test_a_renamed_tag_keeps_its_key_and_a_tag_given_its_old_name_does_not_take_it(library):
    core, video, _ = library
    first, second = (core.add_video_tag(video.id, name) for name in ("표적 하나", "표적 둘"))

    def keys_by_name():
        return {result.text: result.key for result in core.search("표적").results}
    before = keys_by_name()
    core.rename_tag(second.id, "표적 셋")
    core.rename_tag(first.id, "표적 둘")
    assert keys_by_name() == {"표적 둘": before["표적 하나"], "표적 셋": before["표적 둘"]}


@pytest.mark.parametrize("make", ["on a video", "on a highlight", "in the tag list"])
def test_a_tag_made_after_the_newest_tag_was_deleted_gets_a_number_never_used(library, make):
    core, video, _ = library
    h = note(core, video.id, "메모")
    deleted = core.create_tag("지울 태그")
    core.delete_tag(deleted.id)
    made = {"on a video": lambda: core.add_video_tag(video.id, "새 태그"),
            "on a highlight": lambda: core.add_highlight_tag(h.id, "새 태그"),
            "in the tag list": lambda: core.create_tag("새 태그")}[make]()
    assert made.id != deleted.id
    assert core.create_tag("새 태그") == made


def test_subtitle_results_carry_the_end_of_their_line(library):
    core, video, _ = library
    subtitle_file(video, ".en.srt", (20, 27, "체중이동 external"))
    core.scan()
    note(core, video.id, "체중이동 메모", 25)
    ends = {(r.source, r.start): r.end for r in core.search("체중이동").results}
    assert ends == {("transcript", 12.25): 15, ("transcript", 60): 63, ("external", 20): 27, ("note", 25): None}


def test_results_pushed_out_of_the_limit_are_told_apart_from_results_that_stopped_matching(library):
    core, video, transcriber = library
    transcriber.result = TranscriberResult("en", tuple(
        TranscriptSegment(n / 10, n / 10 + 0.1, "crowded line") for n in range(SEARCH_LIMIT)), model="large-v3")
    core.request_subtitles(video.id)
    core.process_next_subtitle()
    h = note(core, video.id, "crowded note")
    tag = core.add_video_tag(video.id, "crowded tag")
    shown = core.search("crowded").results
    assert len(shown) == SEARCH_LIMIT
    lines = [result for result in shown if result.source == "transcript"]
    assert core.still_found("crowded", lines) == tuple(lines)

    core.update_highlight(h.id, start=25, end=None, note="조용한 메모")
    core.remove_video_tag(video.id, tag.id)
    core.rename_video(video.id, "crowded title")
    kept = core.still_found("crowded", shown)
    assert [result.key for result in kept] == [result.key for result in lines]
    assert {result.title for result in kept} == {"crowded title"}
    assert core.still_found("elsewhere", shown) == ()
    core.exclude_video(video.id)
    assert core.still_found("crowded", shown) == ()


def test_korean_line_stays_one_result_when_refining_changes_which_text_matches(library):
    core, video, transcriber = library
    before, = core.search("체중이동을").results
    assert before.source == "transcript"

    class Refiner:
        def translate(self, lines, language, **kwargs):
            return tuple(TranslatedLine(line.id, line.text + "!") for line in lines)

    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=core.database,
                   transcriber=transcriber, translator=Refiner())
    core.request_translation(video.id)
    assert core.process_next_translation().state == "completed"
    refined, = core.search("체중이동을").results
    assert (refined.source, refined.key) == ("refinement", before.key)
    core.edit_translation_line(video.id, refined.identity, "무게를 옮기세요")
    original = core.search("체중이동을").results
    assert [(result.source, result.key) for result in original] == [("transcript", before.key)]
    assert core.still_found("체중이동을", [refined]) == original

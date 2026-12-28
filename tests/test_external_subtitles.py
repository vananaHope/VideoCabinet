from datetime import datetime, timezone
from concurrent.futures import CancelledError
from asyncio import CancelledError as AsyncCancelledError
import ctypes
import errno
import os
from pathlib import Path
import sqlite3

import pytest

from my_video_manager.core import AppCore, MediaInfo, ScanIssueKind
from my_video_manager.search import SOURCE_LABELS
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment


class Media:
    def read(self, path):
        return MediaInfo(120, "matroska") if path.suffix.lower() == ".mkv" else None

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


def make_core(tmp_path):
    return AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc),
                   database=tmp_path / "data/library.sqlite3")


@pytest.fixture
def library(tmp_path):
    folder = tmp_path / "videos"
    folder.mkdir()
    video = folder / "lesson.mkv"
    video.write_bytes(b"video")
    return make_core(tmp_path), video


def srt(text="체중 이동", start="00:00:12,250"):
    return f"1\n{start} --> 00:00:15,000\n<b>{text}</b>\n둘째 줄\n"


@pytest.mark.parametrize("encoding,bom,expected", [
    ("utf-8", b"", "utf-8"), ("utf-8", b"\xef\xbb\xbf", "utf-8-sig"),
    ("utf-16-le", b"\xff\xfe", "utf-16-le"), ("utf-16-be", b"\xfe\xff", "utf-16-be"),
    ("utf-16-le", b"", "utf-16-le"), ("utf-16-be", b"", "utf-16-be"),
    ("cp949", b"", "cp949"), ("euc-kr", b"", "cp949"),
])
def test_encodings_and_detection_precedence(library, encoding, bom, expected):
    core, video = library
    subtitle = video.with_suffix(".ko.srt")
    subtitle.write_bytes(bom + srt().encode(encoding))
    assert core.add_file(video).added == 1
    item, = core.external_subtitles(core.videos()[0].id)
    assert (item.path, item.encoding, item.warning) == (subtitle, expected, None)
    track, = item.subtitles
    assert track.language == "ko"
    line, = track.lines
    assert (line.start, line.end, line.text) == (12.25, 15, "체중 이동\n둘째 줄")
    result, = core.search("체중이동").results
    assert (result.video_id, result.source, result.start, result.language) == (item.video_id, "external", 12.25, "ko")
    assert SOURCE_LABELS[result.source] == "외부 자막"
    core.switch_to(result.video_id, start=result.start)
    assert core.playback.session.video_id == item.video_id
    assert core.playback.position == 12.25


@pytest.mark.parametrize("suffix,language", [(".kor", "ko"), (".KOREAN", "ko"), (".ENG", "en"),
                                            (".en-US", "en"), ("", None), (".unknown", None)])
def test_filename_languages_and_prefix_discovery(library, suffix, language):
    core, video = library
    video.with_suffix(f"{suffix}.SRT").write_text(srt(), encoding="utf-8")
    (video.parent / "other.ko.srt").write_text(srt("불일치"), encoding="utf-8")
    nested = video.parent / "nested"
    nested.mkdir()
    (nested / "lesson.srt").write_text(srt("하위 폴더"), encoding="utf-8")
    core.add_file(video)
    item, = core.external_subtitles(core.videos()[0].id)
    assert item.subtitles[0].language == language
    assert not core.search("불일치").results
    assert not core.search("하위폴더").results


def test_vtt_settings_styles_notes_and_inline_timestamps(library):
    core, video = library
    video.with_suffix(".eng.vtt").write_text(
        "WEBVTT\n\nSTYLE\n::cue { color: red; }\n\nNOTE ignored\nprivate note\n\n"
        "REGION\nid:fred\n\ncue-1\n00:12.250 --> 00:15.000 line:90% position:50%\n"
        "<v Speaker><c.green>Hello</c> <00:13.000><i>WORLD</i> &amp; friends</v>\n", encoding="utf-8")
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    line, = file.subtitles[0].lines
    assert (line.start, line.end, line.text) == (12.25, 15, "Hello WORLD & friends")
    assert file.subtitles[0].language == "en"
    assert not core.search("private note").results


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "cp949"])
def test_multilingual_smi_empty_syncs_and_final_duration(library, encoding):
    core, video = library
    video.with_suffix(".smi").write_bytes((
        '<SAMI><HEAD><STYLE>.KRCC {Name: Korean; lang: ko-KR;} '
        '.English {Name: English; lang: en-US;}</STYLE></HEAD><BODY>'
        '<SYNC Start=1000><P Class=KRCC><b>한글</b><br>첫 줄<P Class=English>Hello &amp; world'
        '<SYNC Start=2500><P Class=KRCC>&nbsp;<P Class=English>&nbsp;'
        '<SYNC Start=4000><P Class=KRCC>마지막<P Class=English>Final'
        '</BODY></SAMI>').encode(encoding))
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning is None
    korean, english = file.subtitles
    assert (korean.language, english.language) == ("ko", "en")
    assert [(line.start, line.end, line.text) for line in korean.lines] == [(1, 2.5, "한글\n첫 줄"), (4, 120, "마지막")]
    assert [(line.start, line.end, line.text) for line in english.lines] == [(1, 2.5, "Hello & world"), (4, 120, "Final")]
    assert core.search("Hello").results[0].language == "en"


def test_smi_last_sync_at_video_end_is_not_a_line(library):
    core, video = library
    video.with_suffix(".smi").write_text('<SYNC Start=120000><P Class=KRCC>영상 밖', encoding="utf-8")
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.subtitles == ()
    assert file.warning
    assert not core.search("영상밖").results


def test_all_copy_locations_updates_removal_and_reopen(library, tmp_path):
    core, video = library
    video.with_suffix(".ko.srt").write_text(srt("원본 위치"), encoding="utf-8")
    other = tmp_path / "copies"
    other.mkdir()
    copy = other / "copy.mkv"
    copy.write_bytes(video.read_bytes())
    sidecar = copy.with_suffix(".en.srt")
    sidecar.write_text(srt("Copy location"), encoding="utf-8")
    core.add_watched_folder(video.parent)
    core.add_watched_folder(other)
    assert core.scan().added == 1
    item, = core.videos()
    assert len(core.external_subtitles(item.id)) == 2
    assert core.search("Copy location").results[0].video_id == item.id
    sidecar.write_text(srt("Updated location", "00:00:13,500"), encoding="utf-8")
    core.scan()
    assert not core.search("Copy location").results
    assert core.search("Updated location").results[0].start == 13.5
    core = make_core(tmp_path)
    assert len(core.external_subtitles(item.id)) == 2
    assert core.search("Updated location").results[0].language == "en"
    sidecar.unlink()
    core.scan()
    assert not core.search("Updated location").results
    assert len(core.external_subtitles(item.id)) == 1


def test_unchanged_files_are_not_read_again_but_mtime_or_size_change_is(library, monkeypatch):
    core, video = library
    sidecar = video.with_suffix(".srt")
    sidecar.write_text(srt("첫째"), encoding="utf-8")
    core.add_file(video)
    core.scan()  # 최초 전체 검사에서 파서 세대를 기록한다.
    original = Path.read_bytes
    reads = []

    def read(path):
        if path == sidecar:
            reads.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    core.scan()
    core.add_file(video)
    assert reads == []
    stamp = sidecar.stat()
    sidecar.write_text(srt("둘째"), encoding="utf-8")
    os.utime(sidecar, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
    core.scan()
    assert len(reads) == 1
    assert core.search("둘째").results
    stamp = sidecar.stat()
    sidecar.write_text(srt("길이가 바뀜"), encoding="utf-8")
    os.utime(sidecar, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    core.scan()
    assert len(reads) == 2
    assert core.search("길이가바뀜").results


@pytest.mark.parametrize("broken", [b"\xff", b"\xef\xbb\xbf\xff", b"\xff\xfeX", b"not a subtitle",
                                    b"1\n00:99:00,000 --> 00:00:02,000\nbad"])
def test_broken_file_warns_without_blocking_good_file(library, broken):
    core, video = library
    broken_path = video.with_suffix(".bad.srt")
    broken_path.write_bytes(broken)
    video.with_suffix(".ko.srt").write_text(srt(), encoding="utf-8")
    result = core.add_file(video)
    assert result.added == 1
    assert any(issue.path == broken_path and issue.failed for issue in result.issues)
    files = core.external_subtitles(core.videos()[0].id)
    bad = next(file for file in files if file.path == broken_path)
    assert bad.warning and bad.subtitles == ()
    assert core.search("체중이동").results
    assert core.transcript(core.videos()[0].id) is None


def test_failed_update_removes_search_rows_then_recovers(library):
    core, video = library
    sidecar = video.with_suffix(".srt")
    sidecar.write_text(srt(), encoding="utf-8")
    core.add_file(video)
    assert core.search("체중이동").results
    sidecar.write_bytes(b"broken")
    core.scan()
    assert not core.search("체중이동").results
    assert core.external_subtitles(core.videos()[0].id)[0].warning
    sidecar.write_text(srt("복구 완료"), encoding="utf-8")
    core.scan()
    assert core.external_subtitles(core.videos()[0].id)[0].warning is None
    assert core.search("복구완료").results


def test_external_and_generated_subtitles_are_independent_and_searchable(library):
    core, video = library
    video.with_suffix(".srt").write_text(srt("공통검색 외부"), encoding="utf-8")
    core.add_file(video)
    video_id = core.videos()[0].id

    class Transcriber:
        def transcribe(self, path, spoken_language, *, cancellation, progress=None):
            return TranscriberResult("ko", (TranscriptSegment(7, 9, "공통검색 원어"),), model="large-v3")

    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=core.database,
                   transcriber=Transcriber())
    core.request_subtitles(video_id)
    assert core.process_next_subtitle().state == "completed"
    results = core.search("공통검색").results
    assert [(row.source, row.start) for row in results] == [("transcript", 7), ("external", 12.25)]
    assert results[0].language is None
    assert len(core.transcript(video_id).lines) == 1
    assert core.subtitle_queue() == ()
    from my_video_manager.library import LIBRARY_DB_VERSION
    with sqlite3.connect(core.database) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == LIBRARY_DB_VERSION


def test_external_search_short_query_limit_and_exclusion(library):
    core, video = library
    video.with_suffix(".srt").write_text("\n\n".join(
        f"{index}\n00:00:01,000 --> 00:00:02,000\n자막 공통 {index}" for index in range(501)), encoding="utf-8")
    core.add_file(video)
    response = core.search("막")
    assert response.truncated and len(response.results) == 500
    assert all(row.source == "external" for row in response.results)
    core.exclude_video(core.videos()[0].id)
    assert not core.search("공통").results


def test_one_directory_listing_per_scan(library, monkeypatch):
    core, video = library
    for index in range(20):
        path = video.parent / f"other{index:03}.mkv"
        path.write_bytes(str(index).encode())
        path.with_suffix(".srt").write_text(srt(), encoding="utf-8")
        core.add_file(path)
    calls = []
    scandir = os.scandir

    def count(path):
        calls.append(Path(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", count)
    core.scan()
    assert calls.count(video.parent) == 1
    assert len(core.search("체중이동").results) == 20


@pytest.mark.parametrize("failure", [PermissionError, TimeoutError, RuntimeError])
def test_transient_read_failure_is_retried_even_without_signature_change(library, monkeypatch, failure):
    core, video = library
    sidecar = video.with_suffix(".srt")
    sidecar.write_text(srt(), encoding="utf-8")
    read = Path.read_bytes

    def denied(path):
        if path == sidecar:
            raise failure("읽기 실패")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", denied)
    core.add_file(video)
    assert core.external_subtitles(core.videos()[0].id)[0].warning
    monkeypatch.setattr(Path, "read_bytes", read)
    core.scan()
    assert core.external_subtitles(core.videos()[0].id)[0].warning is None
    assert core.search("체중이동").results


def test_content_change_during_read_is_not_published(library, monkeypatch):
    core, video = library
    sidecar = video.with_suffix(".srt")
    sidecar.write_text(srt(), encoding="utf-8")
    read = Path.read_bytes

    def changing(path):
        content = read(path)
        if path == sidecar:
            path.write_text(srt("읽는 동안 변경"), encoding="utf-8")
        return content

    monkeypatch.setattr(Path, "read_bytes", changing)
    result = core.add_file(video)
    assert any("변경" in issue.message for issue in result.issues)
    assert not core.search("체중이동").results
    monkeypatch.setattr(Path, "read_bytes", read)
    core.scan()
    assert core.search("읽는동안변경").results


def test_search_backfill_and_function_free_external_writes(library, tmp_path):
    core, video = library
    video.with_suffix(".srt").write_text(srt(), encoding="utf-8")
    core.add_file(video)
    core.prepare_search()
    # 검색 설치 전부터 외부 자막이 있었던 DB를 재현한다. 검증은 공개 검색으로 한다.
    with sqlite3.connect(core.database) as db:
        db.execute("DELETE FROM search_subtitle_lines WHERE source='external'")
        db.execute("DELETE FROM search_backfill_sources WHERE source='external'")
    core = make_core(tmp_path)
    assert core.search("체중이동").results
    # 앱 전용 함수가 없는 SQLite 클라이언트의 변경도 트리거에 반영된다.
    with sqlite3.connect(core.database) as db:
        db.execute("UPDATE external_subtitle_lines SET text='외부 연결 변경', start=20")
    assert not core.search("체중이동").results
    assert core.search("외부연결변경").results[0].start == 20
    with sqlite3.connect(core.database) as db:
        db.execute("DELETE FROM external_subtitle_lines")
    assert not core.search("외부연결변경").results


def test_unknown_video_has_clear_error(library):
    core, _ = library
    with pytest.raises(ValueError, match="영상"):
        core.external_subtitles(999)


def test_missing_video_detaches_external_subtitles_and_reappearance_imports_them(library):
    core, video = library
    sidecar = video.with_suffix(".srt")
    sidecar.write_text(srt(), encoding="utf-8")
    core.add_watched_folder(video.parent)
    core.scan()
    video_id = core.videos()[0].id
    content = video.read_bytes()
    video.unlink()
    core.scan()
    assert core.video(video_id).missing
    assert core.external_subtitles(video_id) == ()
    assert not core.search("체중이동").results
    assert sidecar.is_file()
    video.write_bytes(content)
    core.scan()
    assert core.search("체중이동").results[0].video_id == video_id


def test_video_content_replacement_moves_sidecar_to_new_video(library):
    core, video = library
    video.with_suffix(".srt").write_text(srt(), encoding="utf-8")
    core.add_file(video)
    original_id = core.videos()[0].id
    video.write_bytes(b"new video content")
    core.scan()
    assert core.external_subtitles(original_id) == ()
    result, = core.search("체중이동").results
    assert result.video_id != original_id
    assert core.video(original_id).missing


def test_removed_copy_only_detaches_its_own_sidecars(library, tmp_path):
    core, video = library
    video.with_suffix(".srt").write_text(srt("남은 위치"), encoding="utf-8")
    copy = tmp_path / "copy.mkv"
    copy.write_bytes(video.read_bytes())
    copy.with_suffix(".srt").write_text(srt("사라진 위치"), encoding="utf-8")
    core.add_file(video)
    core.add_file(copy)
    copy.unlink()
    core.scan()
    assert core.search("남은위치").results
    assert not core.search("사라진위치").results


def test_unreadable_directory_is_not_treated_as_missing(library, monkeypatch):
    core, video = library
    video.with_suffix(".srt").write_text(srt(), encoding="utf-8")
    core.add_file(video)

    def denied(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "scandir", denied)
    result = core.scan()
    assert any("읽을 권한이 없습니다" in issue.message for issue in result.issues)
    assert core.search("체중이동").results


def test_cp949_extended_hangul_and_smi_class_alias(library):
    core, video = library
    video.with_suffix(".smi").write_bytes(
        '<SYNC Start=1000><P Class=KRCC>뷁<P Class=ENCC>Hello<SYNC Start=2500><P>&nbsp;'.encode("cp949"))
    core.add_file(video)
    assert core.search("뷁").results[0].language == "ko"
    assert core.search("Hello").results[0].language == "en"


def test_filename_prefix_requires_a_separator(library):
    core, video = library
    (video.parent / "lesson2.en.srt").write_text(srt(), encoding="utf-8")
    core.add_file(video)
    assert not core.search("체중이동").results


@pytest.mark.parametrize("stem, subtitle, matches", [
    ("Straße", "STRASSE.ko.srt", True),
    ("STRASSE", "Straße2.ko.srt", False),
    ("lesson.srt", "lesson.srt", False),
])
def test_matching_uses_casefolded_stems_without_file_extensions(library, stem, subtitle, matches):
    core, video = library
    video = video.rename(video.with_name(f"{stem}.mkv"))
    (video.parent / subtitle).write_text(srt(), encoding="utf-8")
    core.add_file(video)
    items = core.external_subtitles(core.videos()[0].id)
    if matches:
        item, = items
        assert item.subtitles[0].language == "ko"
    else:
        assert items == ()


def test_longest_casefolded_stem_owns_sidecar_after_rescan(library):
    core, video = library
    short = video.with_name("SSSSSS.mkv")
    long = video.with_name("ßßß.a.mkv")
    for path in (short, long):
        path.write_bytes(path.name.encode())
    (video.parent / "SSSSSS.a.ko.srt").write_text(srt(), encoding="utf-8")
    core.add_file(short)
    core.add_file(long)
    core.scan()
    match, = core.search("체중이동").results
    assert match.video_id == next(item.id for item in core.videos() if item.title == long.stem)


@pytest.mark.parametrize("separator", [".", "_", "-", " ", "[", "("])
def test_filename_prefix_accepts_each_separator(library, separator):
    core, video = library
    (video.parent / f"lesson{separator}en.srt").write_text(srt(), encoding="utf-8")
    core.add_file(video)
    assert core.search("체중이동").results[0].language == "en"


def test_episode_number_and_longest_stem_ownership_on_registration_and_scan(library):
    core, video = library
    short = video.with_name("Show.mkv")
    first = video.with_name("Show E1.mkv")
    tenth = video.with_name("Show E10.mkv")
    for path in (short, first, tenth):
        path.write_bytes(path.name.encode())
    tenth.with_suffix(".ko.srt").write_text(srt("열 번째"), encoding="utf-8")
    first.with_suffix(".en.srt").write_text(srt("첫 번째"), encoding="utf-8")
    core.add_file(short)
    core.add_file(first)
    core.add_file(tenth)
    for scan in (False, True):
        if scan:
            core.scan()
        videos = {item.title: item.id for item in core.videos()}
        assert core.external_subtitles(videos["Show"]) == ()
        assert core.search("첫번째").results[0].video_id == videos["Show E1"]
        result, = core.search("열번째").results
        assert result.video_id == videos["Show E10"]


@pytest.mark.parametrize("english_start", [1000, 1500])
@pytest.mark.parametrize("closing", ["<SYNC Start=3000><P Class=KRCC>&nbsp;<SYNC Start=4000><P Class=ENCC>&nbsp;",
                                     "<SYNC Start=3000>"])
def test_smi_next_sync_is_per_language(library, english_start, closing):
    core, video = library
    video.with_suffix(".smi").write_bytes((
        f'<SYNC Start=1000><P Class=KRCC>안녕하세요<SYNC Start={english_start}><P Class=ENCC>Hello'
        + closing).encode("cp949"))
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning is None
    tracks = {track.language: track.lines for track in file.subtitles}
    assert (tracks["ko"][0].start, tracks["ko"][0].end) == (1, 3)
    assert (tracks["en"][0].start, tracks["en"][0].end) == (english_start / 1000, 4 if "ENCC" in closing else 3)
    assert core.search("안녕하세요").results[0].language == "ko"


@pytest.mark.parametrize("bad", [
    "2\n00:00:20,000 --> 00:00:20,000\n버릴 줄",
    "끝 잔여 블록",
    "2\n00:00:20,50 --> 00:00:21,000\n버릴 줄",
    "2\n00:00:20,000 --> " + "9" * 310 + ":00:00,000\n버릴 줄",
    "큐 글자 사이의 빈 줄 뒤 텍스트",
])
def test_malformed_srt_block_preserves_good_cues_and_warning(library, bad, monkeypatch):
    core, video = library
    sidecar = video.with_suffix(".srt")
    sidecar.write_text(srt("정상 줄") + "\n" + bad + "\n\n" + srt("다음 정상 줄"), encoding="utf-8")
    result = core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning == "외부 자막: 1개 블록을 건너뜀"
    assert len(file.subtitles[0].lines) == 2
    assert any("1개 블록" in issue.message for issue in result.issues)
    assert len(core.search("정상줄").results) == 2
    original = Path.read_bytes
    reads = []
    def reread(path):
        if path == sidecar:
            reads.append(path)
        return original(path)
    monkeypatch.setattr(Path, "read_bytes", reread)
    core.scan()
    assert reads == [sidecar]
    assert core.external_subtitles(file.video_id)[0].warning == file.warning


@pytest.mark.parametrize("bad", ["<SYNC Start=1000ms>", "<SYNC>", "<SYNC Start=" + "9" * 320 + ">"])
def test_malformed_smi_block_preserves_good_syncs(library, bad):
    core, video = library
    video.with_suffix(".smi").write_text(
        '<SYNC Start=1000><P Class=KRCC>정상 줄' + bad + '<P Class=KRCC>버릴 줄'
        '<SYNC Start=3000><P Class=KRCC>&nbsp;<SYNC Start=4000><P Class=KRCC>다음 정상 줄', encoding="utf-8")
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning == "외부 자막: 1개 블록을 건너뜀"
    assert [(line.start, line.end) for line in file.subtitles[0].lines] == [(1, 3), (4, 120)]
    assert not core.search("버릴줄").results
    assert len(core.search("정상줄").results) == 2


def test_smi_sorts_syncs_stably_and_clamps_negative_start(library):
    core, video = library
    video.with_suffix('.smi').write_bytes((
        '<SYNC Start=1000><P Class=KRCC>정상 줄'
        '<SYNC Start=500><P Class=KRCC>복구 줄'
        '<SYNC Start=-500><P Class=KRCC>첫 줄'
        '<SYNC Start=3000><P Class=KRCC>&nbsp;'
        '<SYNC Start=1000><P Class=KRCC>같은 시각 마지막 줄'
    ).encode('utf-8'))
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning is None
    assert [(line.start, line.end, line.text) for line in file.subtitles[0].lines] == [
        (0, .5, '첫 줄'), (.5, 1, '복구 줄'), (1, 3, '같은 시각 마지막 줄')]
    assert core.search('복구줄').results[0].start == .5


def test_smi_without_p_replaces_all_language_classes(library):
    core, video = library
    video.with_suffix('.smi').write_bytes((
        '<STYLE>숨김</STYLE><SYNC Start=1000><P Class=KRCC>한국어<P Class=ENCC>English'
        '<SYNC Start=2000>기본 <b>대사</b><br>둘째 줄'
        '<SYNC Start=3000> &nbsp; \n<SYNC Start=4000>마지막'
    ).encode('utf-8'))
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning is None
    tracks = {track.language_class: track.lines for track in file.subtitles}
    assert [(line.start, line.end, line.text) for line in tracks['']] == [
        (2, 3, '기본 대사\n둘째 줄'), (4, 120, '마지막')]
    assert [(line.start, line.end) for line in tracks['krcc']] == [(1, 2)]
    assert [(line.start, line.end) for line in tracks['encc']] == [(1, 2)]
    assert core.search('기본대사').results[0].start == 2
    assert not core.search('숨김').results


@pytest.mark.parametrize('encoding,bom', [
    ('cp949', b''), ('utf-8', b''), ('utf-8', b'\xef\xbb\xbf'),
    ('utf-16-le', b'\xff\xfe'), ('utf-16-be', b'\xfe\xff'),
    ('utf-16-le', b''), ('utf-16-be', b''),
])
def test_trailing_nul_does_not_break_encoding(library, encoding, bom):
    core, video = library
    video.with_suffix('.smi').write_bytes(
        bom + '<SYNC Start=1000><P>한글 뷁'.encode(encoding) + b'\x00')
    result = core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert not result.issues
    assert file.warning is None
    assert file.encoding == ('utf-8-sig' if bom == b'\xef\xbb\xbf' else encoding)
    assert file.subtitles[0].lines[0].text == '한글 뷁'
    assert core.search('뷁').results


@pytest.mark.parametrize('content', [
    b'<SYNC Start=1000><P>broken\x81',
    b'\xff\xfe' + '<SYNC Start=1000><P>broken'.encode('utf-16-le') + b'X',
    b'<SYNC Start=1000><P>broken\x00inside',
])
def test_damaged_encoding_still_warns(library, content):
    core, video = library
    video.with_suffix('.smi').write_bytes(content)
    result = core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning and file.subtitles == ()
    assert result.issues


def test_srt_content_with_smi_extension(library):
    core, video = library
    video.with_suffix('.smi').write_bytes(srt('내용 판별').encode('cp949'))
    result = core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert not result.issues
    assert file.warning is None
    assert core.search('내용판별').results[0].start == 12.25


def test_ass_content_with_smi_extension_has_specific_warning(library):
    core, video = library
    video.with_suffix('.smi').write_bytes(
        b'[Script Info]\r\nScriptType: v4.00+\r\n[Events]\r\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello')
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert 'ASS' in file.warning
    assert 'SYNC' not in file.warning
    assert file.subtitles == ()


@pytest.mark.parametrize('text', ['00:00:01,000 --> 00:00:02,000', '[Events]', '[Script Info]'])
def test_smi_dialogue_does_not_change_detected_format(library, text):
    core, video = library
    video.with_suffix('.smi').write_bytes((
        '<SYNC Start=1000><P Class=KRCC>첫 대사'
        f'<SYNC Start=2000><P Class=KRCC>\n{text}\n'
        '<SYNC Start=3000><P Class=KRCC>마지막 대사'
    ).encode('utf-8'))
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning is None
    assert [(line.start, line.end, line.text) for line in file.subtitles[0].lines] == [
        (1, 2, '첫 대사'), (2, 3, text), (3, 120, '마지막 대사')]


def test_smi_negative_times_are_sorted_before_clamping(library):
    core, video = library
    video.with_suffix('.smi').write_bytes(
        b'<SYNC Start=-100><P>B<SYNC Start=-500><P>A<SYNC Start=1000><P>C')
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning is None
    assert [(line.start, line.end, line.text) for line in file.subtitles[0].lines] == [
        (0, 1, 'B'), (1, 120, 'C')]


@pytest.mark.parametrize('partial', [False, True])
def test_warning_file_reparsed_with_same_signature_and_search_replaced(library, partial):
    core, video = library
    sidecar = video.with_suffix('.srt')
    good = srt('복구된 대사').encode('utf-8')
    bad = (srt('이전 대사').encode('utf-8') + b'\ninvalid') if partial else b'invalid'
    size = max(len(good), len(bad))
    sidecar.write_bytes(bad.ljust(size, b' '))
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning
    assert bool(file.subtitles) == partial
    before = sidecar.stat()
    sidecar.write_bytes(good.ljust(size, b' '))
    os.utime(sidecar, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (sidecar.stat().st_size, sidecar.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    core = make_core(video.parent.parent)
    core.scan()
    updated, = core.external_subtitles(file.video_id)
    assert updated.warning is None
    assert core.search('복구된대사').results
    assert not core.search('이전대사').results


def test_vtt_without_blank_line_after_header(library):
    core, video = library
    video.with_suffix(".vtt").write_text("WEBVTT\n00:01.000 --> 00:02.000\nHello", encoding="utf-8")
    core.add_file(video)
    assert core.search("Hello").results[0].start == 1


@pytest.mark.parametrize("interruption", [CancelledError, AsyncCancelledError, KeyboardInterrupt])
def test_import_commits_complete_files_and_resumes_after_interruption(library, monkeypatch, interruption):
    core, video = library
    first = video.with_suffix(".a.srt")
    second = video.with_suffix(".b.srt")
    core.add_file(video)
    video_id = core.videos()[0].id
    first.write_text(srt("첫 파일"), encoding="utf-8")
    second.write_text(srt("둘째 파일"), encoding="utf-8")
    original = Path.read_bytes
    def interrupt(path):
        if path == second:
            # Another connection can read and write while the next file is parsed.
            with sqlite3.connect(core.database, timeout=.05) as db:
                assert db.execute("SELECT count(*) FROM external_subtitle_files").fetchone()[0] == 1
                db.execute("UPDATE videos SET title=title WHERE id=?", (video_id,))
            raise interruption("검사 중단")
        return original(path)
    monkeypatch.setattr(Path, "read_bytes", interrupt)
    with pytest.raises(interruption, match="검사 중단"):
        core.scan()
    assert len(core.external_subtitles(video_id)) == 1
    assert core.search("첫파일").results
    monkeypatch.setattr(Path, "read_bytes", original)
    core = make_core(video.parent.parent)
    core.scan()
    assert len(core.external_subtitles(video_id)) == 2
    assert core.search("둘째파일").results


@pytest.mark.parametrize("broken", ["<![x <SYNC Start=1000><P>bad", *[
    "<SYNC Start=" + "9" * digits + "><P>bad" for digits in (309, 312)]])
@pytest.mark.parametrize("operation", ["scan", "add_file"])
def test_smi_parser_exception_is_isolated_to_file(library, broken, operation):
    core, video = library
    bad = video.with_suffix(".a.smi")
    good = video.with_suffix(".z.srt")
    bad.write_text(broken, encoding="utf-8")
    good.write_text(srt(), encoding="utf-8")
    core.add_watched_folder(video.parent)
    for _ in range(2):
        result = core.scan() if operation == "scan" else core.add_file(video)
        assert any(issue.path == bad and issue.failed for issue in result.issues)
        files = {file.path: file for file in core.external_subtitles(core.videos()[0].id)}
        assert files[bad].warning and files[bad].subtitles == ()
        assert files[good].warning is None
        assert core.search("체중이동").results
    bad.write_text('<SYNC Start=1000><P Class=KRCC>복구 완료', encoding="utf-8")
    core.scan()
    assert core.search("복구완료").results
    assert all(file.warning is None for file in core.external_subtitles(core.videos()[0].id))


@pytest.mark.parametrize("header", ["Kind: captions\nLanguage: en", "X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:900000"])
@pytest.mark.parametrize("separator", ["\n", "\n\n"])
def test_vtt_metadata_header_has_no_warning(library, header, separator):
    core, video = library
    video.with_suffix(".vtt").write_text(
        "WEBVTT\n" + header + separator + "00:01.000 --> 00:02.000\nHello", encoding="utf-8")
    for operation in (lambda: core.add_file(video), core.scan):
        result = operation()
        assert not result.issues
        file, = core.external_subtitles(core.videos()[0].id)
        assert file.warning is None
        assert core.search("Hello").results[0].start == 1


@pytest.mark.parametrize("operation", ["DELETE", "UPDATE"])
def test_small_subtitle_change_does_not_scan_all_search_rows(library, operation):
    core, video = library
    video.with_suffix(".large.srt").write_text("\n".join(srt("대량 자막") for _ in range(30_000)), encoding="utf-8")
    small = video.with_suffix(".small.srt")
    small.write_text("\n".join(srt("작은 자막") for _ in range(100)), encoding="utf-8")
    core.add_file(video)
    core.prepare_search()
    # Instruction count is stable across machine speeds and detects a trigger
    # scanning 30,000 search rows once for each of the 100 changed lines.
    steps = 0
    def progress():
        nonlocal steps
        steps += 1000
        return steps > 200_000
    with sqlite3.connect(core.database) as db:
        track_id = db.execute("""SELECT s.id FROM external_subtitles s
            JOIN external_subtitle_files f ON f.id=s.file_id WHERE f.path=?""", (str(small),)).fetchone()[0]
        db.set_progress_handler(progress, 1000)
        if operation == "DELETE":
            db.execute("DELETE FROM external_subtitle_lines WHERE subtitle_id=?", (track_id,))
        else:
            db.execute("UPDATE external_subtitle_lines SET text='바뀐 자막' WHERE subtitle_id=?", (track_id,))
        db.set_progress_handler(None, 0)
    assert not core.search("작은자막").results
    assert len(core.search("바뀐자막").results) == (100 if operation == "UPDATE" else 0)
    assert core.search("대량자막").results


@pytest.mark.parametrize("suffix,content", [
    (".srt", "1\n00:00:01,000 --> 00:00:01,000\n버릴 줄"),
    (".vtt", "WEBVTT\n\n끝 잔여 블록"),
    (".smi", "<SYNC Start=1000ms><P Class=KRCC>버릴 줄"),
])
def test_no_recovered_lines_is_a_file_failure(library, suffix, content):
    core, video = library
    video.with_suffix(suffix).write_text(content, encoding="utf-8")
    result = core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning
    assert file.subtitles == ()
    assert any(issue.failed for issue in result.issues)
    assert not core.search("버릴줄").results


def test_skipped_block_warning_counts_multiple_blocks(library):
    core, video = library
    video.with_suffix(".vtt").write_text("WEBVTT\n" + srt("정상") + "\n잔여 하나\n\n잔여 둘", encoding="utf-8")
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning == "외부 자막: 2개 블록을 건너뜀"
    assert core.search("정상").results


def test_summary_matches_files_without_loading_cue_text(library):
    core, video = library
    video.with_suffix('.smi').write_text(
        '<SYNC Start=1000><P Class=KRCC>한국어<P Class=ENCC>English', encoding='utf-8')
    video.with_suffix('.srt').write_text(srt() + '\n잘못된 블록', encoding='utf-8')
    video.with_suffix('.broken.vtt').write_text('WEBVTT\n\n잘못된 파일', encoding='utf-8')
    core.add_file(video)
    video_id = core.videos()[0].id
    files = core.external_subtitles(video_id)
    summaries = core.external_subtitle_summaries(video_id)
    assert len(summaries) == 3
    for summary, file in zip(summaries, files):
        assert (summary.id, summary.name, summary.warning) == (file.id, file.path.name, file.warning)
        assert [(s.language, s.language_class, s.line_count) for s in summary.subtitles] == [
            (s.language, s.language_class, len(s.lines)) for s in file.subtitles]
        assert all(not hasattr(s, 'lines') for s in summary.subtitles)
    video.with_suffix('.srt').unlink()
    core.scan()
    assert len(core.external_subtitle_summaries(video_id)) == 2
    with pytest.raises(ValueError, match='영상을 찾을 수 없습니다'):
        core.external_subtitle_summaries(-1)


def _html_parser_rejects(content):
    from html.parser import HTMLParser
    parser = HTMLParser()
    try:
        parser.feed(content.decode()); parser.close()
    except Exception:
        return True
    return False


@pytest.mark.parametrize('content,message', [
    (b'\xff\xfeX', '문자 인코딩이 올바르지 않습니다'),
    pytest.param(b'<![x <SYNC Start=1000><P>bad', '자막 형식을 해석하지 못했습니다',
                 marks=pytest.mark.skipif(not _html_parser_rejects(b'<![x <SYNC Start=1000><P>bad'),
                                          reason="이 Python의 html.parser는 '<![x'에서 예외를 내지 않는다")),
    (b'<SYNC Start=' + b'9' * 312 + b'><P>bad', '자막 형식을 해석하지 못했습니다'),
])
def test_parser_exception_warning_is_readable_korean(library, content, message):
    core, video = library
    video.with_suffix('.smi').write_bytes(content)
    result = core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert message in file.warning
    assert any(message in issue.message for issue in result.issues)
    assert file.subtitles == ()


@pytest.mark.parametrize('error,detail', [
    (OSError(5, '저장 장치 입출력 오류', 'C:/Users/private/subtitle.srt'), '저장 장치 입출력 오류'),
    (PermissionError(13, 'Permission denied', 'C:/Users/private/subtitle.srt'), None),
    (FileNotFoundError(2, 'No such file or directory', 'C:/Users/private/subtitle.srt'), None),
    (OSError(5, 'Input/output error'), 'Input/output error'),
    (OSError(5, '읽기 실패: ~/private/subtitle.srt'), '읽기 실패: [경로 생략]'),
    (OSError(5, '읽기 실패: C:/Users/private/my folder/subtitle.srt'), '읽기 실패: [경로 생략]'),
    (OSError(5, r'읽기 실패: \\server\private\subtitle.srt'), '읽기 실패: [경로 생략]'),
    (OSError(5, '읽기 실패: /home/private/subtitle.srt'), '읽기 실패: [경로 생략]'),
    (OSError('C:/Users/private/subtitle.srt'), 'OSError'),
    (TypeError('C:/Users/private/subtitle.srt'), 'TypeError'),
])
def test_read_failure_preserves_cause_without_private_paths(library, monkeypatch, error, detail):
    core, video = library
    subtitle = video.with_suffix('.srt')
    subtitle.write_text(srt(), encoding='utf-8')
    original = Path.read_bytes

    def read(path):
        if path == subtitle:
            raise error
        return original(path)

    monkeypatch.setattr(Path, 'read_bytes', read)
    result = core.add_file(video)
    warning = core.external_subtitles(core.videos()[0].id)[0].warning
    if detail is None:
        assert '(원인:' not in warning
    else:
        assert f'(원인: {detail})' in warning
    assert 'private' not in warning
    assert any(issue.message == warning for issue in result.issues)


def test_directory_failure_uses_same_safe_cause_message(library, monkeypatch):
    core, video = library
    core.add_file(video)
    original = os.scandir

    def scan(path):
        if Path(path) == video.parent:
            raise OSError(5, '저장 장치 오류', str(video.parent))
        return original(path)

    monkeypatch.setattr(os, 'scandir', scan)
    result = core.scan()
    issue, = [issue for issue in result.issues if issue.message.startswith('외부 자막:')]
    assert '자막 폴더를 읽지 못했습니다. 폴더와 저장 장치 상태를 확인해 주세요.' in issue.message
    assert '(원인: 저장 장치 오류)' in issue.message
    assert str(video.parent) not in issue.message


def windows_os_error(code, path, *, suffix=''):
    """Windows가 `OSError(None, 문구, 경로, winerror)`로 만드는 오류와 그 시스템 문구를 돌려준다.

    Windows 밖에서는 CPython의 winerror→errno 대응(5와 19~36은 EACCES, 나머지는 EINVAL)을 따라
    같은 예외 형태를 만들고 시스템 문구 대신 고정 문구를 쓴다. 실제 문구는 Windows에서 확인한다.
    """
    if os.name == 'nt':
        detail = ctypes.FormatError(code).strip()
        return OSError(None, detail + suffix, str(path), code), detail
    detail = f'Windows system error {code}.'
    denied = code == 5 or 19 <= code <= 36
    error = (PermissionError if denied else OSError)(errno.EACCES if denied else errno.EINVAL,
                                                     detail + suffix, str(path))
    error.winerror = code
    return error, detail


@pytest.mark.parametrize('code', [5, 21, 23, 31, 32, 33, 995, 996, 997, 1117])
@pytest.mark.parametrize('with_path', [False, True])
def test_windows_read_failure_preserves_system_message(library, monkeypatch, code, with_path):
    core, video = library
    subtitle = video.with_suffix('.srt')
    subtitle.write_text(srt(), encoding='utf-8')
    original = Path.read_bytes
    error, detail = windows_os_error(code, subtitle, suffix=' "C:/private/subtitle.srt"' if with_path else '')

    def read(path):
        if path == subtitle:
            raise error
        return original(path)

    monkeypatch.setattr(Path, 'read_bytes', read)
    result = core.add_file(video)
    warning = core.external_subtitles(core.videos()[0].id)[0].warning
    assert detail in warning
    assert 'private' not in warning
    assert ('읽을 권한이 없습니다' in warning) == (code == 5)
    if code != 5:
        assert '자막 파일을 읽지 못했습니다. 파일과 저장 장치 상태를 확인해 주세요.' in warning
    assert any(issue.message == warning for issue in result.issues)


@pytest.mark.parametrize('code', [21, 23, 32, 1117])
def test_windows_directory_device_failure_is_not_permission_failure(library, monkeypatch, code):
    core, video = library
    core.add_file(video)
    original = os.scandir
    detail = windows_os_error(code, video.parent)[1]

    def scan(path):
        if Path(path) == video.parent:
            raise windows_os_error(code, path)[0]
        return original(path)

    monkeypatch.setattr(os, 'scandir', scan)
    result = core.scan()
    issue, = [issue for issue in result.issues if issue.message.startswith('외부 자막:')]
    assert '자막 폴더를 읽지 못했습니다. 폴더와 저장 장치 상태를 확인해 주세요.' in issue.message
    assert detail in issue.message
    assert str(video.parent) not in issue.message


@pytest.mark.parametrize('old_generation', [None, 1, 2])
def test_parser_generation_recovers_silent_loss_then_caches(library, monkeypatch, old_generation):
    core, video = library
    sidecar = video.with_suffix('.smi')
    content = '<SYNC Start=1000><P>첫 대사<SYNC Start=2000>P 없는 대사<SYNC Start=3000>&nbsp;'
    old = content.replace('P 없는 대사', ' ' * len('P 없는 대사'.encode('utf-8')))
    sidecar.write_bytes(old.encode('utf-8'))
    core.add_file(video)
    file, = core.external_subtitles(core.videos()[0].id)
    assert file.warning is None
    assert not core.search('P없는대사').results
    stamp = sidecar.stat()
    sidecar.write_bytes(content.encode('utf-8'))
    os.utime(sidecar, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert sidecar.stat().st_size == stamp.st_size
    if old_generation is not None:
        core.settings.set('external_subtitles.parser_generation', old_generation)
    core = make_core(video.parent.parent)
    original = Path.read_bytes
    reads = []
    def read(path):
        if path == sidecar:
            reads.append(path)
        return original(path)
    monkeypatch.setattr(Path, 'read_bytes', read)
    core.scan()
    assert reads == [sidecar]
    assert core.search('P없는대사').results[0].start == 2
    assert core.settings.get('external_subtitles.parser_generation') == 3
    core = make_core(video.parent.parent)
    core.scan()
    assert reads == [sidecar]


def test_partial_scan_does_not_finish_parser_generation(library, monkeypatch):
    core, video = library
    sibling = video.parent / 'other'
    sibling.mkdir()
    other = sibling / 'other.mkv'
    other.write_bytes(b'other video')
    sidecars = [video.with_suffix('.srt'), other.with_suffix('.srt')]
    for sidecar in sidecars:
        sidecar.write_bytes(srt().encode('utf-8'))
    core.add_watched_folder(video.parent)
    core.add_file(video)
    core.add_file(other)
    assert core.settings.get('external_subtitles.parser_generation') is None
    core.settings.set('external_subtitles.parser_generation', 1)
    original = Path.read_bytes
    reads = []
    def read(path):
        if path in sidecars:
            reads.append(path)
        return original(path)
    monkeypatch.setattr(Path, 'read_bytes', read)
    core.scan(folders=[sibling])
    assert reads == [sidecars[1]]
    assert core.settings.get('external_subtitles.parser_generation') == 1
    reads.clear()
    core.scan()
    assert set(reads) == set(sidecars) and len(reads) == 2
    assert core.settings.get('external_subtitles.parser_generation') == 3
    reads.clear()
    core.scan()
    assert reads == []


@pytest.mark.parametrize('interruption', [CancelledError, AsyncCancelledError, KeyboardInterrupt])
def test_interrupted_scan_does_not_finish_parser_generation(library, monkeypatch, interruption):
    core, video = library
    first, second = video.with_suffix('.a.srt'), video.with_suffix('.b.srt')
    for sidecar in (first, second):
        sidecar.write_bytes(srt().encode('utf-8'))
    core.add_file(video)
    core.settings.set('external_subtitles.parser_generation', 1)
    original = Path.read_bytes
    reads = []
    def interrupt(path):
        if path in (first, second):
            reads.append(path)
        if path == second:
            raise interruption()
        return original(path)
    monkeypatch.setattr(Path, 'read_bytes', interrupt)
    with pytest.raises(interruption):
        core.scan()
    assert reads == [first, second]
    assert core.settings.get('external_subtitles.parser_generation') == 1
    monkeypatch.setattr(Path, 'read_bytes', original)
    core = make_core(video.parent.parent)
    core.scan()
    assert core.settings.get('external_subtitles.parser_generation') == 3
    assert len(core.search('체중이동').results) == 2


@pytest.mark.parametrize('blocked', ['file', 'folder', 'disconnected'])
def test_inaccessible_scan_defers_only_failed_paths(library, monkeypatch, blocked):
    core, video = library
    sidecar = video.with_suffix('.srt')
    sidecar.write_bytes(srt().encode('utf-8'))
    core.add_watched_folder(video.parent)
    core.add_file(video)
    core.settings.set('external_subtitles.parser_generation', 1)
    with monkeypatch.context() as patch:
        if blocked == 'file':
            original = Path.read_bytes
            def read(path):
                if path == sidecar:
                    raise PermissionError(13, 'denied')
                return original(path)
            patch.setattr(Path, 'read_bytes', read)
        elif blocked == 'folder':
            original = os.scandir
            def scan(path):
                if Path(path) == video.parent:
                    raise PermissionError(13, 'denied')
                return original(path)
            patch.setattr(os, 'scandir', scan)
        else:
            moved = video.parent.with_name('disconnected')
            video.parent.rename(moved)
        try:
            assert core.scan().issues
            assert core.settings.get('external_subtitles.parser_generation') == 3
            pending = core.settings.get('external_subtitles.pending_reparse_paths')
            assert str(sidecar if blocked == 'file' else video.parent) in pending
        finally:
            if blocked == 'disconnected':
                moved.rename(video.parent)
    core.scan()
    assert core.settings.get('external_subtitles.parser_generation') == 3
    assert core.settings.get('external_subtitles.pending_reparse_paths') == []
    assert core.search('체중이동').results


@pytest.mark.parametrize('recovery_scope', ['full', 'partial'])
def test_disconnected_parser_generation_recovers_only_pending_folder(library, monkeypatch, recovery_scope):
    core, video = library
    other_folder = video.parent.with_name('offline')
    other_folder.mkdir()
    other = other_folder / 'other.mkv'
    other.write_bytes(b'other video')
    content = '<SYNC Start=1000><P>첫 대사<SYNC Start=2000>복구 대사<SYNC Start=3000>&nbsp;'
    old = content.replace('복구 대사', ' ' * len('복구 대사'.encode('utf-8')))
    sidecars = [path.with_suffix('.smi') for path in (video, other)]
    for path, sidecar in zip((video, other), sidecars):
        core.add_watched_folder(path.parent)
        sidecar.write_bytes(old.encode('utf-8'))
        core.add_file(path)
        stamp = sidecar.stat()
        sidecar.write_bytes(content.encode('utf-8'))
        os.utime(sidecar, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert sidecar.stat().st_size == stamp.st_size
    core.settings.set('external_subtitles.parser_generation', 1)
    moved = other_folder.with_name('removed')
    other_folder.rename(moved)
    original = Path.read_bytes
    reads = []
    def read(path):
        if path in sidecars:
            reads.append(path)
        return original(path)
    monkeypatch.setattr(Path, 'read_bytes', read)
    core.scan()
    assert reads == [sidecars[0]]
    assert len(core.search('복구대사').results) == 1
    assert core.settings.get('external_subtitles.parser_generation') == 3
    assert core.settings.get('external_subtitles.pending_reparse_paths') == [str(other_folder)]
    core = make_core(video.parent.parent)
    reads.clear()
    core.scan()
    assert reads == []
    # WindowsPath의 기존 비교 규칙으로 대소문자/구분자 차이도 같은 경로다.
    if os.name == 'nt':
        core.settings.set('external_subtitles.pending_reparse_paths', [str(other_folder).upper().replace('\\', '/')])
    moved.rename(other_folder)
    core.scan(**({'folders': [other_folder]} if recovery_scope == 'partial' else {}))
    assert reads == [sidecars[1]]
    assert len(core.search('복구대사').results) == 2
    assert core.settings.get('external_subtitles.pending_reparse_paths') == []
    reads.clear()
    core.scan()
    assert reads == []


@pytest.mark.parametrize('failure', ['subtitle', 'video'])
def test_access_failure_does_not_reparse_healthy_subtitles(library, monkeypatch, failure):
    core, video = library
    other = video.with_name('other.mkv')
    other.write_bytes(b'other video')
    sidecar, healthy = video.with_suffix('.srt'), other.with_suffix('.srt')
    for path in (sidecar, healthy):
        path.write_bytes(srt().encode('utf-8'))
    core.add_file(video)
    core.add_file(other)
    core.settings.set('external_subtitles.parser_generation', 1)
    original = Path.read_bytes
    reads = []
    def read(path):
        if path in (sidecar, healthy):
            reads.append(path)
        return original(path)
    monkeypatch.setattr(Path, 'read_bytes', read)
    with monkeypatch.context() as patch:
        if failure == 'subtitle':
            def denied(path):
                if path == sidecar:
                    raise PermissionError(13, 'denied')
                return read(path)
            patch.setattr(Path, 'read_bytes', denied)
        else:
            original_stat = Path.stat
            def denied_stat(path, *args, **kwargs):
                if path == video:
                    raise PermissionError(13, 'denied')
                return original_stat(path, *args, **kwargs)
            patch.setattr(Path, 'stat', denied_stat)
        assert core.scan().issues
        assert healthy in reads
        assert core.settings.get('external_subtitles.parser_generation') == 3
        assert str(sidecar if failure == 'subtitle' else video) in core.settings.get('external_subtitles.pending_reparse_paths')
        reads.clear()
        assert core.scan().issues
        assert reads == []  # 접근 실패 자체의 재시도는 허용하지만 정상 파일은 재파싱하지 않는다.
    core.scan()
    assert reads == [sidecar]
    assert core.settings.get('external_subtitles.pending_reparse_paths') == []
    reads.clear()
    core.scan()
    assert reads == []


def test_removed_watched_folder_clears_pending_reparse(library):
    core, video = library
    core.add_watched_folder(video.parent)
    video.with_suffix('.srt').write_bytes(srt().encode('utf-8'))
    core.add_file(video)
    core.settings.set('external_subtitles.parser_generation', 1)
    moved = video.parent.with_name('removed')
    video.parent.rename(moved)
    core.scan()
    assert core.settings.get('external_subtitles.pending_reparse_paths') == [str(video.parent)]
    core.remove_watched_folder(video.parent)
    core.scan()
    assert core.settings.get('external_subtitles.pending_reparse_paths') == []


def test_scan_issue_kinds_keep_subtitle_warnings_apart_from_failures(library, monkeypatch):
    # #201: 검사 안내는 코어가 정한 종류로 나뉜다. 외부 자막 경고는 접두어가 아니라 종류로 구별한다.
    core, video = library
    video.with_suffix(".srt").write_text(srt("정상 줄") + "\n끝 잔여 블록\n", encoding="utf-8")
    first = core.add_file(video)
    assert [issue.kind for issue in first.issues] == [ScanIssueKind.SUBTITLE]
    again = core.add_file(video)
    assert sorted(issue.kind.value for issue in again.issues) == ["note", "subtitle"]
    core.add_watched_folder(video.parent)
    broken = video.with_name("broken.mkv")
    broken.write_bytes(b"broken")
    read = Media.read

    def failing(self, path):
        if path == broken:
            raise OSError("media failed")
        return read(self, path)

    monkeypatch.setattr(Media, "read", failing)
    kinds = {issue.path: issue.kind for issue in core.scan().issues}
    assert kinds[broken] is ScanIssueKind.FAILURE and kinds[video.with_suffix(".srt")] is ScanIssueKind.SUBTITLE


def cues(*lines):
    return "\n\n".join(f"{number}\n00:00:{start:02},000 --> 00:00:{end:02},000\n{text}"
                       for number, (start, end, text) in enumerate(lines, 1))


def listed(core, query):
    results = core.search(query).results
    assert len({result.key for result in results}) == len(results)
    return results


def test_search_keys_follow_the_same_line_when_a_changed_file_is_read_again(library):
    core, video = library
    core.add_file(video)

    def rescanned(korean, english):
        video.with_suffix(".ko.srt").write_text(cues(*korean), encoding="utf-8")
        video.with_suffix(".en.srt").write_text(cues(*english), encoding="utf-8")
        core.scan()
        results = listed(core, "표적")
        assert len(results) == len(korean) + len(english)
        return {(result.language, result.start, result.text): result for result in results}
    first = rescanned([(30, 32, "표적 원래"), (30, 32, "표적 같은 시각"), (40, 42, "표적 바뀔 줄")], [(30, 32, "표적 원래")])
    second = rescanned([(10, 12, "표적 새 줄"), (30, 32, "표적 같은 시각"), (30, 32, "표적 원래"), (40, 42, "표적 바뀐 줄")],
                       [(20, 22, "표적 새 줄"), (30, 32, "표적 원래")])
    kept = first.keys() & second.keys()
    assert len(kept) == 3 and all(first[line].key == second[line].key for line in kept)
    old_keys = {result.key for result in first.values()}
    assert not old_keys & {second[line].key for line in second.keys() - kept}
    assert {result.text for result in core.still_found("표적", tuple(first.values()))} == {"표적 원래", "표적 같은 시각"}
    third = rescanned([(40, 42, "표적 바뀔 줄")], [(50, 52, "표적 마지막")])
    assert not (old_keys | {result.key for result in second.values()}) & {result.key for result in third.values()}


def test_repeated_identical_lines_each_keep_a_key_of_their_own(library):
    core, video = library
    core.add_file(video)
    keys = []
    for added in ([], [(10, 12, "앞줄")]):
        video.with_suffix(".ko.srt").write_text(cues(*added, *[(30, 32, "되풀이")] * 2), encoding="utf-8")
        core.scan()
        keys.append({result.key for result in listed(core, "되풀이")})
    assert len(keys[0]) == 2 and keys[0] == keys[1]

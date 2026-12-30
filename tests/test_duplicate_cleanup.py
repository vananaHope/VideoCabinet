from datetime import datetime, timezone
from itertools import count
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading

import pytest

from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.database import busy_timeout
from my_video_manager.duplicates import CleanupRequest, CodecState
from my_video_manager.media import MediaCodecs, parse_codecs
from my_video_manager.trash import RecycleBin, RecycleSettings

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)
SRT = '1\n00:00:01,000 --> 00:00:02,000\n안녕\n'


class Media:
    def __init__(self):
        self.probed, self.codecs = [], {}

    def read_codecs(self, path, *, cancellation):
        self.probed.append(path)
        result = self.codecs.get(path, MediaCodecs('h264', ('aac',)))
        if isinstance(result, Exception):
            raise result
        return result(cancellation) if callable(result) else result

    def read(self, path):
        return MediaInfo(100, 'matroska', 1920, 1080) if path.suffix == '.mkv' else None

    def capture(self, path, destination, seconds):
        destination.write_bytes(b'thumbnail')


class Trash:
    def __init__(self, folder):
        self.folder, self.refused = folder, {}
        self.preparing = self.before = self.after = lambda path: None
        folder.mkdir()

    def prepare(self, path):
        self.preparing(path)

        def move():
            self.before(path)
            if path in self.refused:
                raise OSError(self.refused[path])
            path.rename(self.folder / f'{len(list(self.folder.iterdir()))}-{path.name}')
            self.after(path)
        return move

    def __len__(self):
        return len(list(self.folder.iterdir()))


@pytest.fixture
def media():
    return Media()


@pytest.fixture
def trash(tmp_path):
    return Trash(tmp_path / 'trash')


@pytest.fixture
def core(tmp_path, media, trash):
    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3', trash=trash)
    yield core
    core.close()


@pytest.fixture
def videos(tmp_path):
    folder = tmp_path / 'videos'
    folder.mkdir()
    return folder


def write(path: Path, content='영상') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def scan(core, folder):
    if folder not in [watched.path for watched in core.watched_folders()]:
        core.add_watched_folder(folder)
    core.scan()


def group_of(core):
    group, = core.duplicate_groups()
    return group


def paths(group):
    return [location.path for location in group.locations]


def test_groups_are_videos_with_two_or_more_locations(core, videos):
    first, second = write(videos / 'a.mkv', '같은 내용'), write(videos / 'sub/b.mkv', '같은 내용')
    write(videos / 'only.mkv', '하나뿐')
    gone = write(videos / 'gone.mkv', '사라질 영상')
    scan(core, videos)
    gone.unlink()
    core.scan()

    group = group_of(core)
    assert paths(group) == [first, second]
    assert [location.size for location in group.locations] == [first.stat().st_size] * 2
    assert (group.duration, group.format, group.width, group.height) == (100, 'matroska', 1920, 1080)
    assert group.bitrate == first.stat().st_size * 8 / 100
    assert core.duplicate_video_count() == 1

    core.exclude_video(group.video_id)
    assert core.duplicate_groups() == () and core.duplicate_video_count() == 0


def test_group_summarizes_the_records_of_the_video(core, videos):
    write(videos / 'a.mkv'), write(videos / 'b.mkv')
    scan(core, videos)
    group = group_of(core)
    assert (group.tag_count, group.highlight_count, group.has_subtitles, group.has_translation) == (0, 0, False, False)
    assert not group.status.finished and not group.status.abandoned

    core.add_video_tag(group.video_id, '강의')
    core.playback.start(group.video_id, 0)
    core.execute_highlight_command(core.command_for_key('Insert'))
    core.playback.report(40)
    core.playback.end()
    group = group_of(core)
    assert (group.tag_count, group.highlight_count) == (1, 1)
    assert group.status.abandoned


def test_group_tells_subtitles_and_translation(tmp_path, videos, media):
    from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
    from my_video_manager.translation import TranslatedLine

    class Transcriber:
        def transcribe(self, path, spoken_language, *, cancellation, progress=None):
            return TranscriberResult('en', (TranscriptSegment(1, 3, 'remember'),), model='large-v3')

    class Translator:
        def translate(self, lines, *args, **kwargs):
            return tuple(TranslatedLine(line.id, '기억') for line in lines)

    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3',
                   transcriber=Transcriber(), translator=Translator())
    write(videos / 'a.mkv'), write(videos / 'b.mkv')
    scan(core, videos)
    video_id = group_of(core).video_id
    core.request_subtitles(video_id)
    core.process_next_subtitle()
    group = group_of(core)
    assert group.has_subtitles and not group.has_translation
    core.request_translation(video_id)
    core.process_next_translation()
    assert group_of(core).has_translation
    core.close()


@pytest.mark.parametrize('files, kept', [
    (['a.mkv', 'longer/name.mkv', 'longer/name.srt'], 'longer/name.mkv'),
    (['longer/a.mkv', 'z.mkv'], 'z.mkv'),
    (['c.mkv', 'b.mkv'], 'b.mkv'),
])
def test_first_choice_of_the_location_to_keep_is_deterministic(core, videos, files, kept):
    for name in files:
        write(videos / name, SRT if name.endswith('.srt') else '영상')
    scan(core, videos)
    assert group_of(core).keep == videos / kept


def test_location_lists_the_external_subtitles_it_would_keep_connected(core, videos):
    write(videos / 'a.mkv'), write(videos / 'a (1).mkv'), write(videos / 'sub/b.mkv')
    copied, beside = write(videos / 'a (1).ko.srt', SRT), write(videos / 'sub/b.srt', SRT)
    scan(core, videos)
    connected = {location.path.name: location.subtitles_if_kept for location in group_of(core).locations}
    assert connected == {'a.mkv': (copied,), 'a (1).mkv': (copied,), 'b.mkv': (beside,)}


def kept_subtitles(group):
    return {location.path.name: [path.name for path in location.subtitles_if_kept] for location in group.locations}


def test_a_subtitle_that_another_video_would_take_is_not_promised(core, videos):
    short, long = write(videos / 'a.mkv'), write(videos / 'a-b-c.mkv')
    write(videos / 'a-b.mkv', '다른 영상')
    subtitle = write(videos / 'a-b-c.ko.srt', SRT)
    scan(core, videos)
    group = group_of(core)
    assert kept_subtitles(group) == {'a.mkv': [], 'a-b-c.mkv': ['a-b-c.ko.srt']}
    assert group.keep == long

    core.clean_duplicates(CleanupRequest(group.video_id, (short,), (long,), (subtitle,)))
    assert core.external_subtitle_summaries(group.video_id) == ()


@pytest.mark.parametrize('others', [(), ('a.b.mkv',), ('A (1).avi.mkv',), ('a.b.c.mkv', 'a.b.mkv'), ('sub/a.b.mkv',)])
@pytest.mark.parametrize('keep', ['a.mkv', 'a.b.mp4.mkv', 'sub/a.mkv'])
def test_promised_subtitles_are_the_ones_connected_after_cleanup(core, videos, others, keep):
    for name in ('a.mkv', 'a.b.mp4.mkv', 'sub/a.mkv'):
        write(videos / name)
    for index, name in enumerate(others):
        write(videos / name, f'다른 영상 {index}')
    for name in ('a.srt', 'a.ko.srt', 'a.b.en.srt', 'a.b.mp4.ja.srt', 'A (1).ko.srt', 'a.b.c.srt', 'ab.srt', 'sub/a.b.srt'):
        write(videos / name, SRT)
    scan(core, videos)
    group = group_of(core)
    kept = videos / keep
    promised = next(location.subtitles_if_kept for location in group.locations if location.path == kept)
    connected = {path for location in group.locations for path in location.subtitles_if_kept}
    assert connected == {file.path for file in core.external_subtitles(group.video_id)}

    discard = tuple(path for path in paths(group) if path != kept)
    result = core.clean_duplicates(CleanupRequest(group.video_id, (kept,), discard, tuple(connected.difference(promised))))
    assert result.moved == discard
    assert {file.path for file in core.external_subtitles(group.video_id)} == set(promised)


def test_groups_that_free_more_space_come_first(core, videos):
    for name, size in (('small', 10), ('large', 1000)):
        write(videos / f'{name}.mkv', bytes(size)), write(videos / f'{name}-copy.mkv', bytes(size))
    scan(core, videos)
    assert [group.locations[0].size for group in core.duplicate_groups()] == [1000, 10]


def three_copies(core, videos):
    copies = [write(videos / name) for name in ('a.mkv', 'b.mkv', 'c.mkv')]
    scan(core, videos)
    return group_of(core).video_id, *copies


def locations(core, video_id):
    return [location.path for location in core.video(video_id).locations]


def test_clean_moves_copies_to_the_trash_and_forgets_only_their_locations(core, videos, trash):
    video_id, keep, second, third = three_copies(core, videos)
    core.add_video_tag(video_id, '강의')
    size = keep.stat().st_size

    result = core.clean_duplicates(CleanupRequest(video_id, (keep,), (second, third)))

    assert result.moved == (second, third) and result.failures == () and result.moved_bytes == size * 2
    assert keep.exists() and not second.exists() and not third.exists() and len(trash) == 2
    assert locations(core, video_id) == [keep]
    assert core.duplicate_groups() == ()
    assert [tag.name for tag in core.video_tags_map()[video_id]] == ['강의']
    write(second)
    core.scan()
    assert locations(core, video_id) == [keep, second]


def test_a_file_restored_from_the_trash_as_it_was_is_found_again(core, videos, trash):
    video_id, keep, second, third = three_copies(core, videos)
    before = second.stat()
    core.clean_duplicates(CleanupRequest(video_id, (keep, third), (second,)))
    assert locations(core, video_id) == [keep, third]
    restored, = trash.folder.iterdir()
    restored.rename(second)
    assert (second.stat().st_size, second.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    core.scan()
    assert locations(core, video_id) == [keep, second, third]


def test_clean_can_keep_several_locations(core, videos):
    video_id, first, second, third = three_copies(core, videos)
    core.clean_duplicates(CleanupRequest(video_id, (first, third), (second,)))
    assert locations(core, video_id) == paths(group_of(core)) == [first, third]


def test_partial_failure_keeps_the_failed_location_and_tells_why(core, videos, trash):
    video_id, keep, second, third = three_copies(core, videos)
    trash.refused[second] = '다른 프로그램이 파일을 쓰고 있습니다.'

    result = core.clean_duplicates(CleanupRequest(video_id, (keep,), (second, third)))

    assert result.moved == (third,)
    assert [(failure.path, failure.reason) for failure in result.failures] == [
        (second, '다른 프로그램이 파일을 쓰고 있습니다.')]
    assert second.exists() and locations(core, video_id) == paths(group_of(core)) == [keep, second]


def test_a_moved_copy_that_could_not_be_recorded_is_not_a_failure_to_move(core, videos, trash):
    video_id, keep, *copies = three_copies(core, videos)
    other = sqlite3.connect(core.database, isolation_level=None)
    trash.before = lambda path: other.in_transaction or other.execute('BEGIN IMMEDIATE')
    with busy_timeout(0.05):
        result = core.clean_duplicates(CleanupRequest(video_id, (keep,), tuple(copies)))
    other.execute('ROLLBACK')
    other.close()

    assert result.moved == tuple(copies) and result.failures == () and len(trash) == 2
    assert [failure.path for failure in result.unrecorded] == copies
    assert all('휴지통으로 옮겼지만' in failure.reason for failure in result.unrecorded)
    core.scan()
    assert locations(core, video_id) == [keep]


def test_clean_disconnects_subtitles_beside_the_moved_copy_without_touching_them(core, videos):
    keep, copy = write(videos / 'a.mkv'), write(videos / 'sub/b.mkv')
    beside, copied = write(videos / 'a.srt', SRT), write(videos / 'sub/b.srt', SRT)
    scan(core, videos)
    video_id = group_of(core).video_id
    assert len(core.external_subtitle_summaries(video_id)) == 2

    core.clean_duplicates(CleanupRequest(video_id, (keep,), (copy,), (copied,)))

    assert [file.name for file in core.external_subtitle_summaries(video_id)] == ['a.srt']
    assert beside.exists() and copied.exists()


def test_cleanup_is_refused_when_other_subtitles_would_be_disconnected(core, videos, trash):
    keep, copy = write(videos / 'a.mkv'), write(videos / 'sub/b.mkv')
    scan(core, videos)
    video_id = group_of(core).video_id
    changed = '끊길 자막이 확인한 것과 달라'
    subtitle = write(videos / 'sub/b.srt', SRT)
    assert changed in refused(core, video_id, (keep,), (copy,), trash)
    assert next(location.subtitles_if_kept for location in group_of(core).locations if location.path == copy) == (subtitle,)
    beside = write(videos / 'sub/b.en.srt', SRT)
    core.scan()
    assert changed in refused(core, video_id, (keep,), (copy,), trash, (subtitle,))
    beside.unlink()
    subtitle.unlink()
    core.scan()
    assert changed in refused(core, video_id, (keep,), (copy,), trash, (subtitle,))
    assert core.clean_duplicates(CleanupRequest(video_id, (keep,), (copy,))).moved == (copy,)


def test_subtitles_of_a_kept_copy_on_an_absent_drive_stay_connected(core, videos, trash):
    keep, copy, absent = write(videos / 'a.mkv'), write(videos / 'b.mkv'), write(videos.parent / 'drive/c.mkv')
    subtitle = write(videos.parent / 'drive/c.srt', SRT)
    scan(core, videos.parent / 'drive')
    scan(core, videos)
    video_id = group_of(core).video_id
    absent.parent.rename(videos.parent / 'unplugged')
    assert core.clean_duplicates(CleanupRequest(video_id, (keep, absent), (copy,))).moved == (copy,)
    assert [file.path for file in core.external_subtitles(video_id)] == [subtitle]


def refused(core, video_id, keep, discard, trash, disconnects=()):
    before = locations(core, video_id)
    with pytest.raises(ValueError) as error:
        core.clean_duplicates(CleanupRequest(video_id, keep, discard, disconnects))
    assert locations(core, video_id) == before and len(trash) == 0
    return str(error.value)


def left_in_place(core, video_id, keep, discard, trash):
    before = locations(core, video_id)
    result = core.clean_duplicates(CleanupRequest(video_id, keep, discard))
    assert result.moved == () and result.moved_bytes == 0
    assert locations(core, video_id) == before and len(trash) == 0
    assert [failure.path for failure in result.failures] == list(discard)
    return [failure.reason for failure in result.failures]


def test_the_last_location_cannot_be_moved(core, videos, trash):
    video_id, first, second, third = three_copies(core, videos)
    with pytest.raises(ValueError, match='남길 위치를 하나 이상'):
        CleanupRequest(video_id, (), (first, second, third))
    assert '복사본 목록이 바뀌었습니다' in refused(core, video_id, (videos / 'none.mkv',), (first, second, third), trash)


def test_copies_stay_when_no_kept_file_really_exists(core, videos, trash):
    video_id, first, second, third = three_copies(core, videos)
    first.unlink()
    reasons = left_in_place(core, video_id, (first,), (second, third), trash)
    assert all('남길 위치에 같은 내용의 파일이 없어' in reason for reason in reasons)
    write(first, '다른 내용으로 바뀐 파일')
    left_in_place(core, video_id, (first,), (second, third), trash)


def test_a_kept_file_that_disappears_midway_stops_the_rest(core, videos, monkeypatch):
    video_id, keep, second, third = three_copies(core, videos)
    change_just_before_access(monkeypatch, third, 1, keep.unlink)
    result = core.clean_duplicates(CleanupRequest(video_id, (keep,), (second, third)))
    assert result.moved == (second,) and [failure.path for failure in result.failures] == [third]
    assert third.exists()


def test_a_copy_with_changed_content_is_not_moved(core, videos, trash):
    video_id, keep, second, third = three_copies(core, videos)
    changed = '영싱'.encode()
    assert len(changed) == second.stat().st_size
    stat = second.stat()
    write(second, changed)
    os.utime(second, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = core.clean_duplicates(CleanupRequest(video_id, (keep,), (second, third)))
    assert result.moved == (third,) and second.read_bytes() == changed
    assert '내용이 바뀌어' in result.failures[0].reason


def test_an_overwrite_that_keeps_size_and_time_after_the_check_is_accepted_and_stays_in_the_trash(core, videos, trash):
    video_id, keep, copy, third = three_copies(core, videos)
    before, changed = copy.stat(), '영싱'.encode()

    def overwrite(path):
        write(path, changed)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    trash.preparing = overwrite
    result = core.clean_duplicates(CleanupRequest(video_id, (keep, third), (copy,)))
    in_trash = [path.read_bytes() for path in trash.folder.iterdir()]
    assert (result.moved, result.failures, in_trash) == ((copy,), (), [changed]), (
        '지문을 읽은 뒤 크기·수정 시각·파일을 그대로 둔 덮어쓰기는 막지 않고 휴지통에서 되찾게 하기로 한 경계다. '
        '이 틈을 막으려고 지문을 다시 읽거나 파일을 잠그지 않는다. 막아야 한다면 코드보다 '
        "docs/adr/0014-safe-trash-and-exclude-for-duplicate-cleanup.md의 '경계'를 먼저 바꿔라.")


def test_a_missing_copy_is_reported_and_its_location_stays(core, videos, trash):
    video_id, keep, second, third = three_copies(core, videos)
    second.unlink()
    result = core.clean_duplicates(CleanupRequest(video_id, (keep,), (second, third)))
    assert result.moved == (third,) and '찾을 수 없습니다' in result.failures[0].reason
    assert locations(core, video_id) == [keep, second]


def test_the_same_physical_file_is_not_moved(core, videos, trash):
    keep = write(videos / 'a.mkv')
    linked = videos / 'linked.mkv'
    os.link(keep, linked)
    scan(core, videos)
    reason, = left_in_place(core, group_of(core).video_id, (keep,), (linked,), trash)
    assert '같은 실제 파일' in reason


@pytest.mark.parametrize('reel', [False, True])
def test_a_playing_video_is_not_cleaned(core, videos, trash, reel):
    video_id, keep, *copies = three_copies(core, videos)
    core.playback.start(video_id, 0)
    if reel:
        core.execute_highlight_command(core.command_for_key('Insert'))
        core.playback.end()
        core.start_reel()
        assert core.reel_playback is not None
    assert '재생 중인 영상' in refused(core, video_id, (keep,), tuple(copies), trash)
    core.playback.end()
    assert core.clean_duplicates(CleanupRequest(video_id, (keep,), tuple(copies))).moved == tuple(copies)


def test_playback_that_starts_midway_stops_the_rest(core, videos, trash):
    video_id, keep, second, third = three_copies(core, videos)
    trash.before = lambda path: core.playback.start(video_id, 0)
    result = core.clean_duplicates(CleanupRequest(video_id, (keep,), (second, third)))
    assert result.moved == (second,) and locations(core, video_id) == [keep, third]
    assert '재생을 시작한 영상' in result.failures[0].reason


def test_other_videos_can_play_during_cleanup(core, videos):
    video_id, keep, *copies = three_copies(core, videos)
    write(videos / 'other.mkv', '다른 영상')
    core.scan()
    other = next(video.id for video in core.videos() if video.id != video_id)
    core.playback.start(other, 0)
    assert len(core.clean_duplicates(CleanupRequest(video_id, (keep,), tuple(copies))).moved) == 2


def test_cleanup_and_scan_do_not_overlap(core, media, videos, trash):
    video_id, keep, *copies = three_copies(core, videos)
    reading, release = threading.Event(), threading.Event()
    original = media.read

    def slow(path):
        reading.set()
        assert release.wait(30)
        return original(path)

    media.read = slow
    write(videos / 'new.mkv', '새 영상')
    scanning = threading.Thread(target=core.scan)
    scanning.start()
    try:
        assert reading.wait(30)
        assert '검사 중입니다' in refused(core, video_id, (keep,), tuple(copies), trash)
    finally:
        release.set()
        scanning.join()

    media.read, scanned, scans = original, threading.Event(), []

    def rescan(path):
        if not scans:
            scans.append(threading.Thread(target=lambda: (core.scan(), scanned.set())))
            scans[0].start()
        assert not scanned.wait(0.1)

    trash.before = rescan
    assert core.clean_duplicates(CleanupRequest(video_id, (keep,), tuple(copies))).moved == tuple(copies)
    assert scanned.wait(30)
    scans[0].join()
    assert locations(core, video_id) == [keep]


def test_only_the_current_group_is_accepted(core, videos, trash):
    video_id, first, second, third = three_copies(core, videos)
    other, other_copy = write(videos / 'x.mkv', '다른 영상'), write(videos / 'y.mkv', '다른 영상')
    outside = write(videos.parent / 'outside/z.mkv')
    core.scan()
    changed = '복사본 목록이 바뀌었습니다'
    assert changed in refused(core, video_id, (first,), (second, third, outside), trash)
    assert changed in refused(core, video_id, (first,), (second, third, other), trash)
    assert changed in refused(core, video_id, (first,), (second,), trash)
    other_id = next(video.id for video in core.videos() if video.id != video_id)
    assert changed in refused(core, other_id, (first,), (second, third), trash)
    write(videos / 'd.mkv')
    core.scan()
    assert changed in refused(core, video_id, (first,), (second, third), trash)
    core.exclude_video(video_id)
    assert changed in refused(core, video_id, (first,), (second, third, videos / 'd.mkv'), trash)
    assert other.exists() and other_copy.exists() and outside.exists()


def test_cleanup_is_refused_without_a_trash(tmp_path, media, videos):
    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3')
    video_id, keep, *copies = three_copies(core, videos)
    with pytest.raises(ValueError, match='휴지통을 쓸 수 없어'):
        core.clean_duplicates(CleanupRequest(video_id, (keep,), tuple(copies)))
    assert all(path.exists() for path in (keep, *copies)) and locations(core, video_id) == [keep, *copies]
    core.close()


@pytest.mark.parametrize('settings, reason', [
    (RecycleSettings(available=False), '휴지통이 없는 드라이브'),
    (RecycleSettings(deletes_immediately=True), '버리지 않기'),
    (RecycleSettings(capacity_bytes=1), '최대 크기보다 큰'),
])
def test_files_that_windows_would_delete_for_good_are_not_moved(tmp_path, settings, reason):
    path = write(tmp_path / 'a.mkv')
    with pytest.raises(OSError, match=reason):
        RecycleBin(lambda path: settings).prepare(path)
    assert path.exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows 휴지통')
def test_unreadable_recycle_settings_are_not_taken_as_safe(tmp_path, monkeypatch):
    import winreg
    path = write(tmp_path / 'a.mkv')

    def denied(*args):
        raise PermissionError('설정을 읽을 권한이 없습니다')
    monkeypatch.setattr(winreg, 'OpenKey', denied)
    monkeypatch.setattr('my_video_manager.trash.QFile', None)
    with pytest.raises(OSError, match='휴지통 설정을 읽지 못해'):
        RecycleBin().prepare(path)
    assert path.exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows 휴지통')
def test_recycle_bin_leaves_a_file_in_use_and_a_network_path(tmp_path):
    path = write(tmp_path / 'a.mkv')
    with path.open('rb'), pytest.raises(OSError, match='다른 프로그램'):
        RecycleBin().prepare(path)()
    with pytest.raises(OSError, match='휴지통이 없는 드라이브'):
        RecycleBin().prepare(Path(r'\\localhost\none$') / 'a.mkv')
    assert path.exists()


def read_codecs(core, video_id, cancellation=None):
    readings = core.read_duplicate_codecs(video_id, cancellation=cancellation or threading.Event())
    return {reading.path: reading for reading in readings}


def test_codecs_are_read_only_on_demand_and_tell_failures_apart(core, media, videos):
    video_id, first, second, third = three_copies(core, videos)
    core.duplicate_groups()
    assert media.probed == []
    media.codecs[second] = RuntimeError('moov atom not found')
    third.unlink()

    readings = read_codecs(core, video_id)

    assert [reading.state for reading in readings.values()] == [CodecState.READ, CodecState.FAILED, CodecState.MISSING]
    assert readings[first].codecs == MediaCodecs('h264', ('aac',))
    assert readings[second].message == 'moov atom not found'


def test_the_same_file_is_not_probed_again_until_it_changes(core, media, videos):
    video_id, first, second, third = three_copies(core, videos)
    media.codecs[second] = RuntimeError('손상된 파일')
    media.codecs[third] = TimeoutError('제한 시간을 넘겼습니다.')
    before = read_codecs(core, video_id)
    media.probed.clear()
    assert read_codecs(core, video_id) == before and media.probed == [third]
    write(first, '바뀐 내용')
    read_codecs(core, video_id)
    assert media.probed == [third, first, third]


def test_cancelled_codec_reading_stops_and_can_start_over(core, media, videos):
    video_id, first, second, third = three_copies(core, videos)
    cancellation = threading.Event()

    def cancelled(event):
        cancellation.set()

    media.codecs[second] = cancelled
    assert list(read_codecs(core, video_id, cancellation)) == [first]
    assert media.probed == [first, second]
    del media.codecs[second]
    assert list(read_codecs(core, video_id)) == [first, second, third]


def test_a_copy_being_probed_is_moved_after_the_probe(core, media, videos, trash):
    video_id, keep, *copies = three_copies(core, videos)
    probing, release, events = threading.Event(), threading.Event(), []

    def slow(cancellation):
        probing.set()
        assert release.wait(30)
        events.append('probed')
        return MediaCodecs('h264')

    media.codecs[keep] = slow
    trash.before = lambda path: events.append('moved')
    reader = threading.Thread(target=lambda: read_codecs(core, video_id))
    reader.start()
    assert probing.wait(30)
    cleaner = threading.Thread(target=lambda: core.clean_duplicates(CleanupRequest(video_id, (keep,), tuple(copies))))
    cleaner.start()
    cleaner.join(0.2)
    assert events == [] and cleaner.is_alive()
    release.set()
    reader.join(30)
    cleaner.join(30)
    assert events == ['probed', 'moved', 'moved']


def replace_with_link(path, target):
    path.unlink()
    os.link(target, path)


CHANGES = [
    (lambda core, video_id, keep, copy: keep.unlink(), '남길 위치에 같은 내용의 파일이 없어'),
    (lambda core, video_id, keep, copy: write(keep, '바뀐 내용'), '남길 위치에 같은 내용의 파일이 없어'),
    (lambda core, video_id, keep, copy: write(copy, '바뀐 내용'), '내용이 바뀌어'),
    (lambda core, video_id, keep, copy: core.playback.start(video_id, 0), '재생을 시작한 영상'),
    (lambda core, video_id, keep, copy: replace_with_link(copy, keep), '같은 실제 파일'),
]


@pytest.mark.parametrize('change, reason', CHANGES)
def test_a_change_while_waiting_for_a_probe_stops_the_move(core, media, videos, trash, change, reason):
    keep, copy = write(videos / 'a.mkv'), write(videos / 'b.mkv')
    scan(core, videos)
    video_id = group_of(core).video_id
    result = clean_during_probe(core, media, CleanupRequest(video_id, (keep,), (copy,)),
                                lambda: change(core, video_id, keep, copy))
    assert result.moved == () and copy.exists() and len(trash) == 0
    assert reason in result.failures[0].reason


def test_a_subtitle_that_appears_while_waiting_for_a_probe_is_confirmed_again(core, media, videos, trash):
    keep, copy = write(videos / 'a.mkv'), write(videos / 'sub/b.mkv')
    scan(core, videos)
    video_id = group_of(core).video_id
    subtitle = copy.with_suffix('.srt')
    error = clean_during_probe(core, media, CleanupRequest(video_id, (keep,), (copy,)), lambda: write(subtitle, SRT))
    assert '끊길 자막이 확인한 것과 달라' in str(error)
    assert copy.exists() and len(trash) == 0 and locations(core, video_id) == [keep, copy]
    assert [file.path for file in core.external_subtitles(video_id)] == [subtitle]


def clean_during_probe(core, media, request, change):
    probing, release, results = threading.Event(), threading.Event(), []

    def clean():
        try:
            results.append(core.clean_duplicates(request))
        except ValueError as error:
            results.append(error)

    def slow(cancellation):
        probing.set()
        assert release.wait(30)
        return MediaCodecs('h264')

    media.codecs[request.keep[0]] = slow
    reader = threading.Thread(target=lambda: read_codecs(core, request.video_id))
    reader.start()
    assert probing.wait(30)
    cleaner = threading.Thread(target=clean)
    cleaner.start()
    cleaner.join(0.2)
    assert cleaner.is_alive()
    change()
    release.set()
    reader.join(30)
    cleaner.join(30)
    return results[0]


def change_just_before_access(monkeypatch, path, nth, change):
    asked, changed = [], threading.Event()

    def watch(original):
        def ask(target, *args, **kwargs):
            if not changed.is_set() and Path(target) == path:
                asked.append(target)
                if len(asked) == nth:
                    changed.set()
                    change()
            return original(target, *args, **kwargs)
        return ask
    for owner, name in ((Path, 'stat'), (Path, 'open'), (os.path, 'realpath')):
        monkeypatch.setattr(owner, name, watch(getattr(owner, name)))
    return changed


def play(core, video_id, keep, copy, other, link):
    core.playback.start(video_id, 0)


def replace_copy(core, video_id, keep, copy, other, link):
    write(copy, '확인하지 않은 내용')


def relink_copy(core, video_id, keep, copy, other, link):
    outside = write(copy.parent.with_name('outside') / copy.name, '확인하지 않은 내용')
    copy.parent.rename(copy.parent.with_name('before'))
    link(copy.parent, outside.parent)


def lose_kept_content(core, video_id, keep, copy, other, link):
    write(keep, '바뀐 내용')


def link_copy_to_kept(core, video_id, keep, copy, other, link):
    replace_with_link(copy, keep)


LATE_CHANGES = [(play, '재생을 시작한 영상'), (replace_copy, '내용이 바뀌어'), (relink_copy, '다른 곳으로 연결돼'),
                (lose_kept_content, '남길 위치에 같은 내용의 파일이 없어'), (link_copy_to_kept, '내용이 바뀌어')]


@pytest.mark.parametrize('change, reason', LATE_CHANGES)
def test_a_change_while_the_trash_is_checked_stops_the_move(core, videos, trash, make_directory_link, change, reason):
    keep, copy, other = write(videos / 'one/a.mkv'), write(videos / 'two/b.mkv'), write(videos / 'three/c.mkv')
    scan(core, videos)
    video_id = group_of(core).video_id
    trash.preparing = lambda path: change(core, video_id, keep, copy, other, make_directory_link)
    assert reason in left_in_place(core, video_id, (keep, other), (copy,), trash)[0]


@pytest.mark.parametrize('change, asked', [(change, asked) for change, _ in LATE_CHANGES for asked in ('keep', 'copy', 'other')
                                           if (change, asked) != (lose_kept_content, 'copy')])
def test_a_change_at_any_file_access_stops_the_move(core, videos, trash, monkeypatch, make_directory_link, change, asked):
    for nth in count(1):
        folder = videos / str(nth)
        files = dict(keep=write(folder / 'one/a.mkv', f'영상 {nth}'), copy=write(folder / 'two/b.mkv', f'영상 {nth}'),
                     other=write(folder / 'three/c.mkv', f'영상 {nth}'))
        scan(core, videos)
        video_id = next(group.video_id for group in core.duplicate_groups() if files['copy'] in paths(group))
        if change is lose_kept_content:
            files['other'].unlink()
        changed = []

        def change_now():
            try:
                change(core, video_id, **files, link=make_directory_link)
            except PermissionError:
                return
            changed.append(True)
        before = len(trash)
        with monkeypatch.context() as patch:
            reached = change_just_before_access(patch, files[asked], nth, change_now)
            result = core.clean_duplicates(CleanupRequest(video_id, (files['keep'], files['other']), (files['copy'],)))
        core.playback.end()
        assert (result.moved, len(trash)) == (((), before) if changed else ((files['copy'],), before + 1)), (nth, result)
        if not reached.is_set():
            assert nth > 1
            break


def link_other_to_copy(copy, other, link):
    other.unlink(missing_ok=True)
    os.link(copy, other)


def relink_other(copy, other, link):
    outside = write(other.parent.with_name('outside') / other.name)
    other.parent.rename(other.parent.with_name('before'))
    link(other.parent, outside.parent)


@pytest.mark.parametrize('moment', ['opening', 'preparing'])
@pytest.mark.parametrize('change, other_exists, reason', [
    (link_other_to_copy, True, '같은 실제 파일'), (link_other_to_copy, False, '같은 실제 파일'),
    (relink_other, True, '다른 곳으로 연결돼')])
def test_a_late_change_to_another_kept_location_stops_the_move(
        core, videos, trash, monkeypatch, make_directory_link, moment, change, other_exists, reason):
    keep, copy, other = write(videos / 'one/a.mkv'), write(videos / 'two/b.mkv'), write(videos / 'three/c.mkv')
    scan(core, videos)
    video_id = group_of(core).video_id
    if not other_exists:
        other.unlink()
    changed, original = [], Path.open

    def change_once(path):
        if not changed:
            changed.append(path)
            change(copy, other, make_directory_link)

    def open_file(path, *args, **kwargs):
        if path == keep:
            change_once(path)
        return original(path, *args, **kwargs)
    if moment == 'opening':
        monkeypatch.setattr(Path, 'open', open_file)
    else:
        trash.preparing = change_once
    assert reason in left_in_place(core, video_id, (keep, other), (copy,), trash)[0]
    assert changed


@pytest.mark.parametrize('order', [1, -1])
@pytest.mark.parametrize('dangling', [False, True])
def test_one_relinked_location_to_keep_stops_the_move(core, videos, trash, make_directory_link, order, dangling):
    keep, copy, linked = write(videos / 'one/a.mkv'), write(videos / 'two/b.mkv'), write(videos / 'three/c.mkv')
    scan(core, videos)
    outside = write(videos.parent / 'outside/c.mkv')
    linked.parent.rename(videos.parent / 'before')
    make_directory_link(linked.parent, outside.parent)
    if dangling:
        outside.parent.rename(videos.parent / 'elsewhere')
    reason, = left_in_place(core, group_of(core).video_id, (keep, linked)[::order], (copy,), trash)
    assert '남길 위치를 쓸 수 없습니다' in reason and '다른 곳으로 연결돼' in reason


def test_a_relinked_only_location_to_keep_is_the_reason_even_with_other_content(core, videos, trash, make_directory_link):
    keep, copy = write(videos / 'one/a.mkv'), write(videos / 'two/b.mkv')
    scan(core, videos)
    outside = write(videos.parent / 'outside/a.mkv', '다른 내용')
    keep.parent.rename(videos.parent / 'before')
    make_directory_link(keep.parent, outside.parent)
    reason, = left_in_place(core, group_of(core).video_id, (keep,), (copy,), trash)
    assert '남길 위치를 쓸 수 없습니다' in reason and '다른 곳으로 연결돼' in reason


@pytest.mark.parametrize('order', [1, -1])
def test_an_absent_location_to_keep_does_not_stop_the_move(core, videos, order):
    keep, copy, absent = write(videos / 'one/a.mkv'), write(videos / 'two/b.mkv'), write(videos / 'three/c.mkv')
    scan(core, videos)
    absent.parent.rename(videos.parent / 'unplugged')
    request = CleanupRequest(group_of(core).video_id, (keep, absent)[::order], (copy,))
    assert core.clean_duplicates(request).moved == (copy,)


def subtitle_lines(core, video_id):
    return {file.path: [line.text for track in file.subtitles for line in track.lines]
            for file in core.external_subtitles(video_id)}


def test_an_outdated_request_leaves_the_subtitles_of_an_absent_drive(core, videos, trash):
    keep, copy = write(videos / 'a.mkv'), write(videos / 'b.mkv')
    scan(core, videos)
    video_id = group_of(core).video_id
    unseen, subtitle = write(videos.parent / 'drive/c.mkv'), write(videos.parent / 'drive/c.srt', SRT)
    scan(core, unseen.parent)
    unseen.parent.rename(videos.parent / 'unplugged')
    assert '복사본 목록이 바뀌었습니다' in refused(core, video_id, (keep,), (copy,), trash)
    assert subtitle_lines(core, video_id) == {subtitle: ['안녕']}


def test_a_refused_request_does_not_read_subtitles(core, videos, trash):
    video_id, keep, *copies = three_copies(core, videos)
    write(videos / 'b.srt', SRT)
    core.playback.start(video_id, 0)
    assert '재생 중인 영상' in refused(core, video_id, (keep,), tuple(copies), trash)
    core.playback.end()
    assert '복사본 목록이 바뀌었습니다' in refused(core, video_id, (keep,), tuple(copies[:1]), trash)
    assert core.external_subtitles(video_id) == ()


def test_subtitles_behind_a_relinked_folder_are_not_read(core, videos, trash, make_directory_link):
    keep, copy, linked = write(videos / 'a.mkv'), write(videos / 'b.mkv'), write(videos / 'sub/c.mkv')
    subtitle = write(linked.with_suffix('.srt'), SRT)
    scan(core, videos)
    video_id = group_of(core).video_id
    outside = write(videos.parent / 'outside/c.mkv')
    write(outside.with_suffix('.srt'), SRT.replace('안녕', '다른 폴더의 자막'))
    linked.parent.rename(videos.parent / 'before')
    make_directory_link(linked.parent, outside.parent)

    result = core.clean_duplicates(CleanupRequest(video_id, (keep,), (linked, copy), (subtitle,)))

    assert result.moved == (copy,) and '다른 곳으로 연결돼' in result.failures[0].reason
    assert subtitle_lines(core, video_id) == {subtitle: ['안녕']}


@pytest.mark.parametrize('failing, operation', [('sub/deep', 'realpath'), ('sub', 'realpath'), ('sub/deep', 'scandir')])
def test_a_copy_whose_subtitles_could_not_be_checked_is_not_moved(core, videos, trash, monkeypatch, failing, operation):
    keep, above = write(videos / 'a.mkv'), write(videos / 'sub/c.mkv')
    copy, elsewhere = write(videos / 'sub/deep/b.mkv'), write(videos / 'other/d.mkv')
    known = write(copy.with_suffix('.srt'), SRT)
    scan(core, videos)
    video_id = group_of(core).video_id
    write(copy.with_suffix('.ko.srt'), SRT)
    owner = os.path if operation == 'realpath' else os
    original, failed = getattr(owner, operation), []

    def fail_once(path, *args, **kwargs):
        if Path(path) == videos / failing and not failed:
            failed.append(path)
            raise PermissionError('폴더를 읽을 권한이 없습니다')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(owner, operation, fail_once)

    result = core.clean_duplicates(CleanupRequest(video_id, (keep, above), (copy, elsewhere), (known,)))

    assert failed and result.moved == (elsewhere,) and copy.exists()
    failure, = result.failures
    assert failure.path == copy
    assert '외부 자막을 확인하지 못해' in failure.reason and str(videos / failing) in failure.reason
    assert subtitle_lines(core, video_id)[known] == ['안녕']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows는 열린 파일을 지우거나 옮기지 못한다')
def test_the_kept_file_cannot_disappear_while_a_copy_moves(core, videos, trash):
    video_id, keep, second, third = three_copies(core, videos)
    blocked = []

    def disappear(path):
        for attempt in (keep.unlink, lambda: keep.rename(videos / 'z.mkv'), lambda: videos.rename(videos.parent / 'z')):
            with pytest.raises(PermissionError):
                attempt()
            blocked.append(path)

    trash.before = disappear
    core.clean_duplicates(CleanupRequest(video_id, (keep,), (second, third)))
    assert blocked == [second] * 3 + [third] * 3 and keep.exists()


@pytest.mark.parametrize('late', [False, True])
@pytest.mark.parametrize('side', ['keep', 'copy'])
def test_a_location_that_became_a_link_to_another_folder_is_not_used(
        core, videos, trash, monkeypatch, make_directory_link, side, late):
    keep, copy = write(videos / 'one/a.mkv'), write(videos / 'two/a.mkv')
    scan(core, videos)
    video_id = group_of(core).video_id
    linked = (keep if side == 'keep' else copy).parent
    outside = videos.parent / 'outside'

    def relink():
        linked.rename(outside)
        make_directory_link(linked, outside)
    if late:
        change_just_before_access(monkeypatch, copy if side == 'keep' else keep, 1, relink)
    else:
        relink()
    reason, = left_in_place(core, video_id, (keep,), (copy,), trash)
    assert '다른 곳으로 연결돼' in reason and ('남길 위치를 쓸 수 없습니다' in reason) == (side == 'keep')
    assert (outside / 'a.mkv').exists()


def test_a_location_whose_real_path_cannot_be_checked_is_not_moved(core, videos, trash, monkeypatch):
    keep, copy = write(videos / 'a.mkv'), write(videos / 'b.mkv')
    scan(core, videos)

    def unknown(path, *, strict=False):
        raise OSError('지원하지 않는 드라이브')
    monkeypatch.setattr(os.path, 'realpath', unknown)
    reason, = left_in_place(core, group_of(core).video_id, (keep,), (copy,), trash)
    assert '실제 위치를 확인하지 못해' in reason


def test_ordinary_locations_are_not_taken_for_links(core, videos, make_directory_link):
    real = videos.parent / 'real'
    real.mkdir()
    make_directory_link(videos.parent / 'link', real)
    keep, linked = write(videos / 'a.mkv'), write(real / 'b.mkv')
    core.add_file(keep)
    core.add_file(videos.parent / 'link/b.mkv')
    recased = write(videos / 'Case/C.mkv')
    core.add_file(recased)
    if sys.platform == 'win32':
        (videos / 'Case').rename(videos / 'case')
        (videos / 'case/C.mkv').rename(videos / 'case/c.mkv')
    video_id = group_of(core).video_id
    discard = tuple(path for path in locations(core, video_id) if path != keep)
    assert set(discard) == {linked, recased}
    assert core.clean_duplicates(CleanupRequest(video_id, (keep,), discard)).moved == discard


def test_codecs_are_read_only_for_a_group(core, media, videos):
    write(videos / 'only.mkv')
    scan(core, videos)
    with pytest.raises(ValueError, match='복사본'):
        read_codecs(core, core.videos()[0].id)
    assert media.probed == []


def test_parse_codecs_skips_cover_art_and_keeps_every_audio_codec_once():
    streams = [dict(codec_type='video', codec_name='mjpeg', disposition=dict(attached_pic=1)),
               dict(codec_type='video', codec_name='hevc'), dict(codec_type='audio', codec_name='dts'),
               dict(codec_type='audio', codec_name='ac3'), dict(codec_type='audio', codec_name='dts'),
               dict(codec_type='subtitle', codec_name='subrip')]
    assert parse_codecs(json.dumps(dict(streams=streams))) == MediaCodecs('hevc', ('dts', 'ac3'))
    assert parse_codecs(json.dumps(dict(streams=streams[1:2]))) == MediaCodecs('hevc', ())
    with pytest.raises(RuntimeError, match='moov atom'):
        parse_codecs('{}', returncode=1, error='moov atom not found')
    with pytest.raises(RuntimeError, match='영상 정보'):
        parse_codecs(json.dumps(dict(streams=streams[2:])))


@pytest.mark.skipif(not (shutil.which('ffprobe') and shutil.which('ffmpeg')), reason='FFmpeg 필요')
def test_real_ffprobe_reads_codecs_and_reports_broken_or_cancelled_files(tmp_path):
    from my_video_manager.adapters import FFmpegMediaReader
    reader, path = FFmpegMediaReader(), tmp_path / '영상.mkv'
    subprocess.run([reader.ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=64x64:rate=5', '-f', 'lavfi', '-i', 'sine',
                    '-t', '1', '-c:v', 'mpeg4', '-c:a', 'aac', str(path)], check=True, timeout=60)
    assert reader.read_codecs(path, cancellation=threading.Event()) == MediaCodecs('mpeg4', ('aac',))
    with pytest.raises(RuntimeError):
        reader.read_codecs(write(tmp_path / 'broken.mkv'), cancellation=threading.Event())
    cancellation = threading.Event()
    cancellation.set()
    assert reader.read_codecs(path, cancellation=cancellation) is None
    with pytest.raises(TimeoutError):
        reader.read_codecs(path, cancellation=threading.Event(), timeout=0)

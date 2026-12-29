"""중복 정리의 코어 공개 동작: 복사본 그룹 탐지, 정리와 안전 불변식, 온디맨드 코덱.

실제 SQLite와 임시 파일을 쓰고, 휴지통과 미디어만 주입한 어댑터로 바꾼다.
"""
from datetime import datetime, timezone
import os
from pathlib import Path
import threading

import pytest

from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.duplicates import CleanupRequest

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)
SRT = '1\n00:00:01,000 --> 00:00:02,000\n안녕\n'


class Media:
    def read(self, path):
        return MediaInfo(100, 'matroska', 1920, 1080) if path.suffix == '.mkv' else None

    def capture(self, path, destination, seconds):
        destination.write_bytes(b'thumbnail')


class Trash:
    """휴지통 폴더로 옮긴다. refused에 있는 경로는 휴지통이 받지 않는다. before는 옮기기 직전에 부른다."""

    def __init__(self, folder):
        self.folder, self.refused, self.before = folder, {}, lambda path: None
        folder.mkdir()

    def move(self, path):
        self.before(path)
        if path in self.refused:
            raise OSError(self.refused[path])
        path.rename(self.folder / f'{len(list(self.folder.iterdir()))}-{path.name}')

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
    # 연결된 외부 자막이 많은 위치 → 경로가 짧은 위치 → 경로 사전순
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
    connected = {location.path.name: location.subtitles for location in group_of(core).locations}
    # 'a (1).ko.srt'는 이름이 이어지는 'a.mkv'만 남아도 연결된다.
    assert connected == {'a.mkv': (copied,), 'a (1).mkv': (copied,), 'b.mkv': (beside,)}


def test_groups_that_free_more_space_come_first(core, videos):
    for name, size in (('small', 10), ('large', 1000)):
        write(videos / f'{name}.mkv', bytes(size)), write(videos / f'{name}-copy.mkv', bytes(size))
    scan(core, videos)
    assert [group.locations[0].size for group in core.duplicate_groups()] == [1000, 10]


def three_copies(core, videos):
    """남길 위치 하나와 옮길 위치 둘."""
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
    # 휴지통에서 되돌린 파일은 다음 검사에서 다시 이 영상의 위치가 된다.
    write(second)
    core.scan()
    assert locations(core, video_id) == [keep, second]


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


def test_clean_disconnects_subtitles_beside_the_moved_copy_without_touching_them(core, videos):
    keep, copy = write(videos / 'a.mkv'), write(videos / 'sub/b.mkv')
    beside, copied = write(videos / 'a.srt', SRT), write(videos / 'sub/b.srt', SRT)
    scan(core, videos)
    video_id = group_of(core).video_id
    assert len(core.external_subtitle_summaries(video_id)) == 2

    core.clean_duplicates(CleanupRequest(video_id, (keep,), (copy,)))

    assert [file.name for file in core.external_subtitle_summaries(video_id)] == ['a.srt']
    assert beside.exists() and copied.exists()


def refused(core, video_id, keep, discard, trash):
    """요청 전체가 거절되고 파일과 라이브러리가 그대로인지 확인한 뒤 까닭을 돌려준다."""
    before = locations(core, video_id)
    with pytest.raises(ValueError) as error:
        core.clean_duplicates(CleanupRequest(video_id, keep, discard))
    assert locations(core, video_id) == before and len(trash) == 0
    return str(error.value)


def left_in_place(core, video_id, keep, discard, trash):
    """옮긴 파일이 없고 라이브러리도 그대로인지 확인한 뒤 위치마다의 까닭을 돌려준다."""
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
    # 남길 위치를 빼고 보낸 요청도 그룹 전부와 맞지 않아 거절한다.
    assert '복사본 목록이 바뀌었습니다' in refused(core, video_id, (videos / 'none.mkv',), (first, second, third), trash)


def test_copies_stay_when_no_kept_file_really_exists(core, videos, trash):
    video_id, first, second, third = three_copies(core, videos)
    first.unlink()
    reasons = left_in_place(core, video_id, (first,), (second, third), trash)
    assert all('남길 위치에 같은 내용의 파일이 없어' in reason for reason in reasons)
    write(first, '다른 내용으로 바뀐 파일')
    left_in_place(core, video_id, (first,), (second, third), trash)


def test_a_kept_file_that_disappears_midway_stops_the_rest(core, videos, trash):
    video_id, keep, second, third = three_copies(core, videos)
    trash.before = lambda path: keep.unlink()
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

    # 정리 중에 시작한 검사는 정리가 끝난 뒤에 위치를 바꾼다.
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

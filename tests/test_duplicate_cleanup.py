"""중복 정리의 코어 공개 동작: 복사본 그룹 탐지, 정리와 안전 불변식, 온디맨드 코덱.

실제 SQLite와 임시 파일을 쓰고, 휴지통과 미디어만 주입한 어댑터로 바꾼다.
"""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from my_video_manager.core import AppCore, MediaInfo

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)
SRT = '1\n00:00:01,000 --> 00:00:02,000\n안녕\n'


class Media:
    def read(self, path):
        return MediaInfo(100, 'matroska', 1920, 1080) if path.suffix == '.mkv' else None

    def capture(self, path, destination, seconds):
        destination.write_bytes(b'thumbnail')


@pytest.fixture
def media():
    return Media()


@pytest.fixture
def core(tmp_path, media):
    core = AppCore(media=media, clock=lambda: NOW, database=tmp_path / 'data/library.sqlite3')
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

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading

import pytest

from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.near_duplicate_cleanup import DiscardState, NearCleanupChoice, NearCleanupRequest
from my_video_manager.near_duplicates import DismissalRequest
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine
from my_video_manager.viewing import ViewingSettings
from test_duplicate_cleanup import SRT, Trash
from test_near_duplicates import FRONT, FrontEncoder, Media, scene
from test_onscreen_subtitles import FakeMedia as OnscreenMedia, FakeOcr

START = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


class Transcriber:
    def __init__(self):
        self.lines, self.language, self.during = ('remember this', 'and that'), 'en', lambda: None

    def transcribe(self, path, spoken_language, *, cancellation, progress=None):
        self.during()
        return TranscriberResult(self.language, tuple(
            TranscriptSegment(index * 10 + 1, index * 10 + 3, text) for index, text in enumerate(self.lines)), model='large-v3')


class Translator:
    def translate(self, lines, *args, **kwargs):
        return tuple(TranslatedLine(line.id, f'{line.text} 번역') for line in lines)


class ShelfMedia(Media, OnscreenMedia):
    def __init__(self):
        OnscreenMedia.__init__(self)
        Media.__init__(self)

    read, capture = Media.read, Media.capture


class Shelf:
    def __init__(self, folder):
        self.folder, self.media, self.ocr = folder, ShelfMedia(), FakeOcr(('en', 'ja'))
        self.transcriber, self.trash, self.now = Transcriber(), Trash(folder / 'trash'), START
        self.core = AppCore(media=self.media, clock=lambda: self.now, database=folder / 'data/library.sqlite3',
                            transcriber=self.transcriber, translator=Translator(), ocr_engine=self.ocr,
                            scene_encoder=FrontEncoder(), trash=self.trash,
                            viewing_settings=ViewingSettings(save_interval=3))
        self.core.set_minimum_duration(0)
        self.core.add_watched_folder(self.videos)

    @property
    def videos(self):
        folder = self.folder / 'videos'
        folder.mkdir(exist_ok=True)
        return folder

    def add(self, name, *, duration=100.0, places=None, size=100, look=FRONT):
        for place in places or (f'{name}.mkv',):
            path = self.videos / place
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(name.encode().ljust(size, b'.'))
            self.media.info[path] = MediaInfo(duration, 'matroska', 1920, 1080)
            self.core.add_file(path)
        video = next(video for video in self.core.videos() if path in [location.path for location in video.locations])
        self.core.rename_video(video.id, name)
        store = self.core._scenes.store()
        store.append(video.fingerprint, [0.0], [look], 2.0)
        store.finish(video.fingerprint, 2.0)
        return video.id

    def preview(self, keep, *discard):
        return self.core.preview_near_duplicate_cleanup(NearCleanupChoice((keep, *discard), keep))

    def request(self, keep, *discard):
        preview = self.preview(keep, *discard)
        return NearCleanupRequest(preview.choice, preview.token)

    def clean(self, keep, *discard):
        return self.core.clean_near_duplicates(self.request(keep, *discard))

    def merge(self, keep, *discard):
        result = self.clean(keep, *discard)
        assert [discard.state for discard in result.discards] == [DiscardState.MERGED] * len(discard)
        return result

    def restore(self, video_id):
        """제외한 영상을 휴지통과 제외 목록에서 함께 되돌린다."""
        title = next(video.title for video in self.core.excluded_videos() if video.id == video_id)
        file = next(file for file in self.trash.folder.iterdir() if file.name.endswith(f'-{title}.mkv'))
        file.rename(self.videos / f'{title}.mkv')
        self.core.add_file(self.videos / f'{title}.mkv')
        self.core.restore_video(video_id)

    def paths(self, video_id):
        return [location.path.relative_to(self.videos).as_posix() for location in self.core.video(video_id).locations]

    def everything(self):
        """파일과 라이브러리에 저장된 것 전부."""
        with closing(sqlite3.connect(self.core.database)) as db:
            tables = [name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'subtitle_search%'")]
            rows = {table: sorted(map(repr, db.execute(f'SELECT * FROM "{table}"'))) for table in tables if table != 'sqlite_sequence'}
        files = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.videos.rglob('*') if path.is_file()}
        return rows, files, len(self.trash)

    def tags(self, video_id):
        return [tag.name for tag in self.core.video_tags(video_id)]


@pytest.fixture
def shelf(tmp_path):
    shelf = Shelf(tmp_path)
    yield shelf
    shelf.core.close()


def test_the_other_files_go_to_the_trash_and_their_videos_are_excluded(shelf):
    keep, second, third = shelf.add('원본'), shelf.add('둘째', places=('둘째.mkv', 'sub/둘째 복사.mkv')), shelf.add('셋째')
    for name in ('강의', '여행'):
        shelf.core.add_video_tag(keep, name)
    for name in ('강의', '여행', '바다', '여름'):
        shelf.core.add_video_tag(second, name)
    shelf.core.add_video_tag(third, '여름')
    shelf.core.add_video_tag(third, '겨울')

    preview = shelf.preview(keep, second, third)
    result = shelf.merge(keep, second, third)

    assert [file.path.name for file in preview.files] == ['둘째 복사.mkv', '둘째.mkv', '셋째.mkv']
    assert len(preview.records.tag_ids) == 3
    assert shelf.tags(keep) == ['강의', '겨울', '바다', '여름', '여행']
    assert [len(discard.records.tag_ids) for discard in result.discards] == [2, 1]
    assert [discard.files.moved_bytes for discard in result.discards] == [200, 100]
    assert [video.id for video in shelf.core.videos()] == [keep]
    assert {video.id for video in shelf.core.excluded_videos()} == {second, third}
    assert shelf.paths(keep) == ['원본.mkv'] and shelf.paths(second) == [] and len(shelf.trash) == 3
    assert shelf.tags(second) == ['강의', '바다', '여름', '여행']
    assert shelf.core.near_duplicates().groups == ()


def test_a_preview_changes_nothing(shelf):
    keep, other = shelf.add('원본'), shelf.add('다른 화질')
    shelf.core.add_video_tag(other, '강의')
    before = shelf.everything()
    assert len(shelf.preview(keep, other).records.tag_ids) == 1
    assert shelf.everything() == before

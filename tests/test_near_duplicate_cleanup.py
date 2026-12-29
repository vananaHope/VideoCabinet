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


def highlight(shelf, video_id, start, end=None, note='', tags=()):
    core = shelf.core
    known = {highlight.id for highlight in core.highlights(video_id)}
    core.switch_to(video_id)
    core.execute_highlight_command(core.command_for_key('Insert'))
    core.playback.end()
    added = next(highlight for highlight in core.highlights(video_id) if highlight.id not in known)
    core.update_highlight(added.id, start=start, end=end, note=note)
    for tag in tags:
        core.add_highlight_tag(added.id, tag)
    return added.id


def highlights(shelf, video_id):
    return [(highlight.start, highlight.end, highlight.note.text if highlight.note else '',
             [tag.name for tag in shelf.core.highlight_tags_map(video_id)[highlight.id]])
            for highlight in shelf.core.highlights(video_id)]


@pytest.mark.parametrize('own, other, same', [
    ((10, None), (12, None), True), ((10, None), (12.1, None), False),
    ((10, 20), (12, 13), True), ((10, 20), (8, 9), True),
    ((10, 20), (15, 25), True), ((10, 20), (15.1, 25.1), False),
    ((10, 20), (0, 100), False), ((0, 100), (40, 50), True),
    ((10, 20), (13, None), False), ((13, None), (10, 30), False), ((13, None), (12, 30), True),
])
def test_a_highlight_near_an_existing_one_is_not_copied(shelf, own, other, same):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    highlight(shelf, keep, *own, note='원래 메모')
    highlight(shelf, discarded, *other, note='새 메모', tags=['명장면'])
    shelf.merge(keep, discarded)
    assert highlights(shelf, keep) == ([(*own, '원래 메모 / 새 메모', ['명장면'])] if same else
                                       sorted([(*own, '원래 메모', []), (*other, '새 메모', ['명장면'])], key=lambda item: item[0]))
    assert highlights(shelf, discarded) == [(*other, '새 메모', ['명장면'])]


@pytest.mark.parametrize('own, other, kept', [('', '새 메모', '새 메모'), ('원래', '', '원래'), ('원래', '원래', '원래'),
                                              ('긴 원래 메모', '원래', '긴 원래 메모'), ('원래', '긴 원래 메모', '원래 / 긴 원래 메모')])
def test_a_note_is_added_without_losing_the_old_one(shelf, own, other, kept):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    highlight(shelf, keep, 10, note=own, tags=['가'])
    highlight(shelf, discarded, 10, note=other, tags=['가'])
    preview = shelf.preview(keep, discarded)
    shelf.merge(keep, discarded)
    assert highlights(shelf, keep) == [(10, None, kept, ['가'])]
    assert (len(preview.records.new_highlights), len(preview.records.enriched_highlights)) == (0, int(kept != own))


def test_new_highlights_close_to_each_other_are_all_copied(shelf):
    keep, discarded, last = shelf.add('원본'), shelf.add('다른 화질'), shelf.add('마지막')
    highlight(shelf, keep, 50, note='원본')
    for start in (10, 11, 51):
        highlight(shelf, discarded, start, note=f'{start}초')
    highlight(shelf, last, 11.2, note='마지막', tags=['끝'])
    preview = shelf.preview(keep, discarded, last)
    shelf.merge(keep, discarded, last)
    assert highlights(shelf, keep) == [(10, None, '10초', []), (11, None, '11초 / 마지막', ['끝']), (50, None, '원본 / 51초', [])]
    assert (len(preview.records.new_highlights), len(preview.records.enriched_highlights)) == (2, 1)


def test_highlights_beyond_the_original_are_cut_to_its_length(shelf):
    keep, discarded = shelf.add('원본', duration=97.0), shelf.add('다른 화질')
    for start, end in ((90, 99), (97.5, 99), (98, None)):
        highlight(shelf, discarded, start, end)
    assert shelf.preview(keep, discarded).records.new_highlights
    shelf.merge(keep, discarded)
    assert [(start, end) for start, end, *_ in highlights(shelf, keep)] == [(90, 97), (97, None), (97, None)]


def test_a_copied_highlight_keeps_when_it_was_made_and_last_revisited(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    highlight(shelf, discarded, 10)
    shelf.now += timedelta(days=1)
    shelf.core.start_reel()
    shelf.core.playback.report(13)
    shelf.core.playback.end()
    revisited = shelf.core.last_video_revisited_at(discarded)
    assert revisited == shelf.now
    highlight(shelf, discarded, 50)
    shelf.now += timedelta(days=40)
    shelf.merge(keep, discarded)
    first, second = shelf.core.highlights(keep)
    assert shelf.core.last_highlight_revisited_at(first.id) == revisited
    assert shelf.core.last_highlight_revisited_at(second.id) is None
    overdue, = (row for row in shelf.core.recommendations() if row.kind == 'highlight_review')
    assert [item.video.id for item in overdue.items] == [keep] and '40일' in overdue.items[0].reason


def watch(shelf, video_id, seconds, *, start=0.0):
    """시계를 1시간 넘기고 start부터 seconds만큼 본다."""
    shelf.now += timedelta(hours=1)
    shelf.core.playback.start(video_id, start)
    shelf.now += timedelta(seconds=10)
    shelf.core.playback.report(start + seconds)
    shelf.core.playback.end()


def totals(shelf):
    """영상 이름을 뺀 시청 통계의 합."""
    core = shelf.core
    period = core.viewing_statistics(30, tz=timezone.utc)
    dashboard = core.statistics_dashboard(30, tz=timezone.utc)
    return dict(seconds=period.watched_seconds, count=period.viewing_count, daily=period.daily,
                previous=(period.previous_watched_seconds, period.previous_viewing_count),
                ranking=(sum(video.watched_seconds for video in period.top_videos), sum(video.viewing_count for video in period.top_videos)),
                weekdays=dashboard.weekday_seconds, hours=dashboard.hourly_seconds,
                all_time=dashboard.inventory.all_watched_seconds)


def ranking(shelf):
    return {video.title: (video.watched_seconds, video.viewing_count)
            for video in shelf.core.viewing_statistics(30, tz=timezone.utc).top_videos}


def test_viewings_follow_to_the_original_and_are_counted_once(shelf):
    keep, discarded, other = shelf.add('원본', duration=98.0), shelf.add('다른 화질'), shelf.add('무관', look=scene(0, 1))
    watch(shelf, keep, 30)
    for seconds in (95, 40, 2):
        watch(shelf, discarded, seconds)
    watch(shelf, other, 50)
    before = totals(shelf)
    assert (before['seconds'], before['count'], before['all_time']) == (215, 4, 215)

    assert len(shelf.preview(keep, discarded).records.viewing_ids) == 3
    shelf.merge(keep, discarded)

    assert totals(shelf) == before
    assert ranking(shelf) == {'원본': (165, 3), '무관': (50, 1)}
    status = shelf.core.viewing_status(keep)
    assert status.finished and (status.finished_count, status.viewing_count) == (1, 3)
    assert status.last_viewed_at == shelf.core.viewing_status(discarded).last_viewed_at
    assert [viewing.played_seconds for viewing in shelf.core.viewings(discarded)] == [95, 40, 2]

    shelf.restore(discarded)
    assert totals(shelf) == before and ranking(shelf) == {'원본': (165, 3), '무관': (50, 1)}
    shelf.now += timedelta(hours=1)
    shelf.core.playback.start(discarded, 0)
    shelf.core.playback.report(20)
    playing = ranking(shelf)
    shelf.core.playback.end()
    assert playing == ranking(shelf) == {'원본': (165, 3), '무관': (50, 1), '다른 화질': (20, 1)}
    again = shelf.merge(keep, discarded)
    assert len(again.discards[0].records.viewing_ids) == 1
    assert len(shelf.core.viewings(keep)) == 5
    assert ranking(shelf) == {'원본': (185, 4), '무관': (50, 1)}


def test_a_video_that_was_seen_only_in_the_discarded_copy_is_no_longer_unwatched(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    watch(shelf, discarded, 95)
    shelf.merge(keep, discarded)
    period = shelf.core.viewing_statistics(30, tz=timezone.utc)
    assert (period.library.finished_count, period.library.unwatched_count) == (1, 0)
    assert shelf.core.statistics_dashboard(30, tz=timezone.utc).inventory.never_played_count == 0


@pytest.mark.parametrize('order, resume', [
    (['원본', '다른 화질'], 40), (['다른 화질', '원본'], 30), (['다른 화질'], 40), (['원본'], 30)])
def test_the_most_recent_resume_point_wins(shelf, order, resume):
    videos = {'원본': shelf.add('원본'), '다른 화질': shelf.add('다른 화질')}
    for name in order:
        watch(shelf, videos[name], 20, start=10 if name == '원본' else 20)
    shelf.merge(*videos.values())
    assert shelf.core.viewing_status(videos['원본']).resume_point == resume


def test_the_resume_point_stays_inside_the_original(shelf):
    keep, discarded = shelf.add('원본', duration=97.0), shelf.add('다른 화질')
    watch(shelf, discarded, 20, start=79)
    shelf.merge(keep, discarded)
    status = shelf.core.viewing_status(keep)
    assert status.resume_point == 97.0 and 0 < status.stopped_percent <= 100

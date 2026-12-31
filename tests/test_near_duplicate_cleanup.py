from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading

import pytest

from my_video_manager import near_duplicate_cleanup
from my_video_manager.audio import AudioTrack
from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.near_duplicate_cleanup import DiscardState, NearCleanupChoice, NearCleanupRequest
from my_video_manager.near_duplicates import DismissalRequest
from my_video_manager.onscreen_subtitles import CHECKPOINT_SAMPLES, RegionOrigin, RegionRect
from my_video_manager.record_inputs import RecordKind
from my_video_manager.record_merge import combined
from my_video_manager.segments import SegmentKind, SegmentOrigin
from my_video_manager.series import next_episode
from my_video_manager.statistics import StatisticsVideo, viewing_statistics
from my_video_manager.subtitle_queue_kind import ONSCREEN_SUBTITLE
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine, TranslationError, TranslationResponse
from my_video_manager.translation_glossary import GlossaryEntry
from my_video_manager.translation_source import ONSCREEN, TRANSCRIPT
from my_video_manager.viewing import ViewingSettings
from test_duplicate_cleanup import SRT, Trash, change_just_before_access
from test_near_duplicates import FRONT, FrontEncoder, Media, scene
from test_onscreen_subtitles import FakeMedia as OnscreenMedia, FakeOcr

START = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


class Transcriber:
    def __init__(self):
        self.lines, self.language, self.during = ('remember this', 'and that'), 'en', lambda: None

    def transcribe(self, path, spoken_language, *, cancellation, progress=None, start=None, duration=None):
        self.during()
        first = 1 if start is None else 0
        return TranscriberResult(self.language, tuple(
            TranscriptSegment(first + index * 10, first + index * 10 + 2, text) for index, text in enumerate(self.lines)), model='large-v3')


class Translator:
    glossary = given_glossary = ()

    def __init__(self):
        self.asked, self.error, self.during = [], None, lambda: None

    def translate(self, lines, *args, glossary=(), **kwargs):
        self.given_glossary = glossary
        self.asked.extend(line.id for line in lines)
        self.during()
        if self.error:
            raise self.error
        return TranslationResponse(tuple(TranslatedLine(line.id, f'{line.text} 번역') for line in lines), self.glossary)


class ShelfMedia(Media, OnscreenMedia):
    def __init__(self):
        OnscreenMedia.__init__(self)
        Media.__init__(self)

    capture = Media.capture

    def read(self, path):
        return self.info.get(path)


class Shelf:
    def __init__(self, folder, translation_batch_size=None):
        self.folder, self.media, self.ocr = folder, ShelfMedia(), FakeOcr(('en', 'ja'))
        self.transcriber, self.translator = Transcriber(), Translator()
        self.trash, self.now, self.clock = Trash(folder / 'trash'), START, lambda: self.now
        self.core = AppCore(media=self.media, clock=lambda: self.clock(), database=folder / 'data/library.sqlite3',
                            transcriber=self.transcriber, translator=self.translator, ocr_engine=self.ocr,
                            scene_encoder=FrontEncoder(), trash=self.trash, translation_batch_size=translation_batch_size,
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
        title = next(video.title for video in self.core.excluded_videos() if video.id == video_id)
        file = next(file for file in self.trash.folder.iterdir() if file.name.endswith(f'-{title}.mkv'))
        file.rename(self.videos / f'{title}.mkv')
        self.core.add_file(self.videos / f'{title}.mkv')
        self.core.restore_video(video_id)

    def paths(self, video_id):
        return [location.path.relative_to(self.videos).as_posix() for location in self.core.video(video_id).locations]

    def everything(self):
        with closing(sqlite3.connect(self.core.database)) as db:
            tables = [name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'subtitle_search%'")]
            rows = {table: sorted(map(repr, db.execute(f'SELECT * FROM "{table}"'))) for table in tables if table != 'sqlite_sequence'}
        files = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.videos.rglob('*') if path.is_file()}
        return rows, files, len(self.trash)

    def refused(self, request):
        before = self.everything()
        with pytest.raises(ValueError) as refusal:
            self.core.clean_near_duplicates(request)
        assert self.everything() == before
        return str(refusal.value)

    def tags(self, video_id):
        return [tag.name for tag in self.core.video_tags(video_id)]


@pytest.fixture
def shelf(tmp_path, request):
    shelf = Shelf(tmp_path, getattr(request, 'param', None))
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
    shelf.now += timedelta(hours=1)
    shelf.core.playback.start(video_id, start)
    shelf.now += timedelta(seconds=10)
    shelf.core.playback.report(start + seconds)
    shelf.core.playback.end()


def totals(shelf):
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

    assert len(shelf.preview(keep, discarded).records.viewings) == 3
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
    assert len(again.discards[0].records.viewings) == 1
    assert len(shelf.core.viewings(keep)) == 5
    assert ranking(shelf) == {'원본': (185, 4), '무관': (50, 1)}


def test_viewings_of_different_parts_at_the_same_time_are_different(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    for video_id, start in ((keep, 0), (discarded, 40)):
        shelf.now = START
        watch(shelf, video_id, 30, start=start)
    before = totals(shelf)
    assert ranking(shelf) == {'원본': (30, 1), '다른 화질': (30, 1)}
    shelf.merge(keep, discarded)
    assert totals(shelf) == before and ranking(shelf) == {'원본': (60, 2)}


def test_statistics_calculated_from_viewings_alone_count_once(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    watch(shelf, discarded, 35)
    shelf.merge(keep, discarded)
    core = shelf.core
    videos = [StatisticsVideo(video.id, video.title, video.registered_at, excluded=video.id == discarded)
              for video in (*core.videos(), *core.excluded_videos())]
    period = viewing_statistics([*core.viewings(keep), *core.viewings(discarded)], videos, 30, shelf.now.date(), timezone.utc)
    assert (period.watched_seconds, period.viewing_count) == (35, 1)
    assert [(video.title, video.watched_seconds) for video in period.top_videos] == [('원본', 35)] == [
        (title, seconds) for title, (seconds, _) in ranking(shelf).items()]


def test_a_copied_viewing_belongs_to_the_video_that_is_not_excluded(shelf):
    first, second = shelf.add('처음 원본'), shelf.add('나중 원본')
    watch(shelf, second, 20)
    before = totals(shelf)

    def counted():
        assert totals(shelf) == before
        return ranking(shelf)
    shelf.merge(first, second)
    assert counted() == {'처음 원본': (20, 1)}
    shelf.restore(second)
    assert sum(count for _, count in counted().values()) == 1
    shelf.merge(second, first)
    assert counted() == {'나중 원본': (20, 1)}
    shelf.core.exclude_video(second)
    assert sum(count for _, count in counted().values()) == 1
    shelf.core.restore_video(first)
    assert counted() == {'처음 원본': (20, 1)}
    shelf.core.exclude_video(first)
    shelf.core.restore_video(second)
    assert counted() == {'나중 원본': (20, 1)}


def test_a_video_that_was_seen_only_in_the_discarded_copy_is_no_longer_unwatched(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    watch(shelf, discarded, 95)
    shelf.merge(keep, discarded)
    period = shelf.core.viewing_statistics(30, tz=timezone.utc)
    assert (period.library.finished_count, period.library.unwatched_count) == (1, 0)
    assert shelf.core.statistics_dashboard(30, tz=timezone.utc).inventory.never_played_count == 0


def test_a_copied_viewing_counts_once_for_taste(shelf):
    keep, discarded, other = shelf.add('원본'), shelf.add('다른 화질'), shelf.add('무관', look=scene(0, 1))
    lecture, trip = shelf.add('강의 후보', look=scene(0, 0, 1)), shelf.add('여행 후보', look=scene(0, 0, 0, 1))
    for video_id, tag in ((discarded, '강의'), (lecture, '강의'), (other, '여행'), (trip, '여행')):
        shelf.core.add_video_tag(video_id, tag)
    watch(shelf, discarded, 30)
    watch(shelf, other, 45)
    shelf.now += timedelta(days=20)

    def taste():
        row, = (row for row in shelf.core.recommendations() if row.kind == 'taste')
        return [item.video.id for item in row.items if item.video.id in (lecture, trip)]
    assert taste() == [trip, lecture]
    shelf.merge(keep, discarded)
    assert taste() == [trip, lecture]
    shelf.restore(discarded)
    assert taste() == [trip, lecture]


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


def transcribe(shelf, video_id, *lines, language='en', translate=True):
    shelf.transcriber.lines, shelf.transcriber.language = lines, language
    shelf.core.request_subtitles(video_id)
    assert shelf.core.process_next_subtitle().state == 'completed'
    if translate:
        assert shelf.core.process_next_translation().state == 'completed'


def transcript(shelf, video_id):
    original, translated = shelf.core.transcript(video_id), shelf.core.translation(video_id)
    return ([(line.start, line.end, line.text) for line in original.lines] if original else None,
            [line.text for line in translated.lines] if translated else None)


def set_delay(shelf, video_id, steps):
    kind, amount = CommandType.CHANGE_SUBTITLE_DELAY, 0.1 if steps > 0 else -0.1
    for _ in range(abs(steps)):
        shelf.core.execute_subtitle_delay_command(video_id, Command(kind, amount))


def found(shelf, query):
    return {(result.video_id, result.source) for result in shelf.core.search(query).results}


def saved(shelf, query, video_id):
    with closing(sqlite3.connect(shelf.core.database)) as db:
        return db.execute(query, dict(video=video_id)).fetchall()


HOW_LINES_WERE_MADE = """SELECT l.text, m.model, p.provider, o.text, o.model, o.recorded_at, t.model, t.language_specified, t.line_models_tracked
    FROM transcripts t JOIN transcript_lines l ON l.transcript_id = t.id
    LEFT JOIN transcript_line_models m ON m.line_id = l.id
    LEFT JOIN translation_line_providers p ON p.line_id = l.id AND p.video_id = t.video_id
    LEFT JOIN transcript_line_originals o ON o.line_id = l.id AND o.transcript_id = t.id AND o.video_id = t.video_id
    WHERE t.video_id = :video ORDER BY l.ordinal"""


def test_a_transcript_only_the_discarded_video_has_is_copied_with_its_translation(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    shelf.translator.glossary = (GlossaryEntry('line', '번역'),)
    transcribe(shelf, discarded, 'first line', 'second line', 'third line')
    first, second, _ = shelf.core.transcript(discarded).lines
    shelf.core.edit_transcript_line(discarded, first.id, 'corrected line')
    shelf.core.process_next_translation()
    shelf.core.edit_translation_line(discarded, second.id, '직접 고친 번역')
    shelf.core.request_subtitle_range(discarded, 21, 23)
    shelf.transcriber.lines = ('third again',)
    shelf.core.process_next_subtitle()
    shelf.core.process_next_translation()
    set_delay(shelf, discarded, 3)
    before, made = transcript(shelf, discarded), saved(shelf, HOW_LINES_WERE_MADE, discarded)
    assert before[1] == ['corrected line 번역', '직접 고친 번역', 'third again 번역']

    preview = shelf.preview(keep, discarded)
    shelf.merge(keep, discarded)

    copied, = preview.records.subtitles
    assert (copied.source, copied.lines, copied.translated) == ('transcript', 3, 3)
    assert transcript(shelf, keep) == transcript(shelf, discarded) == before
    assert saved(shelf, HOW_LINES_WERE_MADE, keep) == saved(shelf, HOW_LINES_WERE_MADE, discarded) == made
    assert len(shelf.core.transcript_line_originals(keep)) == len(shelf.core.transcript_line_originals(discarded)) == 2
    assert [(line.original_reviewed, line.translation_reviewed) for line in shelf.core.review_lines(keep)] == [
        (True, False), (False, True), (False, False)]
    assert found(shelf, 'corrected') == {(keep, 'transcript'), (keep, 'translation')}
    assert shelf.core.subtitle_delay(keep) == 0.3
    assert shelf.core.translation_queue() == ()
    line, *_ = shelf.core.transcript(keep).lines
    shelf.core.request_translation(keep, [line.id])
    shelf.core.process_next_translation()
    assert [entry.target for entry in shelf.translator.given_glossary] == ['번역']


def test_subtitles_of_the_original_are_never_replaced(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, keep, 'own line', translate=False)
    shelf.core.remove_from_subtitle_queue(keep)
    transcribe(shelf, discarded, 'other line')
    set_delay(shelf, discarded, 3)
    before = transcript(shelf, keep)
    assert before == ([(1, 3, 'own line')], None)
    assert shelf.preview(keep, discarded).records.subtitles == ()
    shelf.merge(keep, discarded)
    assert transcript(shelf, keep) == before and shelf.core.subtitle_delay(keep) == 0


def test_only_the_first_of_several_transcripts_is_copied(shelf):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    set_delay(shelf, keep, -2)
    transcribe(shelf, second, 'second')
    set_delay(shelf, second, 3)
    transcribe(shelf, third, 'third')
    result = shelf.merge(keep, second, third)
    assert [len(discard.records.subtitles) for discard in result.discards] == [1, 0]
    assert transcript(shelf, keep) == ([(1, 3, 'second')], ['second 번역'])
    assert shelf.core.subtitle_delay(keep) == -0.2


def test_the_glossary_of_the_original_is_never_replaced(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    for video_id, meaning in ((keep, '번역'), (discarded, 'Hello 번역')):
        shelf.translator.glossary = (GlossaryEntry('Hello', meaning),)
        transcribe(shelf, video_id, 'Hello')
    shelf.translator.glossary = ()
    read_screen(shelf, discarded, (BAND, 'en', ['Hello']))
    glossary = 'SELECT source, target FROM translation_glossary WHERE video_id = :video ORDER BY ordinal'
    before = saved(shelf, glossary, keep)
    assert (before, saved(shelf, glossary, discarded)) == ([('Hello', '번역')], [('Hello', 'Hello 번역')])
    result = shelf.merge(keep, discarded)
    assert [copied.source for copied in result.discards[0].records.subtitles] == ['onscreen_subtitle']
    assert saved(shelf, glossary, keep) == before


def test_an_unfinished_or_declined_translation_stays_so_in_the_original(shelf):
    keep, waiting, other, declined = shelf.add('원본'), shelf.add('번역 전'), shelf.add('원본 2', look=scene(0, 1)), shelf.add('번역 안 함', look=scene(0, 1))
    transcribe(shelf, declined, 'declined', translate=False)
    shelf.core.remove_from_subtitle_queue(declined)
    transcribe(shelf, waiting, 'waiting', translate=False)
    shelf.merge(keep, waiting)
    shelf.merge(other, declined)
    assert transcript(shelf, keep) == ([(1, 3, 'waiting')], None) and transcript(shelf, other) == ([(1, 3, 'declined')], None)
    assert {entry.video_id for entry in shelf.core.translation_queue()} == {keep, waiting}
    while shelf.core.process_next_translation():
        pass
    assert transcript(shelf, keep)[1] == ['waiting 번역'] and transcript(shelf, other)[1] is None


@pytest.mark.parametrize('state', ['queued', 'transcribing', 'failed'])
def test_a_transcription_the_original_no_longer_needs_leaves_the_queue(shelf, state):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, discarded, 'copied line')
    shelf.core.request_subtitles(keep)
    shelf.transcriber.lines = ('late line',)
    if state == 'transcribing':
        shelf.transcriber.during = lambda: shelf.merge(keep, discarded)
        shelf.core.process_next_subtitle()
    else:
        if state == 'failed':
            shelf.transcriber.during = lambda: 1 / 0
            assert shelf.core.process_next_subtitle().state == 'failed'
        shelf.merge(keep, discarded)
    assert transcript(shelf, keep) == ([(1, 3, 'copied line')], ['copied line 번역'])
    assert shelf.core.subtitle_queue() == () and shelf.core.subtitle_queue_items() == ()


def test_a_transcription_waiting_for_the_discarded_video_leaves_the_queue_with_its_files(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    shelf.core.request_subtitles(discarded)
    shelf.core.request_subtitles(keep)
    shelf.merge(keep, discarded)
    assert [entry.video_id for entry in shelf.core.subtitle_queue()] == [keep]


BAND, TOP = RegionRect(0.1, 0.75, 0.8, 0.2), RegionRect(0.1, 0.05, 0.8, 0.2)


def read_screen(shelf, video_id, *regions, translate=True):
    for rect, _, texts in regions:
        shelf.media.captions_by_region[rect] = [(index * 10 + 1, index * 10 + 3, text) for index, text in enumerate(texts)]
    shelf.core.set_onscreen_subtitle_regions(video_id, [(rect, language) for rect, language, _ in regions])
    assert shelf.core.process_next_onscreen_subtitle().state == 'completed'
    if translate:
        assert shelf.core.process_next_translation().state == 'completed'


def onscreen(shelf, video_id):
    core = shelf.core
    return [(region.rect, region.language, [(line.original.text, line.translation, line.original_reviewed, line.translation_reviewed)
                                            for line in core.onscreen_review_lines(region.id)])
            for region in core.onscreen_subtitle_regions(video_id)]


def test_onscreen_subtitles_only_the_discarded_video_has_are_copied_as_the_originals_own(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, keep, 'spoken')
    read_screen(shelf, discarded, (BAND, 'en', ['Hello', 'World']), (TOP, 'ja', ['Title']))
    first, second = shelf.core.onscreen_review_lines(shelf.core.onscreen_subtitle_regions(discarded)[0].id)
    shelf.core.edit_onscreen_translation_line(first.original.id, '안녕')
    shelf.core.edit_onscreen_subtitle_line(second.original.id, 'Word')
    shelf.core.process_next_translation()
    before = onscreen(shelf, discarded)
    assert before == [(BAND, 'en', [('Hello', '안녕', False, True), ('Word', 'Word 번역', True, False)]),
                      (TOP, 'ja', [('Title', 'Title 번역', False, False)])]

    preview = shelf.preview(keep, discarded)
    shelf.merge(keep, discarded)

    copied, = preview.records.subtitles
    assert (copied.source, copied.lines, copied.translated) == ('onscreen_subtitle', 3, 3)
    assert onscreen(shelf, keep) == onscreen(shelf, discarded) == before
    assert {region.origin for region in shelf.core.onscreen_subtitle_regions(keep)} == {RegionOrigin.DIRECT}
    assert transcript(shelf, keep) == ([(1, 3, 'spoken')], ['spoken 번역'])
    assert found(shelf, 'Title') == {(keep, 'onscreen'), (keep, 'onscreen_translation')}
    assert shelf.core.subtitle_queue(kind=None) == () and shelf.core.translation_queue() == ()


def test_onscreen_subtitles_of_the_original_are_never_replaced(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    read_screen(shelf, keep, (BAND, 'en', ['Mine']))
    read_screen(shelf, discarded, (TOP, 'en', ['Other']))
    before = onscreen(shelf, keep)
    shelf.merge(keep, discarded)
    assert onscreen(shelf, keep) == before


CHECKPOINTS = """SELECT COUNT(*) FROM onscreen_subtitle_checkpoints c
    JOIN onscreen_subtitle_regions r ON r.id = c.region_id WHERE r.video_id = :video"""
NEAR_BAND = RegionRect(0.1, 0.77, 0.8, 0.2)


@pytest.mark.parametrize('state', ['queued', 'reading', 'failed', 'removed'])
def test_a_region_the_original_has_not_read_yet_takes_the_copied_lines(shelf, state):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    read_screen(shelf, discarded, (BAND, 'en', ['Hello']))
    shelf.media.captions_by_region[NEAR_BAND] = [(1, 3, 'late')]
    shelf.core.set_onscreen_subtitle_regions(keep, [(NEAR_BAND, 'en')])
    if state == 'reading':
        shelf.media.hook = lambda index: index == 8 and shelf.merge(keep, discarded)
        shelf.core.process_next_onscreen_subtitle()
        shelf.media.hook = None
    else:
        if state == 'failed':
            shelf.media.error_at = CHECKPOINT_SAMPLES + 8
            assert shelf.core.process_next_onscreen_subtitle().state == 'failed'
            assert saved(shelf, CHECKPOINTS, keep) == [(1,)]
        elif state == 'removed':
            shelf.core.remove_from_subtitle_queue(keep, kind=ONSCREEN_SUBTITLE)
        shelf.merge(keep, discarded)
    assert onscreen(shelf, keep) == [(NEAR_BAND, 'en', [('Hello', 'Hello 번역', False, False)])]
    assert shelf.core.subtitle_queue(kind=None) == ()
    assert keep not in {item.video_id for item in shelf.core.subtitle_queue_items()}
    assert saved(shelf, CHECKPOINTS, keep) == [(0,)]


def test_a_region_where_the_original_found_no_text_takes_the_copied_lines(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    read_screen(shelf, keep, (NEAR_BAND, 'en', []), translate=False)
    read_screen(shelf, discarded, (BAND, 'en', ['Hello']))
    shelf.merge(keep, discarded)
    assert onscreen(shelf, keep) == [(NEAR_BAND, 'en', [('Hello', 'Hello 번역', False, False)])]


@pytest.mark.parametrize('other, language', [(TOP, 'en'), (BAND, 'ja')])
def test_another_region_waiting_in_the_original_is_still_read(shelf, other, language):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    read_screen(shelf, discarded, (BAND, 'en', ['Hello']))
    shelf.media.captions_by_region[other] = [(1, 3, 'own')]
    shelf.core.set_onscreen_subtitle_regions(keep, [(other, language)])
    shelf.merge(keep, discarded)
    assert [entry.video_id for entry in shelf.core.subtitle_queue(kind=ONSCREEN_SUBTITLE)] == [keep]
    assert shelf.core.process_next_onscreen_subtitle().state == 'completed'
    shelf.core.process_next_translation()
    assert onscreen(shelf, keep) == [(other, language, [('own', 'own 번역', False, False)]),
                                     (BAND, 'en', [('Hello', 'Hello 번역', False, False)])]


def test_unfinished_onscreen_translation_goes_on_in_the_original(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    read_screen(shelf, discarded, (BAND, 'en', ['Hello']), translate=False)
    shelf.merge(keep, discarded)
    assert {entry.video_id for entry in shelf.core.translation_queue()} == {keep, discarded}
    while shelf.core.process_next_translation():
        pass
    assert onscreen(shelf, keep) == [(BAND, 'en', [('Hello', 'Hello 번역', False, False)])]


line_by_line = pytest.mark.parametrize('shelf', [1], indirect=True)
of_either_source = pytest.mark.parametrize('source', [TRANSCRIPT, ONSCREEN])


def subtitle(shelf, video_id, source, *texts):
    if source == TRANSCRIPT:
        transcribe(shelf, video_id, *texts, translate=False)
    else:
        read_screen(shelf, video_id, (BAND, 'en', texts), translate=False)


def partly_translated(shelf, source, *texts):
    videos = shelf.add('원본'), shelf.add('다른 화질')
    subtitle(shelf, videos[1], source, *texts)
    assert shelf.core.process_next_translation().completed_lines == 1
    return videos


def reviewed(shelf, video_id, source):
    core = shelf.core
    if source == TRANSCRIPT:
        return core.review_lines(video_id)
    return [line for region in core.onscreen_subtitle_regions(video_id) for line in core.onscreen_review_lines(region.id)]


def line_ids(shelf, video_id, source):
    return [line.original.id for line in reviewed(shelf, video_id, source)]


def translated(shelf, video_id, source):
    providers = shelf.core.translation_line_providers(video_id, source=source)
    return [(line.translation, providers[line.original.id]) for line in reviewed(shelf, video_id, source)]


def playable(shelf, video_id, source):
    translation = shelf.core.translation(video_id, source=source)
    return translation and [line.text for line in translation.lines]


def request_of(shelf, video_id):
    return next((entry for entry in shelf.core.translation_queue() if entry.video_id == video_id), None)


def finish_translation(shelf, video_id):
    while request_of(shelf, video_id):
        assert shelf.core.process_next_translation()


def translation_rows(shelf, video_id):
    of_request = 'queue_id IN (SELECT id FROM translation_queue WHERE video_id = :video) ORDER BY 1, 2'
    return [saved(shelf, f'SELECT * FROM {table} WHERE {where}', video_id) for table, where in (
        *((table, 'video_id = :video') for table in ('translation_queue', 'translation_lines', 'translation_line_providers')),
        *((table, of_request) for table in ('translation_targets', 'translation_target_providers', 'translation_limit_attempts', 'translation_job_options')))]


@line_by_line
@of_either_source
@pytest.mark.parametrize('state', ['queued', 'failed', 'held'])
def test_a_half_done_translation_goes_on_in_the_original(shelf, source, state):
    keep, discarded = partly_translated(shelf, source, 'one', 'two')
    if state != 'queued':
        shelf.translator.error = TranslationError('usage_limit' if state == 'held' else 'authentication', '')
        shelf.core.process_next_translation()
        shelf.translator.error = None
    assert request_of(shelf, discarded).state == state
    before = translation_rows(shelf, discarded)
    preview = shelf.preview(keep, discarded)
    result = shelf.merge(keep, discarded)

    copied, = result.discards[0].records.subtitles
    assert (copied.lines, copied.translated) == (2, 1) and counts(preview.records) == counts(result.discards[0].records)
    assert preview.records.subtitles[0].translated == 1
    assert translation_rows(shelf, discarded) == before
    entry = request_of(shelf, keep)
    assert (entry.state, entry.completed_lines, entry.total_lines, entry.error, entry.retry_at) == ('queued', 1, 2, None, None)
    assert translated(shelf, keep, source) == [('one 번역', 'codex'), (None, None)]
    assert playable(shelf, keep, source) is None
    if state == 'held':
        assert not shelf.core.translation_ready()

    shelf.core.set_translation_cli('claude')
    shelf.translator.asked.clear()
    finish_translation(shelf, keep)
    first, second = line_ids(shelf, keep, source)
    assert first not in shelf.translator.asked and shelf.translator.asked.count(second) == 1
    assert translated(shelf, keep, source) == [('one 번역', 'codex'), ('two 번역', 'claude')]
    assert playable(shelf, keep, source) == ['one 번역', 'two 번역']


@line_by_line
@of_either_source
def test_the_translation_shown_stays_until_a_half_done_one_is_finished(shelf, source):
    keep, discarded = partly_translated(shelf, source, 'one', 'two', 'three')
    finish_translation(shelf, discarded)
    first, second, _ = line_ids(shelf, discarded, source)
    edit = (lambda line, text: shelf.core.edit_transcript_line(discarded, line, text)) if source == TRANSCRIPT else shelf.core.edit_onscreen_subtitle_line
    edit(first, 'uno')
    edit(second, 'dos')
    shelf.core.set_translation_cli('claude')
    assert shelf.core.process_next_translation().completed_lines == 1
    result = shelf.merge(keep, discarded)

    old = ['one 번역', 'two 번역', 'three 번역']
    assert result.discards[0].records.subtitles[0].translated == 3
    entry = request_of(shelf, keep)
    assert (entry.completed_lines, entry.total_lines) == (1, 2)
    assert playable(shelf, keep, source) == old
    shelf.translator.asked.clear()
    finish_translation(shelf, keep)
    assert shelf.translator.asked.count(line_ids(shelf, keep, source)[1]) == 1
    assert not {*shelf.translator.asked} & {line_ids(shelf, keep, source)[at] for at in (0, 2)}
    assert translated(shelf, keep, source) == [('uno 번역', 'claude'), ('dos 번역', 'claude'), ('three 번역', 'codex')]
    assert playable(shelf, keep, source) == ['uno 번역', 'dos 번역', 'three 번역']


@line_by_line
@of_either_source
@pytest.mark.parametrize('when, state', [('preparing', DiscardState.STOPPED), ('after', DiscardState.MERGED)])
def test_more_lines_of_a_half_done_translation_are_a_change(shelf, source, when, state):
    keep, discarded = partly_translated(shelf, source, 'one', 'two', 'three', 'four')
    stale = shelf.request(keep, discarded)
    assert shelf.core.process_next_translation().completed_lines == 2
    assert '다시 확인' in shelf.refused(stale)
    request = shelf.request(keep, discarded)
    setattr(shelf.trash, when, lambda path: shelf.core.process_next_translation())
    result, = shelf.core.clean_near_duplicates(request).discards
    kind = RecordKind.TRANSCRIPT_TRANSLATION if source == TRANSCRIPT else RecordKind.ONSCREEN_TRANSLATION
    assert (result.state, result.changes) == (state, (kind,))
    if state == DiscardState.MERGED:
        assert result.records.subtitles[0].translated == request_of(shelf, keep).completed_lines == 3


@line_by_line
@of_either_source
def test_another_line_to_do_in_a_half_done_translation_is_a_change(shelf, source):
    keep, discarded = partly_translated(shelf, source, 'one', 'two', 'three')
    finish_translation(shelf, discarded)
    first, second, third = line_ids(shelf, discarded, source)
    shelf.core.request_translation(discarded, [first, second], source=source)
    assert shelf.core.process_next_translation().completed_lines == 1
    request = shelf.request(keep, discarded)
    shelf.core.request_translation(discarded, [third], source=source)
    assert '다시 확인' in shelf.refused(request)


@line_by_line
@of_either_source
def test_only_the_state_of_a_half_done_translation_is_not_a_change(shelf, source):
    keep, discarded = partly_translated(shelf, source, 'one', 'two')
    request, results = shelf.request(keep, discarded), []

    def clean():
        shelf.translator.during = lambda: None
        assert request_of(shelf, discarded).state == 'translating'
        results.extend(shelf.core.clean_near_duplicates(request).discards)
    shelf.translator.during, shelf.translator.error = clean, TranslationError('usage_limit', '')
    assert shelf.core.process_next_translation().state == 'held'
    result, = results
    assert (result.state, result.changes) == (DiscardState.MERGED, ())
    assert (request_of(shelf, keep).state, request_of(shelf, keep).completed_lines) == ('queued', 1)


@line_by_line
@of_either_source
def test_the_glossary_of_a_half_done_translation_goes_with_it(shelf, source):
    shelf.translator.glossary = entries = (GlossaryEntry('one', 'one 번역'),)
    keep, _ = videos = partly_translated(shelf, source, 'one', 'two')
    shelf.translator.glossary = ()
    shelf.merge(*videos)
    shelf.core.remove_from_subtitle_queue(videos[1], kind=request_of(shelf, keep).queue_kind)
    assert request_of(shelf, videos[1]) is None
    shelf.core.process_next_translation()
    assert shelf.translator.given_glossary == entries and playable(shelf, keep, source) == ['one 번역', 'two 번역']


@line_by_line
@of_either_source
def test_a_half_done_translation_stays_with_its_video_when_the_merge_fails(shelf, source):
    keep, discarded = partly_translated(shelf, source, 'one', 'two')
    before = translation_rows(shelf, discarded)
    request = shelf.request(keep, discarded)
    with closing(sqlite3.connect(shelf.core.database)) as db:
        db.execute("CREATE TRIGGER broken BEFORE INSERT ON translation_target_providers BEGIN SELECT RAISE(ABORT, '디스크 오류'); END")
        db.commit()
    result, = shelf.core.clean_near_duplicates(request).discards
    assert (result.state, result.error) == (DiscardState.NOT_MERGED, '디스크 오류')
    assert request_of(shelf, keep) is None and line_ids(shelf, keep, source) == []
    assert translation_rows(shelf, discarded) == before


@line_by_line
@of_either_source
def test_a_half_done_translation_waits_in_line_like_one_not_yet_started(shelf, source):
    keep, discarded = partly_translated(shelf, source, 'one', 'two')
    other, untouched = shelf.add('원본 2', look=scene(0, 1)), shelf.add('번역 전', look=scene(0, 1))
    subtitle(shelf, untouched, source, 'later')
    shelf.merge(other, untouched)
    shelf.merge(keep, discarded)
    waiting = [(item.video_id, item.progress) for item in shelf.core.subtitle_queue_items() if item.video_id in (keep, other)]
    assert waiting == [(other, 0), (keep, 0.5)]


@line_by_line
def test_a_half_done_translation_survives_reading_another_region_of_the_original(shelf):
    keep, discarded = partly_translated(shelf, ONSCREEN, 'one', 'two')
    shelf.media.captions_by_region[TOP] = [(1, 3, 'own')]
    shelf.core.set_onscreen_subtitle_regions(keep, [(TOP, 'en')])
    shelf.merge(keep, discarded)
    assert request_of(shelf, keep).completed_lines == 1
    assert shelf.core.process_next_onscreen_subtitle().state == 'completed'
    shelf.core.set_translation_cli('claude')
    shelf.translator.asked.clear()
    finish_translation(shelf, keep)
    own, first, second = lines = line_ids(shelf, keep, ONSCREEN)
    assert Counter(line for line in shelf.translator.asked if line in lines) == {own: 1, second: 1}
    assert translated(shelf, keep, ONSCREEN) == [('own 번역', 'claude'), ('one 번역', 'codex'), ('two 번역', 'claude')]


def test_a_translation_not_yet_started_waits_until_the_original_has_read_its_regions(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    subtitle(shelf, discarded, ONSCREEN, 'one')
    shelf.core.set_onscreen_subtitle_regions(keep, [(TOP, 'en')])
    shelf.merge(keep, discarded)
    assert request_of(shelf, keep) is None


@line_by_line
def test_a_half_done_translation_from_before_a_region_was_added_starts_over(shelf):
    keep, discarded = partly_translated(shelf, ONSCREEN, 'one', 'two')
    shelf.core.add_onscreen_subtitle_region(discarded, TOP, 'en')
    result = shelf.merge(keep, discarded)
    assert result.discards[0].records.subtitles[0].translated == 0
    entry = request_of(shelf, keep)
    assert (entry.completed_lines, entry.total_lines) == (0, 2)


def test_copied_regions_do_not_follow_the_series_of_the_original(shelf):
    keep, sibling, discarded = shelf.add('원본'), shelf.add('다음 화', look=scene(0, 1)), shelf.add('다른 화질')
    shelf.core.create_series('시리즈', (keep, sibling))
    shelf.media.captions_by_region[TOP] = [(1, 3, 'own')]
    shelf.core.add_onscreen_subtitle_region(keep, TOP, 'en', series=True)
    assert [region.origin for region in shelf.core.onscreen_subtitle_regions(keep)] == [RegionOrigin.SERIES]
    read_screen_of = shelf.core.subtitle_queue(kind=ONSCREEN_SUBTITLE)
    assert {entry.video_id for entry in read_screen_of} == {keep, sibling}
    for entry in read_screen_of:
        shelf.core.remove_from_subtitle_queue(entry.video_id, kind=ONSCREEN_SUBTITLE)
    read_screen(shelf, discarded, (BAND, 'en', ['Hello']))
    shelf.merge(keep, discarded)
    assert [region.origin for region in shelf.core.onscreen_subtitle_regions(keep)] == [RegionOrigin.DIRECT] * 2
    assert [region.origin for region in shelf.core.onscreen_subtitle_regions(sibling)] == [RegionOrigin.SERIES]
    assert [rect for rect, *_ in onscreen(shelf, keep)] == [TOP, BAND]
    assert shelf.core.subtitle_queue(kind=None) == ()


@pytest.mark.parametrize('own', [BAND, NEAR_BAND, TOP])
def test_deleting_a_series_region_elsewhere_leaves_the_copied_lines(shelf, own):
    keep, sibling, discarded = shelf.add('원본'), shelf.add('다음 화', look=scene(0, 1)), shelf.add('다른 화질')
    shelf.core.create_series('시리즈', (keep, sibling))
    shelf.core.add_onscreen_subtitle_region(keep, own, 'en', series=True)
    for video_id in (keep, sibling):
        shelf.core.remove_from_subtitle_queue(video_id, kind=ONSCREEN_SUBTITLE)
    read_screen(shelf, discarded, (BAND, 'en', ['Hello']))
    shelf.merge(keep, discarded)
    before = onscreen(shelf, keep)
    assert ('Hello', 'Hello 번역', False, False) in [line for _, _, lines in before for line in lines]
    region, = shelf.core.onscreen_subtitle_regions(sibling)
    shelf.core.delete_onscreen_subtitle_region(region.id)
    assert shelf.core.onscreen_subtitle_regions(sibling) == () and onscreen(shelf, keep) == before


def full_shelf(shelf):
    keep, second, third = shelf.add('원본'), shelf.add('둘째', places=('a/둘째.mkv', 'b/둘째.mkv')), shelf.add('셋째')
    for video_id in (second, third):
        shelf.core.add_video_tag(video_id, f'태그 {video_id}')
        highlight(shelf, video_id, 10 * video_id, tags=['장면'])
        watch(shelf, video_id, 30)
    transcribe(shelf, second, 'spoken')
    set_delay(shelf, second, 1)
    read_screen(shelf, second, (BAND, 'en', ['Hello']))
    return keep, second, third


def records(shelf, video_id):
    core = shelf.core
    return (shelf.tags(video_id), highlights(shelf, video_id), [viewing.intervals for viewing in core.viewings(video_id)],
            transcript(shelf, video_id), onscreen(shelf, video_id))


def test_a_video_whose_files_did_not_all_move_is_not_merged(shelf):
    keep, second, third = full_shelf(shelf)
    before, stuck = records(shelf, second), shelf.videos / 'b/둘째.mkv'
    shelf.trash.refused[stuck] = '다른 프로그램이 쓰고 있습니다.'

    left, merged = shelf.clean(keep, second, third).discards

    assert (left.video_id, left.title, left.state) == (second, '둘째', DiscardState.FILES_LEFT)
    assert left.files.moved == (shelf.videos / 'a/둘째.mkv',)
    assert [(failure.path, failure.reason) for failure in left.files.failures] == [(stuck, '다른 프로그램이 쓰고 있습니다.')]
    assert (merged.state, shelf.tags(keep)) == (DiscardState.MERGED, [f'태그 {third}'])
    assert [video.id for video in shelf.core.excluded_videos()] == [third]
    assert shelf.paths(second) == ['b/둘째.mkv'] and records(shelf, second) == before
    assert shelf.core.transcript(keep) is None

    shelf.trash.refused.clear()
    shelf.merge(keep, second)
    assert shelf.tags(keep) == [f'태그 {second}', f'태그 {third}']


@pytest.mark.parametrize('table, change, of_second', [
    ('video_tags', 'INSERT', "NEW.tag_id = (SELECT id FROM tags WHERE name = '태그 {0}')"),
    ('highlights', 'INSERT', 'NEW.start = 10 * {0}'),
    ('viewings', 'INSERT', 'NEW.started_at = (SELECT started_at FROM viewings WHERE video_id = {0})'),
    ('transcript_lines', 'INSERT', '1'), ('onscreen_subtitle_lines', 'INSERT', '1'), ('translation_lines', 'INSERT', '1'),
    ('videos', 'UPDATE', 'NEW.id = {0}')])
def test_a_failed_merge_leaves_every_record_with_its_own_video(shelf, table, change, of_second):
    keep, second, third = full_shelf(shelf)
    own, before = records(shelf, keep), records(shelf, second)
    request = shelf.request(keep, second, third)
    guard = f'WHEN {of_second.format(second)} AND (SELECT COUNT(*) FROM locations WHERE video_id = {second}) = 0'
    with closing(sqlite3.connect(shelf.core.database)) as db:
        db.execute(f"CREATE TRIGGER broken BEFORE {change} ON {table} {guard} BEGIN SELECT RAISE(ABORT, '디스크 오류'); END")
        db.commit()
    shelf.trash.before = lambda path: path.name == '셋째.mkv' and repair(shelf)

    failed, merged = shelf.core.clean_near_duplicates(request).discards

    assert (failed.state, failed.error) == (DiscardState.NOT_MERGED, '디스크 오류')
    assert [path.name for path in failed.files.moved] == ['둘째.mkv', '둘째.mkv'] and failed.files.failures == ()
    assert merged.state == DiscardState.MERGED
    assert [video.id for video in shelf.core.excluded_videos()] == [third]
    assert records(shelf, second) == before and shelf.paths(second) == []
    assert shelf.tags(keep) == [*own[0], f'태그 {third}'] and shelf.core.transcript(keep) is None

    restored = shelf.videos / 'b/둘째.mkv'
    next(shelf.trash.folder.glob('*둘째.mkv')).rename(restored)
    shelf.core.add_file(restored)
    shelf.merge(keep, second)
    assert shelf.tags(keep) == [f'태그 {second}', f'태그 {third}']
    assert transcript(shelf, keep) == before[3] and onscreen(shelf, keep) == before[4]


def repair(shelf):
    with closing(sqlite3.connect(shelf.core.database)) as db:
        db.execute('DROP TRIGGER broken')
        db.commit()


def test_nothing_is_cleaned_during_a_scan(shelf):
    keep, other = shelf.add('원본'), shelf.add('다른 화질')
    request, scanning, checked = shelf.request(keep, other), threading.Event(), threading.Event()
    path, read = shelf.videos / 'new.mkv', shelf.media.read
    path.write_bytes(b'new')
    shelf.media.info[path] = MediaInfo(100.0, 'matroska', 1920, 1080)

    def slow_read(path):
        scanning.set()
        checked.wait(10)
        return read(path)
    shelf.media.read = slow_read
    scan = threading.Thread(target=shelf.core.scan)
    scan.start()
    try:
        assert scanning.wait(10)
        assert '검사 중입니다' in shelf.refused(request)
    finally:
        checked.set()
        scan.join()
    assert shelf.core.clean_near_duplicates(request).discards[0].state == DiscardState.MERGED


@pytest.mark.parametrize('playing', [0, 1, 2])
def test_nothing_is_cleaned_while_a_video_of_the_group_plays(shelf, playing):
    videos = full_shelf(shelf)
    request = shelf.request(*videos)
    shelf.core.playback.start(videos[playing], 0)
    assert '재생 중' in shelf.refused(request)


@pytest.mark.parametrize('lose', [lambda path: path.unlink(), lambda path: path.write_bytes(b'replaced'.ljust(100, b'.'))])
def test_nothing_is_cleaned_when_no_file_of_the_original_can_be_used(shelf, lose):
    videos = full_shelf(shelf)
    request = shelf.request(*videos)
    lose(shelf.videos / '원본.mkv')
    assert '남길 위치에 같은 내용의 파일이 없어' in shelf.refused(request)


def revisit(shelf, *video_ids):
    reel = shelf.core.start_reel()
    shelf.core.playback.report(10 * reel.video_id + 3)
    shelf.core.playback.end()
    assert any(map(shelf.core.last_video_revisited_at, video_ids))


STALE = {
    '새 태그': lambda shelf, keep, second, third: shelf.core.add_video_tag(second, '나중 태그'),
    '원본에 생긴 태그': lambda shelf, keep, second, third: shelf.core.add_video_tag(keep, f'태그 {second}'),
    '새 하이라이트': lambda shelf, keep, second, third: highlight(shelf, third, 70),
    '원본의 가까운 하이라이트': lambda shelf, keep, second, third: highlight(shelf, keep, 10 * second),
    '고친 메모': lambda shelf, keep, second, third: shelf.core.update_highlight(
        shelf.core.highlights(second)[0].id, start=10 * second, end=None, note='고침'),
    '새 시청': lambda shelf, keep, second, third: watch(shelf, second, 5),
    '원본에 생긴 자막': lambda shelf, keep, second, third: transcribe(shelf, keep, 'own'),
    '다시 만든 자막': lambda shelf, keep, second, third: transcribe(shelf, second, 'again'),
    '고친 자막': lambda shelf, keep, second, third: shelf.core.edit_transcript_line(
        second, shelf.core.transcript(second).lines[0].id, 'fixed'),
    '고친 번역': lambda shelf, keep, second, third: shelf.core.edit_translation_line(
        second, shelf.core.transcript(second).lines[0].id, '고침'),
    '고친 화면 번역': lambda shelf, keep, second, third: shelf.core.edit_onscreen_translation_line(
        shelf.core.onscreen_review_lines(shelf.core.onscreen_subtitle_regions(second)[0].id)[0].original.id, '고침'),
    '자막 싱크': lambda shelf, keep, second, third: set_delay(shelf, second, 2),
    '원본에 정한 화면 영역': lambda shelf, keep, second, third: shelf.core.set_onscreen_subtitle_regions(keep, [(TOP, 'en')]),
    '다시 본 하이라이트': lambda shelf, keep, second, third: revisit(shelf, second, third),
    '새 위치': lambda shelf, keep, second, third: shelf.add('둘째', places=('c/둘째.mkv',)),
    '옮긴 위치': lambda shelf, keep, second, third: ((shelf.videos / '셋째.mkv').rename(shelf.videos / '옮김.mkv'),
                                                shelf.media.info.update({shelf.videos / '옮김.mkv': MediaInfo(100.0, 'matroska', 1920, 1080)}),
                                                shelf.core.scan()),
    '제외한 영상': lambda shelf, keep, second, third: shelf.core.exclude_video(third),
    '무시한 쌍': lambda shelf, keep, second, third: shelf.core.dismiss_near_duplicates(DismissalRequest((keep, second, third), third)),
}


@pytest.mark.parametrize('change', STALE.values(), ids=STALE)
def test_what_changed_since_the_preview_has_to_be_confirmed_again(shelf, change):
    videos = full_shelf(shelf)
    request = shelf.request(*videos)
    change(shelf, *videos)
    assert '다시 확인' in shelf.refused(request)


def test_a_note_added_to_a_copied_highlight_has_to_be_confirmed_again(shelf):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    highlight(shelf, second, 10, note='foo')
    last = highlight(shelf, third, 10, note='bar')
    request = shelf.request(keep, second, third)
    shelf.core.update_highlight(last, start=10, end=None, note='changed')
    assert '다시 확인' in shelf.refused(request)


def test_a_translation_declined_since_the_preview_has_to_be_confirmed_again(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, discarded, 'spoken', translate=False)
    request = shelf.request(keep, discarded)
    shelf.core.remove_from_subtitle_queue(discarded)
    assert '다시 확인' in shelf.refused(request)


def near_highlights(shelf):
    videos = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    return videos, [highlight(shelf, video_id, start, note=note) for video_id, start, note in zip(videos, (10, 13, 11), 'ABD')]


def counts(records):
    return [len(part) for part in (records.tag_ids, records.new_highlights, records.enriched_highlights, records.viewings)]


def test_the_confirmed_counts_hold_for_highlights_close_to_several_videos(shelf):
    videos, _ = near_highlights(shelf)
    last = shelf.add('넷째')
    for start, note in ((14, 'E'), (12, 'F'), (40, 'G')):
        highlight(shelf, last, start, note=note, tags=['장면'])
    preview = shelf.preview(*videos, last)
    result = shelf.core.clean_near_duplicates(NearCleanupRequest(preview.choice, preview.token))
    assert [(discard.state, discard.changes) for discard in result.discards] == [(DiscardState.MERGED, ())] * 3
    assert counts(preview.records) == counts(combined(discard.records for discard in result.discards)) == [0, 2, 1, 0]
    assert highlights(shelf, videos[0]) == [(10, None, 'A / D', []), (13, None, 'B / F / E', ['장면']), (40, None, 'G', ['장면'])]


def test_a_highlight_that_now_belongs_to_an_earlier_video_has_to_be_confirmed_again(shelf):
    videos, (*_, last) = near_highlights(shelf)
    before = shelf.preview(*videos)
    shelf.core.update_highlight(last, start=12, end=None, note='D')
    now = shelf.preview(*videos)
    assert (counts(before.records), counts(now.records)) == ([0, 1, 1, 0], [0, 1, 0, 0])
    assert '다시 확인' in shelf.refused(NearCleanupRequest(before.choice, before.token))


def test_a_highlight_moved_while_an_earlier_video_leaves_stops_its_video(shelf):
    videos, (*_, last) = near_highlights(shelf)
    request = shelf.request(*videos)
    shelf.trash.after = lambda path: shelf.core.update_highlight(last, start=12, end=None, note='D')
    first, stopped = shelf.core.clean_near_duplicates(request).discards
    assert (first.state, first.changes) == (DiscardState.MERGED, ())
    assert (stopped.state, stopped.changes) == (DiscardState.STOPPED, (RecordKind.HIGHLIGHTS,))


@pytest.mark.parametrize('during', [False, True])
@pytest.mark.parametrize('change, stops', [
    (lambda shelf, chosen, near: shelf.core.update_highlight(near, start=11.5, end=None, note='고침'), False),
    (lambda shelf, chosen, near: shelf.core.add_highlight_tag(near, '새 태그'), False),
    (lambda shelf, chosen, near: shelf.core.update_highlight(chosen, start=10, end=None, note='고침'), True),
    (lambda shelf, chosen, near: shelf.core.add_highlight_tag(chosen, '새 태그'), True),
    (lambda shelf, chosen, near: shelf.core.update_highlight(chosen, start=30, end=None, note='match'), True),
    (lambda shelf, chosen, near: shelf.core.update_highlight(near, start=10.1, end=None, note='near'), True),
    (lambda shelf, chosen, near: (shelf.core.update_highlight(chosen, start=30, end=None, note='match'),
                                  shelf.core.update_highlight(near, start=10, end=None, note='match')), True)],
    ids=['고르지 않은 메모', '고르지 않은 태그', '고른 메모', '고른 태그', '고른 것이 멀어짐', '다른 것이 가까워짐', '내용이 같은 다른 것'])
def test_only_the_highlight_that_would_be_enriched_matters(shelf, change, stops, during):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    chosen, near = highlight(shelf, keep, 10, note='match'), highlight(shelf, keep, 11.5, note='near')
    highlight(shelf, third, 10.2, note='add')
    request = shelf.request(keep, second, third)
    if during:
        shelf.trash.after = lambda path: path.name == '둘째.mkv' and change(shelf, chosen, near)
        first, last = shelf.core.clean_near_duplicates(request).discards
        assert (first.state, first.changes) == (DiscardState.MERGED, ())
        assert (last.state, last.changes) == ((DiscardState.STOPPED, (RecordKind.HIGHLIGHTS,)) if stops else (DiscardState.MERGED, ()))
        return
    change(shelf, chosen, near)
    if stops:
        assert '다시 확인' in shelf.refused(request)
    else:
        result = shelf.core.clean_near_duplicates(request)
        assert [(discard.state, discard.changes) for discard in result.discards] == [(DiscardState.MERGED, ())] * 2


@pytest.mark.parametrize('during', [False, True])
def test_a_highlight_that_moves_behind_one_from_an_earlier_video_is_a_change(shelf, during):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    chosen = highlight(shelf, keep, 10, note='A')
    highlight(shelf, second, 13, note='B')
    highlight(shelf, third, 11.4, note='D')
    before = shelf.preview(keep, second, third)
    request = NearCleanupRequest(before.choice, before.token)

    def move():
        shelf.core.update_highlight(chosen, start=9.5, end=None, note='A')
    if during:
        shelf.trash.after = lambda path: path.name == '둘째.mkv' and move()
        first, last = shelf.core.clean_near_duplicates(request).discards
        assert (first.state, last.state, last.changes) == (DiscardState.MERGED, DiscardState.STOPPED, (RecordKind.HIGHLIGHTS,))
        return
    move()
    assert (counts(before.records), counts(shelf.preview(keep, second, third).records)) == ([0, 1, 1, 0], [0, 1, 0, 0])
    assert '다시 확인' in shelf.refused(request)


def tag_video(shelf, video_id, name):
    shelf.core.add_video_tag(video_id, name)


def tag_highlight(shelf, video_id, name):
    highlight(shelf, video_id, 10, tags=[name])


def rename_tag(shelf, name, new):
    shelf.core.rename_tag(next(tag.id for tag in shelf.core.tags() if tag.name == name), new)


@pytest.mark.parametrize('put, kind', [(tag_video, RecordKind.TAGS), (tag_highlight, RecordKind.HIGHLIGHTS)])
def test_a_renamed_tag_is_a_change(shelf, put, kind):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    put(shelf, third, 'old')
    request = shelf.request(keep, second, third)
    rename_tag(shelf, 'old', 'new')
    assert '다시 확인' in shelf.refused(request)
    request = shelf.request(keep, second, third)
    shelf.trash.after = lambda path: path.name == '둘째.mkv' and rename_tag(shelf, 'new', 'newer')
    first, stopped = shelf.core.clean_near_duplicates(request).discards
    assert (first.state, stopped.state, stopped.changes) == (DiscardState.MERGED, DiscardState.STOPPED, (kind,))
    request = shelf.request(keep, third)
    shelf.trash.after = lambda path: rename_tag(shelf, 'newer', 'newest')
    merged, = shelf.core.clean_near_duplicates(request).discards
    assert (merged.state, merged.changes) == (DiscardState.MERGED, (kind,))


IRRELEVANT = {
    '원본에만 있는 태그': lambda shelf, keep, second, third: shelf.core.add_video_tag(keep, '무관'),
    '원본의 먼 하이라이트': lambda shelf, keep, second, third: shelf.core.update_highlight(
        shelf.core.highlights(keep)[0].id, start=91, end=None, note='고침'),
    '원본 자막의 번역': lambda shelf, keep, second, third: shelf.core.process_next_translation(),
    '버릴 영상의 자막': lambda shelf, keep, second, third: shelf.core.edit_transcript_line(
        third, shelf.core.transcript(third).lines[0].id, 'fixed'),
    '원본의 자막 싱크': lambda shelf, keep, second, third: set_delay(shelf, keep, 2)}


@pytest.mark.parametrize('change', IRRELEVANT.values(), ids=IRRELEVANT)
@pytest.mark.parametrize('during', [False, True])
def test_a_change_the_merge_does_not_use_does_not_stop_the_cleanup(shelf, change, during):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    for video_id in (second, third):
        shelf.core.add_video_tag(video_id, f'태그 {video_id}')
        highlight(shelf, video_id, 10 * video_id)
        transcribe(shelf, video_id, 'spoken')
    highlight(shelf, keep, 90)
    shelf.translator.glossary = (GlossaryEntry('own', '번역'),)
    transcribe(shelf, keep, 'own', translate=False)
    request = shelf.request(keep, second, third)
    if during:
        shelf.trash.after = lambda path: path.name == '둘째.mkv' and change(shelf, keep, second, third)
    else:
        change(shelf, keep, second, third)
    result = shelf.core.clean_near_duplicates(request)
    assert [(discard.state, discard.changes) for discard in result.discards] == [(DiscardState.MERGED, ())] * 2


def four_videos(shelf):
    keep, *discard = [shelf.add(name) for name in ('원본', '둘째', '셋째', '넷째')]
    highlight(shelf, keep, 10, note='원본')
    for index, video_id in enumerate(discard):
        for tag in ('공통', f'태그 {index}'):
            shelf.core.add_video_tag(video_id, tag)
        highlight(shelf, video_id, 10 + index, note=f'메모 {index}', tags=['장면'])
        highlight(shelf, video_id, 50 + index, note=f'메모 {index}')
        watch(shelf, video_id, 20 + index)
        transcribe(shelf, video_id, f'spoken {index}')
        read_screen(shelf, video_id, (BAND, 'en', [f'screen {index}']))
        set_delay(shelf, video_id, index + 1)
    return keep, *discard


DONE, UNTOUCHED = (DiscardState.MERGED, ()), (DiscardState.STOPPED, (RecordKind.TAGS,))


@pytest.mark.parametrize('moment, change, expected', [
    (None, None, [DONE] * 3),
    ('둘째', lambda core, ids: core.add_video_tag(ids[2], '나중'), [DONE, UNTOUCHED, DONE]),
    ('둘째', lambda core, ids: core.add_video_tag(ids[0], '태그 1'), [DONE, UNTOUCHED, DONE]),
    ('둘째', lambda core, ids: core.add_video_tag(ids[0], '공통'), [(DiscardState.MERGED, (RecordKind.TAGS,)), UNTOUCHED, UNTOUCHED]),
    ('마감', lambda core, ids: core.add_video_tag(ids[0], '태그 1'), [DONE, UNTOUCHED, DONE])],
    ids=['바뀐 것 없음', '다음 영상', '원본', '원본의 공통 태그', '합친 뒤 원본'])
def test_only_changes_from_outside_stop_the_videos_they_concern(shelf, monkeypatch, moment, change, expected):
    keep, *discard = four_videos(shelf)
    preview = shelf.preview(keep, *discard)
    if moment == '마감':
        follow, changed = shelf.core._follow_merge, []
        monkeypatch.setattr(shelf.core, '_follow_merge', lambda *args: (
            follow(*args), changed or (changed.append(True), change(shelf.core, (keep, *discard)))))
    elif moment:
        shelf.trash.after = lambda path: path.name == f'{moment}.mkv' and change(shelf.core, (keep, *discard))
    result = shelf.core.clean_near_duplicates(NearCleanupRequest(preview.choice, preview.token))
    assert [(discard.state, discard.changes) for discard in result.discards] == expected
    if moment is None:
        assert counts(preview.records) == counts(combined(discard.records for discard in result.discards)) == [4, 1, 1, 7]
        assert transcript(shelf, keep) == ([(1, 3, 'spoken 0')], ['spoken 0 번역']) and shelf.core.subtitle_delay(keep) == 0.1


def test_a_merge_that_fails_does_not_undo_the_one_before(shelf):
    keep, *discard = four_videos(shelf)
    request = shelf.request(keep, *discard)
    with closing(sqlite3.connect(shelf.core.database)) as db:
        db.execute(f"""CREATE TRIGGER broken BEFORE INSERT ON video_tags
            WHEN NEW.tag_id = (SELECT id FROM tags WHERE name = '태그 1')
                AND (SELECT COUNT(*) FROM locations WHERE video_id = {discard[0]}) = 0
            BEGIN SELECT RAISE(ABORT, '디스크 오류'); END""")
        db.commit()
    first, failed, last = shelf.core.clean_near_duplicates(request).discards
    assert [(result.state, result.changes) for result in (first, last)] == [DONE] * 2
    assert (failed.state, failed.error) == (DiscardState.NOT_MERGED, '디스크 오류')
    assert {video.id for video in shelf.core.excluded_videos()} == {first.video_id, last.video_id}
    assert shelf.tags(keep) == ['공통', '태그 0', '태그 2']


@pytest.mark.parametrize('failures', [1, 2])
def test_records_that_cannot_be_read_stop_only_the_videos_not_yet_moved(shelf, monkeypatch, failures):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    shelf.core.add_video_tag(second, '강의')
    request, read, failed = shelf.request(keep, second, third), near_duplicate_cleanup.target_records, []

    def unreadable_once_merged(db, video_id):
        if len(failed) < failures and db.execute('SELECT 1 FROM video_tags WHERE video_id = ?', (keep,)).fetchone():
            failed.append(True)
            raise sqlite3.OperationalError('disk I/O error')
        return read(db, video_id)
    monkeypatch.setattr(near_duplicate_cleanup, 'target_records', unreadable_once_merged)
    first, stopped = shelf.core.clean_near_duplicates(request).discards
    assert (first.state, first.changes) == DONE and shelf.tags(keep) == ['강의']
    assert stopped.state == DiscardState.STOPPED and '확인하지 못했습니다' in stopped.error
    assert shelf.paths(third) == ['셋째.mkv']


def merging(monkeypatch, before=lambda source, db: None):
    merged, original = [], near_duplicate_cleanup.merge_records

    def merge(db, source, *args, **kwargs):
        before(source, db)
        merged.append(source.video_id)
        return original(db, source, *args, **kwargs)
    monkeypatch.setattr(near_duplicate_cleanup, 'merge_records', merge)
    return merged


def test_each_video_is_merged_once_for_the_preview_and_once_for_the_cleanup(shelf, monkeypatch):
    keep, *discard = four_videos(shelf)
    merged = merging(monkeypatch)
    request = shelf.request(keep, *discard)
    assert merged == discard
    shelf.core.clean_near_duplicates(request)
    assert merged == discard * 2


@pytest.mark.parametrize('writes', [1, 3])
def test_the_preview_reads_the_records_without_holding_up_other_writes(shelf, monkeypatch, writes):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    read, written = near_duplicate_cleanup.source_records, []

    def write_meanwhile(db, video_id, *args):
        records = read(db, video_id, *args)
        if video_id == third and len(written) < writes:
            written.append(f'나중 태그 {len(written)}')
            writer = threading.Thread(target=lambda: shelf.core.add_video_tag(second, written[-1]))
            writer.start()
            writer.join(10)
            assert not writer.is_alive()
        return records
    monkeypatch.setattr(near_duplicate_cleanup, 'source_records', write_meanwhile)
    preview = shelf.preview(keep, second, third)
    assert len(preview.records.tag_ids) == len(written) == writes
    assert shelf.preview(keep, second, third).token == preview.token
    result = shelf.core.clean_near_duplicates(NearCleanupRequest(preview.choice, preview.token))
    assert [(discard.state, discard.changes) for discard in result.discards] == [DONE] * 2


def test_the_preview_works_out_its_token_without_holding_up_other_writes(shelf, monkeypatch):
    videos, _ = near_highlights(shelf)
    inputs, asked = near_duplicate_cleanup.merge_inputs, []

    def writable(source, target):
        with closing(sqlite3.connect(shelf.core.database, timeout=0)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.rollback()
        asked.append(source.video_id)
        return inputs(source, target)
    monkeypatch.setattr(near_duplicate_cleanup, 'merge_inputs', writable)
    shelf.preview(*videos)
    assert asked == list(videos[1:])


@pytest.mark.parametrize('commits, tagged, state, changes', [
    (1, '다른 화질', DiscardState.STOPPED, (RecordKind.TAGS,)), (1, '원본', DiscardState.MERGED, ()),
    (99, '원본', DiscardState.STOPPED, ())], ids=['합칠 기록', '무관한 기록', '읽을 때마다'])
def test_a_commit_while_the_records_are_read_for_the_last_time_is_seen(shelf, monkeypatch, commits, tagged, state, changes):
    videos = {name: shelf.add(name) for name in ('원본', '다른 화질')}
    request, read, committed, about_to_move = shelf.request(*videos.values()), near_duplicate_cleanup.source_records, [], []

    def commit_before(db, video_id, *args):
        if about_to_move and len(committed) < commits:
            writer = threading.Thread(target=lambda: shelf.core.add_video_tag(videos[tagged], f'나중 {len(committed)}'))
            writer.start()
            writer.join(10)
            assert not writer.is_alive()
            committed.append(len(shelf.trash))
        return read(db, video_id, *args)
    monkeypatch.setattr(near_duplicate_cleanup, 'source_records', commit_before)
    shelf.trash.preparing = about_to_move.append
    result, = shelf.core.clean_near_duplicates(request).discards
    assert (result.state, result.changes) == (state, changes) and set(committed) == {0}
    assert len(shelf.trash) == (state == DiscardState.MERGED)
    if commits > 1:
        assert len(committed) < 10 and '다시 정리하세요' in result.error


def test_the_same_preview_has_the_same_token(shelf):
    videos = full_shelf(shelf)
    for video_id in videos[1:]:
        highlight(shelf, video_id, 70, note=f'{video_id}', tags=['장면'])
    assert shelf.preview(*videos).token == shelf.preview(*videos).token


@pytest.mark.parametrize('make_stale', [
    lambda shelf, keep, other: shelf.core.add_video_tag(other, '나중 태그'),
    lambda shelf, keep, other: (shelf.videos / '원본.mkv').unlink()])
def test_a_refusal_known_beforehand_does_not_read_the_subtitles_again(shelf, make_stale):
    keep, other = shelf.add('원본'), shelf.add('다른 화질')
    request = shelf.request(keep, other)
    (shelf.videos / '다른 화질.ko.srt').write_text(SRT, encoding='utf-8')
    make_stale(shelf, keep, other)
    shelf.refused(request)


@pytest.mark.parametrize('change, kinds', [
    (lambda shelf, keep, third: shelf.core.add_video_tag(third, '나중 태그'), {RecordKind.TAGS}),
    (lambda shelf, keep, third: shelf.core.add_video_tag(keep, '셋째 태그'), {RecordKind.TAGS}),
    (lambda shelf, keep, third: shelf.core.update_highlight(
        shelf.core.highlights(keep)[0].id, start=30, end=None, note='옮김'), {RecordKind.HIGHLIGHTS})])
@pytest.mark.parametrize('stuck', [False, True])
def test_what_changed_during_the_move_stops_the_videos_not_yet_started(shelf, change, kinds, stuck):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    for video_id, name in ((second, '둘째'), (third, '셋째')):
        shelf.core.add_video_tag(video_id, f'{name} 태그')
        shelf.core.add_video_tag(video_id, '같은 태그')
    highlight(shelf, keep, 80)
    highlight(shelf, third, 30, tags=['장면'])
    request, changed, prepared = shelf.request(keep, second, third), [], []
    shelf.trash.preparing = lambda path: prepared.append(path.name)
    shelf.trash.before = lambda path: changed or (changed.append(path), change(shelf, keep, third))
    if stuck:
        shelf.trash.refused[shelf.videos / '둘째.mkv'] = '다른 프로그램이 쓰고 있습니다.'
    first, stopped = shelf.core.clean_near_duplicates(request).discards
    assert first.state == (DiscardState.FILES_LEFT if stuck else DiscardState.MERGED) and first.changes == ()
    assert stopped.state == DiscardState.STOPPED and '다시 확인' in stopped.error
    assert set(stopped.changes) == kinds and prepared == ['둘째.mkv']
    assert shelf.paths(third) == ['셋째.mkv'] and third not in {video.id for video in shelf.core.excluded_videos()}


def test_what_changed_after_the_files_left_is_merged_and_told(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, discarded, 'foo')
    shelf.core.add_video_tag(discarded, '태그')
    shelf.core.request_subtitles(keep)
    shelf.transcriber.lines = ('late',)
    request = shelf.request(keep, discarded)
    shelf.trash.after = lambda path: shelf.core.process_next_subtitle()
    merged, = shelf.core.clean_near_duplicates(request).discards
    assert merged.state == DiscardState.MERGED and shelf.tags(keep) == ['태그']
    assert transcript(shelf, keep) == ([(1, 3, 'late')], None)
    assert merged.changes == (RecordKind.TRANSCRIPT, RecordKind.TRANSCRIPT_TRANSLATION)


def test_a_note_fixed_after_the_files_left_is_merged_and_told(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    added = highlight(shelf, discarded, 10, note='처음')
    request = shelf.request(keep, discarded)
    shelf.trash.after = lambda path: shelf.core.update_highlight(added, start=10, end=None, note='고침')
    merged, = shelf.core.clean_near_duplicates(request).discards
    assert merged.state == DiscardState.MERGED and merged.changes == (RecordKind.HIGHLIGHTS,)
    assert highlights(shelf, keep) == [(10, None, '고침', [])]


@pytest.mark.parametrize('when, state', [('preparing', DiscardState.STOPPED), ('after', DiscardState.MERGED)])
@pytest.mark.parametrize('places', [('다른 화질.mkv',), ('a/다른 화질.mkv', 'b/다른 화질.mkv')])
def test_a_change_counts_as_before_the_move_until_the_first_file_leaves(shelf, when, state, places):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질', places=places)
    request, changed = shelf.request(keep, discarded), []

    def tag(path):
        if not changed:
            changed.append((path.exists(), len(shelf.trash)))
            shelf.core.add_video_tag(discarded, '나중 태그')
    setattr(shelf.trash, when, tag)
    result, = shelf.core.clean_near_duplicates(request).discards
    assert changed == [(True, 0) if when == 'preparing' else (False, 1)]
    assert (result.state, result.changes) == (state, (RecordKind.TAGS,))
    assert len(shelf.trash) == (0 if state == DiscardState.STOPPED else len(places))
    assert shelf.tags(keep) == ([] if state == DiscardState.STOPPED else ['나중 태그'])


def test_a_transcript_that_was_never_translated_does_not_lose_a_translation(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, discarded, 'foo', translate=False)
    shelf.core.remove_from_subtitle_queue(discarded)
    shelf.core.request_subtitles(keep)
    shelf.transcriber.lines = ('late',)
    request = shelf.request(keep, discarded)
    shelf.trash.after = lambda path: shelf.core.process_next_subtitle()
    merged, = shelf.core.clean_near_duplicates(request).discards
    assert merged.state == DiscardState.MERGED and merged.changes == (RecordKind.TRANSCRIPT,)


@pytest.mark.parametrize('edit, kinds', [
    (lambda core, video_id, line: core.edit_transcript_line(video_id, line.id, 'fixed'), (RecordKind.TRANSCRIPT,)),
    (lambda core, video_id, line: core.edit_translation_line(video_id, line.id, '고침'), (RecordKind.TRANSCRIPT_TRANSLATION,))])
def test_only_the_part_of_a_transcript_that_changed_is_told(shelf, edit, kinds):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, discarded, 'foo', translate=kinds == (RecordKind.TRANSCRIPT_TRANSLATION,))
    request = shelf.request(keep, discarded)
    shelf.trash.after = lambda path: edit(shelf.core, discarded, shelf.core.transcript(discarded).lines[0])
    merged, = shelf.core.clean_near_duplicates(request).discards
    assert merged.state == DiscardState.MERGED and merged.changes == kinds


def test_a_subtitle_that_appeared_since_the_preview_has_to_be_confirmed_again(shelf):
    keep, other = shelf.add('원본'), shelf.add('다른 화질')
    request, subtitle = shelf.request(keep, other), shelf.videos / '다른 화질.ko.srt'
    subtitle.write_text(SRT, encoding='utf-8')
    with pytest.raises(ValueError, match='다시 확인'):
        shelf.core.clean_near_duplicates(request)
    assert len(shelf.trash) == 0 and shelf.paths(other) == ['다른 화질.mkv']
    assert shelf.preview(keep, other).disconnects == (subtitle,)


@pytest.mark.parametrize('video_ids', [lambda keep, other, apart: (keep, other, apart), lambda keep, other, apart: (keep, apart)])
def test_only_a_near_duplicate_group_is_cleaned(shelf, video_ids):
    videos = video_ids(shelf.add('원본'), shelf.add('다른 화질'), shelf.add('무관', look=scene(0, 1)))
    assert '다시 확인' in shelf.refused(shelf.request(*videos))


def test_nothing_is_cleaned_without_a_trash(tmp_path):
    shelf = Shelf(tmp_path)
    keep, other = shelf.add('원본'), shelf.add('다른 화질')
    shelf.core.close()
    shelf.core = AppCore(media=shelf.media, clock=lambda: shelf.now, database=shelf.core.database, scene_encoder=FrontEncoder())
    try:
        assert '휴지통을 쓸 수 없어' in shelf.refused(shelf.request(keep, other))
    finally:
        shelf.core.close()


def test_losing_the_original_midway_stops_the_rest_but_keeps_what_is_done(shelf, monkeypatch):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    last = shelf.add('넷째')
    request = shelf.request(keep, second, third, last)
    with monkeypatch.context() as patch:
        change_just_before_access(patch, shelf.videos / '셋째.mkv', 1, lambda: (shelf.videos / '원본.mkv').rename(shelf.videos / '빼둠'))
        done, caught, stopped = shelf.core.clean_near_duplicates(request).discards
    assert (done.state, caught.state, stopped.state) == (DiscardState.MERGED, DiscardState.FILES_LEFT, DiscardState.STOPPED)
    for reason in (caught.files.failures[0].reason, stopped.error):
        assert '남길 위치에 같은 내용의 파일이 없어' in reason
    assert len(shelf.trash) == 1 and [video.id for video in shelf.core.excluded_videos()] == [second]
    assert shelf.paths(third) == ['셋째.mkv'] and shelf.paths(last) == ['넷째.mkv']


@pytest.mark.parametrize('played', ['원본', '둘째', '셋째', '넷째'])
@pytest.mark.parametrize('ended', [False, True])
def test_playing_any_video_of_the_group_midway_stops_the_rest(shelf, played, ended):
    videos = {name: shelf.add(name) for name in ('원본', '둘째', '셋째', '넷째')}

    def play(path):
        if path.name == '셋째.mkv':
            shelf.core.playback.start(videos[played], 0, record_viewing=False)
            if ended:
                shelf.core.playback.end()
    shelf.trash.preparing = play
    done, during, stopped = shelf.clean(*videos.values()).discards
    assert done.state == DiscardState.MERGED
    for left in (during, stopped):
        assert left.state == DiscardState.STOPPED and '재생' in left.error and left.files.moved == ()
    assert shelf.paths(videos['셋째']) == ['셋째.mkv'] and shelf.paths(videos['넷째']) == ['넷째.mkv']


def test_playing_another_video_of_the_group_leaves_the_files_not_yet_moved(shelf):
    keep, second, third = shelf.add('원본'), shelf.add('둘째', places=('a/둘째.mkv', 'b/둘째.mkv')), shelf.add('셋째')
    shelf.trash.after = lambda path: shelf.core.playback.start(third, 0, record_viewing=False)
    left, stopped = shelf.clean(keep, second, third).discards
    assert left.state == DiscardState.FILES_LEFT and '재생' in left.files.failures[0].reason
    assert shelf.paths(second) == ['b/둘째.mkv'] and stopped.state == DiscardState.STOPPED


def test_a_playback_whose_start_is_still_being_recorded_stops_the_cleanup(shelf):
    videos = {name: shelf.add(name) for name in ('원본', '둘째', '셋째', '넷째')}
    request = shelf.request(*videos.values())
    recording, cleaned = threading.Event(), threading.Event()

    def clock():
        if threading.current_thread() is player:
            recording.set()
            assert cleaned.wait(10)
        return shelf.now
    shelf.clock = clock
    player = threading.Thread(target=lambda: shelf.core.playback.start(videos['넷째'], 0))

    def play(path):
        if path.name == '둘째.mkv':
            player.start()
            assert recording.wait(10)
    shelf.trash.preparing = play
    try:
        result = shelf.core.clean_near_duplicates(request)
    finally:
        cleaned.set()
        player.join()
    assert [discard.state for discard in result.discards] == [DiscardState.STOPPED] * 3
    assert all('재생' in discard.error for discard in result.discards) and len(shelf.trash) == 0


def test_playing_a_video_outside_the_group_does_not_stop_the_cleanup(shelf):
    keep, second, third, other = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째'), shelf.add('무관', look=scene(0, 1))
    shelf.trash.preparing = lambda path: shelf.core.playback.start(other, 0)
    shelf.merge(keep, second, third)


def test_external_subtitle_files_are_left_exactly_as_they_were(shelf):
    keep, other = shelf.add('원본', places=('원본.mkv', '드라마.1080p.mkv')), shelf.add('다른 화질', places=('드라마.mkv',))
    lost, taken_over = shelf.videos / '드라마.ko.srt', shelf.videos / '드라마.1080p.en.srt'
    for subtitle in (lost, taken_over):
        subtitle.write_text(SRT, encoding='utf-8')
    shelf.core.scan()
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in shelf.videos.glob('*.srt')}
    assert [file.path for file in shelf.core.external_subtitles(other)] == [lost]
    assert shelf.preview(keep, other).disconnects == (lost,)
    shelf.merge(keep, other)
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in shelf.videos.glob('*.srt')} == before
    assert [file.path for file in shelf.core.external_subtitles(keep)] == [taken_over]
    assert shelf.core.external_subtitles(other) == ()


@pytest.mark.parametrize('durations, differ', [((100.0, 102.0), False), ((100.0, 102.01), True), ((100.0, 97.9), True),
                                               ((100.0, 101.0, 102.5), True), ((101.0, 99.5, 102.5), False)])
def test_a_length_difference_over_two_seconds_is_told(shelf, durations, differ):
    videos = [shelf.add(f'영상 {index}', duration=duration) for index, duration in enumerate(durations)]
    assert shelf.preview(*videos).lengths_differ is differ


def test_the_discarded_video_leaves_every_view_while_its_records_stay(shelf):
    keep, second, third = full_shelf(shelf)
    highlight(shelf, second, 60, note='둘째의 메모')
    before = records(shelf, second)
    shelf.merge(keep, second, third)
    core = shelf.core
    assert {result.video_id for query in ('둘째', '메모', 'spoken', 'Hello') for result in core.search(query).results} == {keep}
    reel = core.start_reel()
    assert (reel.video_id, reel.total) == (keep, len(core.highlights(keep)))
    core.playback.end()
    assert {item.video.id for row in core.recommendations() for item in row.items} <= {keep}
    assert records(shelf, second) == before
    assert saved(shelf, 'SELECT excluded FROM videos WHERE id = :video', second) == [(1,)]
    assert core.subtitle_queue(kind=None) == ()


def test_a_transcript_without_lines_is_neither_copied_nor_kept_over_real_lines(shelf):
    keep, other = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, other, translate=False)
    shelf.core.request_subtitles(keep)
    assert shelf.preview(keep, other).records.subtitles == ()
    shelf.transcriber.lines = ()
    shelf.core.process_next_subtitle()
    transcribe(shelf, other, 'spoken')
    shelf.merge(keep, other)
    assert transcript(shelf, keep) == ([(1, 3, 'spoken')], ['spoken 번역'])


def test_an_empty_transcript_does_not_cancel_the_transcription_of_the_original(shelf):
    keep, other = shelf.add('원본'), shelf.add('다른 화질')
    transcribe(shelf, other, translate=False)
    shelf.core.request_subtitles(keep)
    shelf.merge(keep, other)
    assert [entry.video_id for entry in shelf.core.subtitle_queue(kind=None)] == [keep]


def test_a_waiting_transcription_of_the_discarded_video_is_dropped(shelf):
    keep, other = shelf.add('원본'), shelf.add('다른 화질')
    shelf.core.request_subtitles(other)
    shelf.merge(keep, other)
    assert shelf.core.subtitle_queue(kind=None) == ()


def test_series_membership_and_episode_slot_follow_to_the_original(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    ep0, ep1, ep3 = (shelf.add(name, look=scene(0, index)) for index, name in enumerate(('프롤로그', '첫편', '마지막편'), 1))
    created = shelf.core.create_series('내 시리즈', (ep0, ep1, discarded, ep3))

    preview = shelf.preview(keep, discarded)
    assert preview.records.series is not None
    assert (preview.records.series.series_id, preview.records.series.name,
            preview.records.series.position, preview.records.series.episode) == (created.id, '내 시리즈', 2, 3)

    shelf.core.exclude_video(ep0)
    before = shelf.everything()
    preview_with_excluded = shelf.preview(keep, discarded)
    assert shelf.everything() == before
    assert (preview_with_excluded.records.series.series_id, preview_with_excluded.records.series.name,
            preview_with_excluded.records.series.position, preview_with_excluded.records.series.episode) == (
        created.id, '내 시리즈', 2, 2)

    result = shelf.merge(keep, discarded)
    assert result.discards[0].records.series == preview_with_excluded.records.series
    series = shelf.core.series_for_video(keep)
    assert series is not None and series.id == created.id and series.video_ids == (ep1, keep, ep3)
    assert shelf.core.series_for_video(discarded) is None
    assert shelf.core.series() == (series,)

    watch(shelf, ep1, 95)
    assert next_episode(series.video_ids, shelf.core.viewing_status_map()) == keep
    watch(shelf, keep, 95)
    assert next_episode(series.video_ids, shelf.core.viewing_status_map()) == ep3

    shelf.restore(discarded)
    assert shelf.core.series_for_video(discarded) is None
    assert shelf.core.series_for_video(keep).video_ids == (ep1, keep, ep3)


def test_series_of_the_original_is_never_replaced(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    other_a, other_b = shelf.add('A 2화', look=scene(0, 1)), shelf.add('B 1화', look=scene(0, 2))
    series_a = shelf.core.create_series('시리즈 A', (keep, other_a))
    series_b = shelf.core.create_series('시리즈 B', (other_b, discarded))

    assert shelf.preview(keep, discarded).records.series is None
    result = shelf.merge(keep, discarded)
    assert result.discards[0].records.series is None
    assert shelf.core.series_for_video(keep).id == series_a.id
    assert shelf.core.series_for_video(keep).video_ids == (keep, other_a)
    assert shelf.core.series_for_video(other_b).video_ids == (other_b,)

    shelf.restore(discarded)
    assert shelf.core.series_for_video(discarded).id == series_b.id
    assert shelf.core.series_for_video(other_b).video_ids == (other_b, discarded)


def test_edited_series_wins_over_automatic_series(shelf):
    keep = shelf.add('원본', places=('elsewhere/원본.mkv',))
    auto_ep1 = shelf.add('자동1화', places=('auto/Drama E01.mkv',), look=scene(0, 1))
    b1_auto = shelf.add('자동2화', places=('auto/Drama E02.mkv',))
    b2_edited = shelf.add('수동둘째', places=('manual/둘째편.mkv',))
    manual_ep1 = shelf.add('수동첫째', places=('manual/첫편.mkv',), look=scene(0, 2))
    auto_series = shelf.core.series_for_video(b1_auto)
    assert auto_series is not None and not auto_series.edited
    edited_series = shelf.core.create_series('직접 묶음', (manual_ep1, b2_edited))

    preview = shelf.preview(keep, b1_auto, b2_edited)
    assert preview.records.series is not None
    assert (preview.records.series.series_id, preview.records.series.name,
            preview.records.series.position, preview.records.series.episode) == (edited_series.id, '직접 묶음', 1, 2)

    result = shelf.merge(keep, b1_auto, b2_edited)
    assert result.discards[0].records.series is None
    assert result.discards[1].records.series == preview.records.series
    assert shelf.core.series_for_video(keep).id == edited_series.id
    assert shelf.core.series_for_video(keep).video_ids == (manual_ep1, keep)
    assert shelf.core.series_for_video(b2_edited) is None
    assert shelf.core.series_for_video(auto_ep1).video_ids == (auto_ep1,)
    shelf.core.restore_video(b1_auto)
    assert shelf.core.series_for_video(b1_auto).id == auto_series.id
    assert shelf.core.series_for_video(b1_auto).video_ids == (auto_ep1, b1_auto)


def test_same_priority_edited_series_picks_first_in_discard_order(shelf):
    keep, b1, b2 = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    other1, other2 = shelf.add('첫번째짝', look=scene(0, 1)), shelf.add('두번째짝', look=scene(0, 2))
    s1 = shelf.core.create_series('편집 1', (other1, b1))
    s2 = shelf.core.create_series('편집 2', (other2, b2))

    preview = shelf.preview(keep, b1, b2)
    assert preview.records.series.series_id == s1.id
    result = shelf.merge(keep, b1, b2)
    assert result.discards[0].records.series.series_id == s1.id
    assert result.discards[1].records.series is None
    assert shelf.core.series_for_video(keep).video_ids == (other1, keep)
    assert shelf.core.series_for_video(other2).video_ids == (other2,)
    shelf.core.restore_video(b2)
    assert shelf.core.series_for_video(b2).id == s2.id
    assert shelf.core.series_for_video(b2).video_ids == (other2, b2)


def test_file_move_or_merge_failure_leaves_series_unchanged(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    ep1 = shelf.add('첫편', look=scene(0, 1))
    created = shelf.core.create_series('내 시리즈', (ep1, discarded))

    shelf.trash.refused[shelf.videos / '다른 화질.mkv'] = '사용 중'
    left, = shelf.clean(keep, discarded).discards
    assert left.state == DiscardState.FILES_LEFT and left.records.series is None
    assert shelf.core.series_for_video(keep) is None
    assert shelf.core.series_for_video(discarded).video_ids == (ep1, discarded)

    shelf.trash.refused.clear()
    request = shelf.request(keep, discarded)
    with closing(sqlite3.connect(shelf.core.database)) as db:
        db.execute(f"CREATE TRIGGER broken BEFORE UPDATE ON videos WHEN NEW.id = {discarded} "
                   "BEGIN SELECT RAISE(ABORT, '디스크 오류'); END")
        db.commit()
    failed, = shelf.core.clean_near_duplicates(request).discards
    assert failed.state == DiscardState.NOT_MERGED
    assert shelf.core.series_for_video(keep) is None
    assert shelf.core.series_for_video(discarded).id == created.id
    assert shelf.core.series_for_video(discarded).video_ids == (ep1, discarded)


def restore_to(shelf, video_id, place):
    name = Path(place).name
    trashed = next(file for file in shelf.trash.folder.iterdir() if file.name.endswith(f'-{name}'))
    destination = shelf.videos / place
    destination.parent.mkdir(parents=True, exist_ok=True)
    trashed.rename(destination)
    shelf.core.scan()
    shelf.core.restore_video(video_id)
    shelf.core.scan()


@pytest.mark.parametrize('edited', [False, True])
def test_inherited_series_survives_rescan_for_automatic_and_edited_series(shelf, edited):
    keep = shelf.add('원본', places=('elsewhere/unrelated.mkv',))
    ep1 = shelf.add('1화', places=('shows/Show E01.mkv',), look=scene(0, 1))
    ep2 = shelf.add('2화', places=('shows/Show E02.mkv',))
    ep3 = shelf.add('3화', places=('shows/Show E03.mkv',), look=scene(0, 2))
    series = shelf.core.series_for_video(ep2)
    assert series is not None and not series.edited
    if edited:
        series = shelf.core.update_series(series.id, name='직접 편집한 시리즈', video_ids=(ep1, ep2, ep3))
        assert series.edited

    shelf.merge(keep, ep2)
    shelf.core.scan()

    after = shelf.core.series_for_video(keep)
    assert after is not None and after.id == series.id and after.edited is edited
    assert after.video_ids == (ep1, keep, ep3)

    restore_to(shelf, ep2, 'shows/Show E02.mkv')
    assert shelf.core.series_for_video(ep2) is None
    assert shelf.core.series_for_video(keep).video_ids == (ep1, keep, ep3)

    ep4 = shelf.add('4화', places=('shows/Show E04.mkv',), look=scene(0, 3))
    shelf.core.scan()
    extended = shelf.core.series_for_video(keep)
    assert extended is not None and extended.id == series.id and extended.edited is edited
    assert extended.video_ids == (ep1, keep, ep3, ep4)


def test_restoring_auto_added_episode_in_edited_series_does_not_duplicate_episode(shelf):
    keep = shelf.add('원본', places=('elsewhere/unrelated.mkv',))
    ep1 = shelf.add('1화', places=('shows/Show E01.mkv',), look=scene(0, 1))
    ep2 = shelf.add('2화', places=('shows/Show E02.mkv',), look=scene(0, 2))
    series = shelf.core.series_for_video(ep1)
    shelf.core.update_series(series.id, name='편집 시리즈', video_ids=(ep1, ep2))
    ep3 = shelf.add('3화', places=('shows/Show E03.mkv',))
    assert shelf.core.series_for_video(ep3).id == series.id

    shelf.merge(keep, ep3)
    restore_to(shelf, ep3, 'shows/Show E03.mkv')
    assert shelf.core.series_for_video(ep3) is None
    assert shelf.core.series_for_video(keep).video_ids == (ep1, ep2, keep)


def test_automatic_series_tie_picks_first_and_failed_edited_falls_back_to_automatic(shelf):
    keep1 = shelf.add('원본1', places=('elsewhere/orig1.mkv',))
    shelf.add('A1', places=('auto1/Alpha E01.mkv',), look=scene(0, 1))
    b1 = shelf.add('A2', places=('auto1/Alpha E02.mkv',))
    shelf.add('B1', places=('auto2/Beta E01.mkv',), look=scene(0, 2))
    b2 = shelf.add('B2', places=('auto2/Beta E02.mkv',))
    s1, s2 = shelf.core.series_for_video(b1), shelf.core.series_for_video(b2)
    assert s1 and s2 and not s1.edited and not s2.edited

    preview = shelf.preview(keep1, b1, b2)
    assert preview.records.series.series_id == s1.id
    result = shelf.merge(keep1, b1, b2)
    assert result.discards[0].records.series.series_id == s1.id
    assert result.discards[1].records.series is None
    shelf.core.scan()
    assert shelf.core.series_for_video(keep1).id == s1.id and not shelf.core.series_for_video(keep1).edited
    shelf.core.restore_video(b2)
    assert shelf.core.series_for_video(b2).id == s2.id

    keep2 = shelf.add('원본2', places=('elsewhere/orig2.mkv',), look=scene(0, 0, 1))
    edited_other = shelf.add('편집짝', places=('manual2/짝.mkv',), look=scene(0, 3))
    b_edited = shelf.add('편집대상', places=('manual2/대상.mkv',), look=scene(0, 0, 1))
    auto_other = shelf.add('감마1', places=('auto3/Gamma E01.mkv',), look=scene(0, 4))
    b_auto = shelf.add('감마2', places=('auto3/Gamma E02.mkv',), look=scene(0, 0, 1))
    edited_series = shelf.core.create_series('편집 우선', (edited_other, b_edited))
    auto_series = shelf.core.series_for_video(b_auto)
    assert auto_series is not None and not auto_series.edited

    shelf.trash.refused[shelf.videos / 'manual2/대상.mkv'] = '사용 중'
    left, merged = shelf.clean(keep2, b_edited, b_auto).discards
    assert left.state == DiscardState.FILES_LEFT and left.records.series is None
    assert merged.state == DiscardState.MERGED and merged.records.series.series_id == auto_series.id
    shelf.core.scan()
    assert shelf.core.series_for_video(b_edited).id == edited_series.id
    assert shelf.core.series_for_video(keep2).id == auto_series.id
    assert shelf.core.series_for_video(keep2).video_ids == (auto_other, keep2)


def test_inheriting_a_series_applies_series_settings_without_copying_episode_overrides(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    ep1, ep3 = shelf.add('첫편', look=scene(0, 1)), shelf.add('셋째편', look=scene(0, 2))
    shelf.core.create_series('상속 시리즈', (ep1, discarded, ep3))

    shelf.core.apply_series_segments(ep1, {SegmentKind.OPENING: (5.0, 15.0), SegmentKind.ENDING: (80.0, 95.0)})
    shelf.core.set_segment_auto_skip(ep1, True)
    track_en = AudioTrack(1, 1, language='en', title='English')
    track_ja = AudioTrack(2, 2, language='ja', title='Japanese')
    shelf.core.remember_audio_track(discarded, track_en)
    shelf.core.remember_audio_track(ep1, track_ja)
    shelf.core.set_segment(discarded, SegmentKind.ENDING, 70.0, 88.0)

    shelf.core.add_onscreen_subtitle_region(ep1, TOP, 'ja', series=True)
    for video_id in (ep1, discarded, ep3):
        shelf.core.remove_from_subtitle_queue(video_id, kind=ONSCREEN_SUBTITLE)

    shelf.merge(keep, discarded)

    assert [(seg.kind, seg.start, seg.end, seg.origin) for seg in shelf.core.segments(keep)] == [
        (SegmentKind.OPENING, 5.0, 15.0, SegmentOrigin.SERIES),
        (SegmentKind.ENDING, 80.0, 95.0, SegmentOrigin.SERIES),
    ]
    assert shelf.core.segment_auto_skip(keep) is True
    assert shelf.core.audio_track_chooser(keep)((track_en, track_ja)) == track_ja
    assert [(r.rect, r.language, r.origin) for r in shelf.core.onscreen_subtitle_regions(keep)] == [
        (TOP, 'ja', RegionOrigin.SERIES),
    ]
    assert [entry.video_id for entry in shelf.core.subtitle_queue(kind=ONSCREEN_SUBTITLE)] == [keep]

    assert [(seg.kind, seg.start, seg.end, seg.origin) for seg in shelf.core.segments(discarded)] == [
        (SegmentKind.OPENING, 5.0, 15.0, SegmentOrigin.DIRECT),
        (SegmentKind.ENDING, 70.0, 88.0, SegmentOrigin.DIRECT),
    ]
    assert [(r.rect, r.language, r.origin) for r in shelf.core.onscreen_subtitle_regions(discarded)] == [
        (TOP, 'ja', RegionOrigin.DIRECT),
    ]

    solo_keep = shelf.add('단독원본', look=scene(0, 0, 1))
    solo_discard = shelf.add('단독버림', look=scene(0, 0, 1))
    shelf.core.set_segment(solo_discard, SegmentKind.OPENING, 3.0, 12.0)
    shelf.core.remember_audio_track(solo_discard, track_en)
    shelf.merge(solo_keep, solo_discard)
    assert shelf.core.segments(solo_keep) == ()
    assert shelf.core.audio_track_chooser(solo_keep)((track_en, track_ja)) is None


def test_originals_own_onscreen_regions_segments_and_audio_survive_series_inheritance(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    ep1 = shelf.add('첫편', look=scene(0, 1))
    shelf.core.create_series('상속 시리즈', (ep1, discarded))
    shelf.core.apply_series_segments(ep1, {SegmentKind.OPENING: (5.0, 15.0), SegmentKind.ENDING: (80.0, 95.0)})
    track_ko = AudioTrack(1, 1, language='ko', title='Korean')
    track_ja = AudioTrack(2, 2, language='ja', title='Japanese')
    shelf.core.remember_audio_track(ep1, track_ja)
    shelf.core.add_onscreen_subtitle_region(ep1, TOP, 'ja', series=True)
    for video_id in (ep1, discarded):
        shelf.core.remove_from_subtitle_queue(video_id, kind=ONSCREEN_SUBTITLE)

    shelf.core.set_onscreen_subtitle_regions(keep, [(BAND, 'en')])
    shelf.core.remove_from_subtitle_queue(keep, kind=ONSCREEN_SUBTITLE)
    shelf.core.set_segment(keep, SegmentKind.OPENING, 2.0, 10.0)
    shelf.core.remember_audio_track(keep, track_ko)

    shelf.merge(keep, discarded)

    assert [(r.rect, r.language, r.origin) for r in shelf.core.onscreen_subtitle_regions(keep)] == [
        (BAND, 'en', RegionOrigin.DIRECT),
    ]
    assert [(seg.kind, seg.start, seg.end, seg.origin) for seg in shelf.core.segments(keep)] == [
        (SegmentKind.OPENING, 2.0, 10.0, SegmentOrigin.DIRECT),
        (SegmentKind.ENDING, 80.0, 95.0, SegmentOrigin.SERIES),
    ]
    assert shelf.core.audio_track_chooser(keep)((track_ko, track_ja)) == track_ko

    keep2 = shelf.add('원본2', look=scene(0, 0, 1))
    discard2 = shelf.add('버림2', look=scene(0, 0, 1))
    ep2_1 = shelf.add('시리즈2첫편', look=scene(0, 2))
    shelf.core.create_series('복사 우선 시리즈', (ep2_1, discard2))
    shelf.core.add_onscreen_subtitle_region(ep2_1, TOP, 'ja', series=True)
    for video_id in (ep2_1, discard2):
        shelf.core.remove_from_subtitle_queue(video_id, kind=ONSCREEN_SUBTITLE)
    read_screen(shelf, discard2, (BAND, 'en', ['Copied']))

    shelf.merge(keep2, discard2)
    assert [(r.rect, r.language, r.origin) for r in shelf.core.onscreen_subtitle_regions(keep2)] == [
        (BAND, 'en', RegionOrigin.DIRECT),
    ]


def test_concurrent_series_edit_outside_the_group_is_not_overwritten_by_cleanup_snapshot(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    ep1 = shelf.add('그룹첫편', look=scene(0, 1))
    shelf.core.create_series('그룹 시리즈', (ep1, discarded))

    out_a, out_b, out_c = (shelf.add(name, look=scene(0, index)) for index, name in enumerate(('외부A', '외부B', '외부C'), 2))
    outside = shelf.core.create_series('외부 시리즈', (out_a, out_b))
    shelf.core.apply_series_segments(out_a, {SegmentKind.OPENING: (5.0, 15.0)})
    shelf.core.add_onscreen_subtitle_region(out_a, TOP, 'ja', series=True)
    for video_id in (out_a, out_b):
        shelf.core.remove_from_subtitle_queue(video_id, kind=ONSCREEN_SUBTITLE)

    def edit_outside(_path):
        shelf.core.update_series(outside.id, name=outside.name, video_ids=(out_a, out_c))
        shelf.core.clear_segment(out_b, SegmentKind.OPENING)
        shelf.core.add_onscreen_subtitle_region(out_c, BAND, 'en')
        for region in shelf.core.onscreen_subtitle_regions(out_c):
            shelf.core.delete_onscreen_subtitle_region(region.id)

    request = shelf.request(keep, discarded)
    shelf.trash.after = edit_outside
    result, = shelf.core.clean_near_duplicates(request).discards
    assert result.state == DiscardState.MERGED
    assert shelf.core.segments(out_b) == ()
    assert shelf.core.onscreen_subtitle_regions(out_c) == ()


@pytest.mark.parametrize('change', [
    '시리즈에서 빠짐', '다른 시리즈로 옮김', '시리즈 이름 변경', '자동에서 편집으로 변경',
    '시리즈 자리 변경', '표시 회차 변경', '원본이 시리즈에 들어감', '연기된 앞 영상의 자동 시리즈 변경',
])
def test_series_changes_since_the_preview_have_to_be_confirmed_again(shelf, change):
    keep = shelf.add('원본', places=('elsewhere/원본.mkv',))
    auto_ep1 = shelf.add('자동1화', places=('auto/Show E01.mkv',), look=scene(0, 1))
    b1_auto = shelf.add('자동2화', places=('auto/Show E02.mkv',))
    ep0 = shelf.add('프롤로그', places=('manual/프롤로그.mkv',), look=scene(0, 2))
    ep1 = shelf.add('첫편', places=('manual/첫편.mkv',), look=scene(0, 3))
    b2_edited = shelf.add('둘째편', places=('manual/둘째편.mkv',))
    other_ep = shelf.add('다른시리즈편', places=('other/다른편.mkv',), look=scene(0, 4))
    auto_series = shelf.core.series_for_video(b1_auto)
    edited_series = shelf.core.create_series('편집 시리즈', (ep0, ep1, b2_edited))
    other_series = shelf.core.create_series('다른 시리즈', (other_ep,))
    shelf.core.exclude_video(ep0)

    if change == '연기된 앞 영상의 자동 시리즈 변경':
        request = shelf.request(keep, b1_auto, b2_edited)
        shelf.core.update_series(auto_series.id, name='자동에서 바뀜', video_ids=(auto_ep1, b1_auto))
        assert '다시 확인' in shelf.refused(request)
        return
    if change == '자동에서 편집으로 변경':
        request = shelf.request(keep, b1_auto)
        shelf.core.update_series(auto_series.id, name=auto_series.name, video_ids=(auto_ep1, b1_auto))
        assert '다시 확인' in shelf.refused(request)
        return

    request = shelf.request(keep, b2_edited)
    if change == '시리즈에서 빠짐':
        shelf.core.update_series(edited_series.id, name=edited_series.name, video_ids=(ep1,))
    elif change == '다른 시리즈로 옮김':
        shelf.core.update_series(edited_series.id, name=edited_series.name, video_ids=(ep1,))
        shelf.core.update_series(other_series.id, name=other_series.name, video_ids=(other_ep, b2_edited))
    elif change == '시리즈 이름 변경':
        shelf.core.update_series(edited_series.id, name='바뀐 이름', video_ids=(ep1, b2_edited))
    elif change == '시리즈 자리 변경':
        shelf.core.update_series(edited_series.id, name=edited_series.name, video_ids=(b2_edited, ep1))
    elif change == '표시 회차 변경':
        shelf.core.restore_video(ep0)
    elif change == '원본이 시리즈에 들어감':
        shelf.core.update_series(other_series.id, name=other_series.name, video_ids=(other_ep, keep))
    assert '다시 확인' in shelf.refused(request)


@pytest.mark.parametrize('when, state', [('preparing', DiscardState.STOPPED), ('after', DiscardState.MERGED)])
def test_a_series_change_before_or_after_the_move_is_stopped_or_reported(shelf, when, state):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    ep1 = shelf.add('첫편', look=scene(0, 1))
    created = shelf.core.create_series('원래 시리즈', (ep1, discarded))
    request = shelf.request(keep, discarded)

    setattr(shelf.trash, when, lambda _path: shelf.core.update_series(
        created.id, name='바뀐 시리즈', video_ids=(ep1, discarded)))
    result, = shelf.core.clean_near_duplicates(request).discards
    assert (result.state, result.changes) == (state, (RecordKind.SERIES,))
    if state == DiscardState.STOPPED:
        assert len(shelf.trash) == 0 and shelf.core.series_for_video(keep) is None
        assert shelf.core.series_for_video(discarded).video_ids == (ep1, discarded)
    else:
        assert len(shelf.trash) == 1 and shelf.core.series_for_video(keep).name == '바뀐 시리즈'
        assert shelf.core.series_for_video(keep).video_ids == (ep1, keep)


def test_original_joining_a_series_after_move_keeps_its_new_series_and_reports_change(shelf):
    keep, discarded = shelf.add('원본'), shelf.add('다른 화질')
    ep1, ep2 = shelf.add('첫편', look=scene(0, 1)), shelf.add('다른첫편', look=scene(0, 2))
    source_series = shelf.core.create_series('원래 시리즈', (ep1, discarded))
    target_series = shelf.core.create_series('새 원본 시리즈', (ep2,))
    request = shelf.request(keep, discarded)

    shelf.trash.after = lambda _path: shelf.core.update_series(
        target_series.id, name=target_series.name, video_ids=(ep2, keep))
    result, = shelf.core.clean_near_duplicates(request).discards
    assert (result.state, result.changes, result.records.series) == (DiscardState.MERGED, (RecordKind.SERIES,), None)
    assert shelf.core.series_for_video(keep).id == target_series.id
    shelf.core.restore_video(discarded)
    assert shelf.core.series_for_video(discarded).id == source_series.id


@pytest.mark.parametrize('during', [False, True])
def test_discarded_series_change_is_irrelevant_when_original_already_has_a_series(shelf, during):
    keep, second, third = shelf.add('원본'), shelf.add('둘째'), shelf.add('셋째')
    own_other, other = shelf.add('원본짝', look=scene(0, 1)), shelf.add('버림짝', look=scene(0, 2))
    own_series = shelf.core.create_series('원본 시리즈', (keep, own_other))
    discard_series = shelf.core.create_series('버릴 시리즈', (other, third))
    request = shelf.request(keep, second, third)

    def change():
        shelf.core.update_series(discard_series.id, name='바뀐 버릴 시리즈', video_ids=(third, other))

    if during:
        shelf.trash.after = lambda path: path.name == '둘째.mkv' and change()
    else:
        change()
    result = shelf.core.clean_near_duplicates(request)
    assert [(discard.state, discard.changes) for discard in result.discards] == [(DiscardState.MERGED, ())] * 2
    assert shelf.core.series_for_video(keep).id == own_series.id


def test_two_deferred_videos_in_the_same_auto_series_before_an_edited_series_all_merge(shelf):
    keep = shelf.add('원본', places=('elsewhere/orig.mkv',))
    shelf.add('E01', places=('auto/Show E01.mkv',), look=scene(0, 1))
    b1 = shelf.add('E02', places=('auto/Show E02.mkv',))
    b2 = shelf.add('E03', places=('auto/Show E03.mkv',))
    manual_ep1 = shelf.add('수동1', places=('manual/m1.mkv',), look=scene(0, 2))
    b3 = shelf.add('수동2', places=('manual/m2.mkv',))
    edited = shelf.core.create_series('직접 묶음', (manual_ep1, b3))

    preview = shelf.preview(keep, b1, b2, b3)
    assert preview.records.series is not None and preview.records.series.series_id == edited.id

    result = shelf.core.clean_near_duplicates(NearCleanupRequest(preview.choice, preview.token))
    assert [(discard.state, discard.changes) for discard in result.discards] == [(DiscardState.MERGED, ())] * 3
    assert shelf.core.series_for_video(keep).id == edited.id
    assert shelf.core.series_for_video(keep).video_ids == (manual_ep1, keep)


@pytest.mark.parametrize('when', ['after_first', 'before_second'])
def test_external_exclusion_in_the_same_auto_series_still_stops_later_deferred_video(shelf, when):
    keep = shelf.add('원본', places=('elsewhere/orig.mkv',))
    ep1 = shelf.add('E01', places=('auto/Show E01.mkv',), look=scene(0, 1))
    b1 = shelf.add('E02', places=('auto/Show E02.mkv',))
    b2 = shelf.add('E03', places=('auto/Show E03.mkv',))
    manual_ep1 = shelf.add('수동1', places=('manual/m1.mkv',), look=scene(0, 2))
    b3 = shelf.add('수동2', places=('manual/m2.mkv',))
    edited = shelf.core.create_series('직접 묶음', (manual_ep1, b3))

    request = shelf.request(keep, b1, b2, b3)
    if when == 'after_first':
        shelf.trash.after = lambda path: path.name == 'Show E02.mkv' and shelf.core.exclude_video(ep1)
    else:
        shelf.trash.preparing = lambda path: path.name == 'Show E03.mkv' and shelf.core.exclude_video(ep1)

    first, second, third = shelf.core.clean_near_duplicates(request).discards
    if when == 'after_first':
        assert (first.state, first.changes) == (DiscardState.MERGED, (RecordKind.SERIES,))
    else:
        assert (first.state, first.changes) == (DiscardState.MERGED, ())
    assert (second.state, second.changes) == (DiscardState.STOPPED, (RecordKind.SERIES,))
    assert (third.state, third.changes) == (DiscardState.MERGED, ())
    assert shelf.core.series_for_video(keep).id == edited.id

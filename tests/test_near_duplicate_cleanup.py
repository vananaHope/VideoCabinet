from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading

import pytest

from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.near_duplicate_cleanup import DiscardState, NearCleanupChoice, NearCleanupRequest
from my_video_manager.near_duplicates import DismissalRequest
from my_video_manager.onscreen_subtitles import RegionOrigin, RegionRect
from my_video_manager.subtitle_queue_kind import ONSCREEN_SUBTITLE
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine, TranslationResponse
from my_video_manager.translation_glossary import GlossaryEntry
from my_video_manager.viewing import ViewingSettings
from test_duplicate_cleanup import SRT, Trash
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

    def translate(self, lines, *args, glossary=(), **kwargs):
        self.given_glossary = glossary
        return TranslationResponse(tuple(TranslatedLine(line.id, f'{line.text} 번역') for line in lines), self.glossary)


class ShelfMedia(Media, OnscreenMedia):
    def __init__(self):
        OnscreenMedia.__init__(self)
        Media.__init__(self)

    read, capture = Media.read, Media.capture


class Shelf:
    def __init__(self, folder):
        self.folder, self.media, self.ocr = folder, ShelfMedia(), FakeOcr(('en', 'ja'))
        self.transcriber, self.translator = Transcriber(), Translator()
        self.trash, self.now = Trash(folder / 'trash'), START
        self.core = AppCore(media=self.media, clock=lambda: self.now, database=folder / 'data/library.sqlite3',
                            transcriber=self.transcriber, translator=self.translator, ocr_engine=self.ocr,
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


def transcribe(shelf, video_id, *lines, language='en', translate=True):
    shelf.transcriber.lines, shelf.transcriber.language = lines, language
    shelf.core.request_subtitles(video_id)
    assert shelf.core.process_next_subtitle().state == 'completed'
    if translate:
        assert shelf.core.process_next_translation().state == 'completed'


def transcript(shelf, video_id):
    """(원어 줄, 번역)"""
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
    """regions는 (사각형, 읽을 언어, 글자들)이다. 글자마다 10초 간격으로 2초씩 보인다."""
    for rect, _, texts in regions:
        shelf.media.captions_by_region[rect] = [(index * 10 + 1, index * 10 + 3, text) for index, text in enumerate(texts)]
    shelf.core.set_onscreen_subtitle_regions(video_id, [(rect, language) for rect, language, _ in regions])
    assert shelf.core.process_next_onscreen_subtitle().state == 'completed'
    if translate:
        assert shelf.core.process_next_translation().state == 'completed'


def onscreen(shelf, video_id):
    """영역마다 (사각형, 읽을 언어, [(원문, 번역, 원문 검수, 번역 검수)])"""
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
            shelf.media.error_at = 8
            assert shelf.core.process_next_onscreen_subtitle().state == 'failed'
        elif state == 'removed':
            shelf.core.remove_from_subtitle_queue(keep, kind=ONSCREEN_SUBTITLE)
        shelf.merge(keep, discarded)
    assert onscreen(shelf, keep) == [(NEAR_BAND, 'en', [('Hello', 'Hello 번역', False, False)])]
    assert shelf.core.subtitle_queue(kind=None) == ()
    assert keep not in {item.video_id for item in shelf.core.subtitle_queue_items()}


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

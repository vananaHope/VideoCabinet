from datetime import datetime, timezone

import pytest

from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.search import SearchResult
from my_video_manager.search_preview import SearchPreview
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine


class Media:
    duration = 100

    def read(self, path):
        return MediaInfo(self.duration, 'matroska')

    def capture(self, path, destination, seconds):
        destination.write_bytes(b'thumbnail')


class Transcriber:
    result = TranscriberResult('ko', (TranscriptSegment(12.25, 15, '체중이동을 연습하세요'),
                                      TranscriptSegment(60, 68, '체중 이동은 천천히')), model='large-v3')

    def transcribe(self, path, spoken_language, *, cancellation, progress=None):
        return self.result


class Refiner:
    def translate(self, lines, language, **kwargs):
        return tuple(TranslatedLine(line.id, line.text + ' (다듬음)') for line in lines)


@pytest.fixture
def open_core(tmp_path):
    def create(duration=100):
        media = Media()
        media.duration = duration
        (tmp_path / '야구.mkv').write_bytes(b'video')
        core = AppCore(media=media, clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
                       database=tmp_path / 'data/library.sqlite3', transcriber=Transcriber(), translator=Refiner())
        core.set_minimum_duration(0)
        core.add_file(tmp_path / '야구.mkv')
        video, = core.videos()
        return core, video
    return create


def moment(video, start=None, end=None, source='scene'):
    return SearchResult(video.id, video.title, source, '', start, end=end)


@pytest.mark.parametrize('duration,at,span', [
    (100, 12.25, (11.25, 16.25)),
    (100, 0, (0, 5)),
    (100, 0.4, (0, 5)),
    (100, 97, (95, 100)),
    (100, 100, (95, 100)),
    (5, 3, (0, 5)),
    (3, 2, (0, 3)),
])
def test_a_result_with_a_time_is_previewed_for_five_seconds_around_it_inside_the_video(open_core, duration, at, span):
    core, video = open_core(duration)
    preview = core.search_preview(moment(video, at))
    assert (preview.video_id, preview.start, preview.end) == (video.id, *span)


@pytest.mark.parametrize('duration,stopped,span', [
    (100, None, (0, 5)),
    (100, 40, (40, 45)),
    (3, None, (0, 3)),
])
def test_a_result_without_a_time_is_previewed_from_the_resume_point(open_core, duration, stopped, span):
    core, video = open_core(duration)
    if stopped is not None:
        core.playback.start(video.id, 0)
        core.playback.report(stopped)
        core.playback.end()
        assert core.viewing_status(video.id).resume_point == stopped
    preview = core.search_preview(moment(video, source='title'))
    assert (preview.start, preview.end) == span


@pytest.mark.parametrize('duration,start,end,span', [
    (100, 20, 28, (20, 28)),
    (100, 20, 22, (18.5, 23.5)),
    (100, 0.5, 1.5, (0, 5)),
    (100, 98, 100, (95, 100)),
    (100, 97, 103, (95, 100)),
    (3, 1, 2, (0, 3)),
])
def test_a_subtitle_result_highlights_its_line_and_at_least_five_seconds(open_core, duration, start, end, span):
    core, video = open_core(duration)
    preview = core.search_preview(moment(video, start, end, 'transcript'))
    assert (preview.highlight_start, preview.highlight_end) == span


def test_other_results_highlight_the_previewed_span(open_core):
    core, video = open_core()
    for found in (moment(video, 30), moment(video, 30, source='note'), moment(video, source='title')):
        preview = core.search_preview(found)
        assert (preview.highlight_start, preview.highlight_end) == (preview.start, preview.end)


def subtitled(core, video, *, refined=False):
    core.request_subtitles(video.id)
    assert core.process_next_subtitle().state == 'completed'
    if refined:
        core.request_translation(video.id)
        assert core.process_next_translation().state == 'completed'


def test_preview_uses_the_subtitle_playback_would_use_without_touching_the_playing_choice(open_core):
    core, video = open_core()
    assert core.preview_subtitle(video.id) is None
    subtitled(core, video)
    assert '다듬음' not in core.preview_subtitle(video.id).read_text(encoding='utf-8')
    subtitled(core, video, refined=True)
    assert '다듬음' in core.preview_subtitle(video.id).read_text(encoding='utf-8')

    core.playback.start(video.id, 0)
    core.toggle_subtitle_language()
    assert '다듬음' not in core.preview_subtitle(video.id).read_text(encoding='utf-8')
    assert core.playback_subtitle_language == 'original'


def test_preview_of_a_video_that_was_refined_while_playing_leaves_its_original_subtitle_chosen(open_core):
    core, video = open_core()
    subtitled(core, video)
    core.playback.start(video.id, 0)
    subtitled(core, video, refined=True)
    assert '다듬음' in core.preview_subtitle(video.id).read_text(encoding='utf-8')
    assert core.playback_subtitle_language == 'original'


def spans(core, video):
    return [(highlight.start, highlight.end) for highlight in core.highlights(video.id)]


def point(core, video, at):
    core.playback.start(video.id, at)
    core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
    core.playback.end()


def test_saving_a_highlight_needs_no_playback_and_shows_up_like_any_other(open_core):
    core, video = open_core()
    preview = core.search_preview(moment(video, 20, 22, 'transcript'))
    highlight = core.save_preview_highlight_unless_saved(preview)
    assert (highlight.video_id, highlight.start, highlight.end, highlight.note) == (video.id, 18.5, 23.5, None)
    assert core.highlights(video.id) == core.all_highlights() == (highlight,)
    entry, = core.reel_entries()
    assert entry.highlight == highlight
    assert core.playback.session is None and core.viewings(video.id) == ()
    with core._connect() as db:
        created, = db.execute('SELECT highlight_id, created_at FROM highlight_created_at').fetchall()
    assert tuple(created) == (highlight.id, '2026-01-01T00:00:00+00:00')


def test_saving_a_highlight_leaves_the_open_range_of_the_playing_video_alone(open_core):
    core, video = open_core()
    core.playback.start(video.id, 50)
    core.execute_highlight_command(Command(CommandType.RANGE_HIGHLIGHT))
    core.playback.report(55)
    core.save_preview_highlight_unless_saved(core.search_preview(moment(video, 20)))
    assert core.open_highlight_start == 50
    core.execute_highlight_command(Command(CommandType.RANGE_HIGHLIGHT))
    assert spans(core, video) == [(19, 24), (50, 55)]


SPAN_TO_SAVE = 20, 25


@pytest.mark.parametrize('existing,saved', [
    ((18, 19), False),
    ((22, 60), False),
    ((17.99, 19), True),
    ((10, 22.5), False),
    ((10, 22.49), True),
    ((22.5, 60), False),
    ((22.51, 60), True),
    ((0, 100), False),
    ((25, 30), True),
    ((22, None), False),
    ((22.01, None), True),
])
def test_a_highlight_that_starts_near_or_covers_half_of_the_new_one_blocks_it(open_core, existing, saved):
    core, video = open_core()
    point(core, video, 90)
    start, end = existing
    core.update_highlight(core.highlights(video.id)[0].id, start=start, end=end, note='')
    preview = SearchPreview(video.id, *SPAN_TO_SAVE, *SPAN_TO_SAVE)
    assert (core.save_preview_highlight_unless_saved(preview) is not None) is saved
    assert len(core.highlights(video.id)) == 1 + saved


def test_highlights_of_another_video_do_not_block(open_core, tmp_path):
    core, video = open_core()
    (tmp_path / '다른 영상.mkv').write_bytes(b'other')
    core.add_file(tmp_path / '다른 영상.mkv')
    other = next(found for found in core.videos() if found.id != video.id)
    assert core.save_preview_highlight_unless_saved(core.search_preview(moment(video, 20)))
    assert core.save_preview_highlight_unless_saved(core.search_preview(moment(other, 20)))
    assert core.save_preview_highlight_unless_saved(core.search_preview(moment(other, 20))) is None


def test_undo_removes_only_the_highlight_it_was_offered_for(open_core):
    core, video = open_core()
    first = core.save_preview_highlight_unless_saved(core.search_preview(moment(video, 20)))
    second = core.save_preview_highlight_unless_saved(core.search_preview(moment(video, 60)))
    assert core.delete_highlight_if_unchanged(second)
    assert core.highlights(video.id) == (first,)
    assert not core.delete_highlight_if_unchanged(second)


@pytest.mark.parametrize('change', ['note', 'span', 'tag', 'replaced'])
def test_undo_leaves_a_highlight_that_was_changed_since(open_core, change):
    core, video = open_core()
    saved = core.save_preview_highlight_unless_saved(core.search_preview(moment(video, 20)))
    if change == 'note':
        core.update_highlight(saved.id, start=saved.start, end=saved.end, note='남길 메모')
    elif change == 'span':
        core.update_highlight(saved.id, start=saved.start, end=30, note='')
    elif change == 'tag':
        core.add_highlight_tag(saved.id, '남길 태그')
    else:
        core.delete_highlight(saved.id)
        reused = core.save_preview_highlight_unless_saved(core.search_preview(moment(video, 60)))
        assert reused.id == saved.id
    before = core.highlights(video.id)
    assert not core.delete_highlight_if_unchanged(saved)
    assert core.highlights(video.id) == before

"""검색 미리보기의 구간·자막·하이라이트 규칙과, 미리보기가 재생 기록을 건드리지 않는지 앱 코어에서 검증한다."""
from datetime import datetime, timezone

import pytest

from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.search import SearchResult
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

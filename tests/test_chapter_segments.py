"""파일 장(챕터)에서 오프닝·엔딩 읽기(#446): 고정 ffprobe 출력의 장 파싱·이름 알아보기와, 출처 우선순위
(직접 정함 → 챕터에서 옴 → 시리즈에서 옴)를 AppCore 이음새로 본다. 가짜 미디어가 장을 돌려준다."""
import json
from threading import Event
from datetime import datetime, timezone

import pytest

from legacy_schema import replace_with_frozen
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.media import parse_ffprobe_result
from my_video_manager.segments import SegmentKind, SegmentOrigin, chapter_segments

OPENING, ENDING = SegmentKind.OPENING, SegmentKind.ENDING
DIRECT, CHAPTER, SERIES, ABSENT = (SegmentOrigin.DIRECT, SegmentOrigin.CHAPTER, SegmentOrigin.SERIES,
                                   SegmentOrigin.ABSENT)


def ffprobe(chapters):
    data = {"format": {"format_name": "matroska,webm", "duration": "1400.000"},
            "streams": [{"codec_type": "video", "width": 1920, "height": 1080}]}
    if chapters is not None:
        data["chapters"] = [{"id": index, "start_time": str(start), "end_time": str(end), "tags": {"title": title}}
                            for index, (title, start, end) in enumerate(chapters)]
    return json.dumps(data)


def test_chapters_are_parsed_from_ffprobe_output():
    info = parse_ffprobe_result(ffprobe([("Opening", 0, 90.5), ("Part A", 90.5, 700), ("Bad", "x", 1)]), suffix=".mkv")
    assert info.chapters == (("Opening", 0, 90.5), ("Part A", 90.5, 700))
    assert parse_ffprobe_result(ffprobe([]), suffix=".mkv").chapters == ()
    # 장을 요청하지 않은 출력(해상도만 읽기)은 장을 읽지 않은 정보다.
    assert parse_ffprobe_result(ffprobe(None), suffix=".mkv").chapters is None


@pytest.mark.parametrize("chapters, expected", [
    ([("Opening", 0, 90), ("Part A", 90, 1300), ("Ending", 1300, 1400)], {OPENING: (0, 90), ENDING: (1300, 1400)}),
    ([(" op ", 5, 95), ("ED", 1310, 1390)], {OPENING: (5, 95), ENDING: (1310, 1390)}),
    ([("INTRO", 0, 60), ("End Credits", 1320, 1400)], {OPENING: (0, 60), ENDING: (1320, 1400)}),
    ([("オープニング", 0, 89), ("エンディング", 1311, 1400)], {OPENING: (0, 89), ENDING: (1311, 1400)}),
    ([("오프닝", 0, 80), ("엔딩", 1300, 1400)], {OPENING: (0, 80), ENDING: (1300, 1400)}),
    # 같은 종류가 여럿이면 그 종류는 쓰지 않는다(다른 종류는 쓴다).
    ([("OP", 0, 90), ("Opening", 600, 690), ("ED", 1310, 1400)], {ENDING: (1310, 1400)}),
    # 알 수 없는 이름과 이름의 일부만 같은 장은 알아보지 않는다.
    ([("Chapter 1", 0, 90), ("Opening Scene of Part B", 90, 200), ("Preview", 1350, 1400)], {}),
    ([], {}),
])
def test_known_chapter_names_become_segments_only_when_unique(chapters, expected):
    assert chapter_segments(chapters) == expected


CHAPTERS = {"드라마 01화": (("Opening", 0, 90), ("Main", 90, 1310), ("Ending", 1310, 1400)),
            "드라마 02화": (("Chapter 1", 0, 700), ("Chapter 2", 700, 1400)),
            "드라마 03화": (("OP", 0, 80), ("OP", 600, 680))}


class Media:
    def __init__(self):
        self.reads, self.chapters = [], dict(CHAPTERS)

    def read(self, path):
        self.reads.append(path.stem)
        return MediaInfo(1400, "matroska", chapters=self.chapters.get(path.stem, ()))

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


@pytest.fixture
def chaptered(tmp_path):
    media = Media()
    database = tmp_path / "data/library.sqlite3"

    def open_core():
        return AppCore(media=media, clock=lambda: datetime(2026, 11, 30, tzinfo=timezone.utc), database=database)

    core = open_core()
    folder = tmp_path / "videos"
    folder.mkdir()
    for title in ("드라마 01화", "드라마 02화", "드라마 03화", "따로"):
        (folder / f"{title}.mkv").write_bytes(title.encode())
    core.add_watched_folder(folder)
    core.scan()
    ids = {video.title: video.id for video in core.videos()}
    return core, open_core, media, tuple(ids[f"드라마 0{n}화"] for n in (1, 2, 3)), ids["따로"]


def applied(core, video_id):
    return [(s.kind, s.start, s.end, s.origin) for s in core.segments(video_id)]


def test_recognized_chapters_give_a_skip_button_without_marking(chaptered):
    core, _, _, (first, second, third), _ = chaptered
    assert applied(core, first) == [(OPENING, 0, 90, CHAPTER), (ENDING, 1310, 1400, CHAPTER)]
    assert applied(core, second) == [] and applied(core, third) == []
    core.switch_to(first, start=0)
    core.playback.report(30)
    assert core.segment_skip().kind == OPENING


def test_direct_beats_chapter_and_chapter_beats_series(chaptered):
    core, _, _, (first, second, third), _ = chaptered
    core.apply_series_segments(second, {OPENING: (5, 100), ENDING: None})
    assert applied(core, first)[0] == (OPENING, 0, 90, CHAPTER)
    # 같은 종류가 여럿이라 장을 쓰지 않는 3화와 알 수 없는 이름의 2화는 시리즈 구간을 따른다.
    assert applied(core, third) == [(OPENING, 5, 100, SERIES)]
    assert applied(core, second) == [(OPENING, 5, 100, SERIES)]
    core.set_segment(first, OPENING, 10, 80)
    assert applied(core, first)[0] == (OPENING, 10, 80, DIRECT)
    core.clear_segment(first, OPENING)
    assert applied(core, first)[0] == (OPENING, 0, 90, CHAPTER)
    # 챕터를 쓰는 화는 시리즈 구간 변경의 다른 화 수에 들지 않는다.
    assert core.series_segment_impact(second, {OPENING: (6, 101)}).other_videos == 1
    # 이 화에는 없음은 시리즈 밖에서도 챕터 구간을 막는다.
    core.mark_segment_absent(first, ENDING)
    assert [s.kind for s in core.segments(first)] == [OPENING]


def test_chapter_segment_applied_to_the_whole_series_sets_the_series_segment(chaptered):
    core, _, _, (first, second, third), _ = chaptered
    state = core.segment_states(first)[1]
    assert state.origin is CHAPTER
    core.apply_series_segments(first, {OPENING: None, ENDING: (state.applied.start, state.applied.end)})
    assert applied(core, second) == [(ENDING, 1310, 1400, SERIES)]
    assert applied(core, first)[1] == (ENDING, 1310, 1400, CHAPTER)


def fill_all(core):
    while core.fill_next_resolution(cancellation=Event()).state != "exhausted":
        pass


def test_existing_videos_get_chapters_from_the_background_fill_and_are_not_read_again(chaptered):
    core, open_core, media, (first, _, _), other = chaptered
    replace_with_frozen(core.database, 17)
    upgraded = open_core()
    assert upgraded.segments(first) == ()
    media.reads.clear()
    media.chapters["따로"] = (("Intro", 0, 30),)
    upgraded.scan()
    assert media.reads == []  # 영상 목록 새로 고침은 파일을 다시 읽지 않는다.
    fill_all(upgraded)
    assert sorted(media.reads) == ["드라마 01화", "드라마 02화", "드라마 03화", "따로"]
    assert applied(upgraded, first)[0] == (OPENING, 0, 90, CHAPTER)
    assert applied(upgraded, other) == [(OPENING, 0, 30, CHAPTER)]
    media.reads.clear()
    upgraded.scan()
    fill_all(upgraded)
    assert media.reads == []

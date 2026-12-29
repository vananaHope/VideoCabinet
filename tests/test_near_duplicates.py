from collections import defaultdict
from contextlib import closing
from itertools import combinations, product
import math
import sqlite3
import threading
import tracemalloc

import numpy as np
import pytest

from legacy_schema import replace_with_frozen
from test_library import NOW, Transcriber, open_core, record, records, video_file
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.library import LIBRARY_DB_VERSION, migrate_library
from my_video_manager.media import MediaCodecs
from my_video_manager.near_duplicates import DismissalRequest, find_near_duplicates

PAIRS = 'dismissed_duplicate_pairs'


def table_exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (PAIRS,)).fetchone() is not None


def test_a_v20_library_keeps_its_records_and_gains_the_dismissed_pairs(tmp_path):
    core = open_core(tmp_path / 'data/library.sqlite3')
    core.add_file(video_file(tmp_path / 'videos'))
    video, = core.videos()
    record(core, video.id)
    before = core.videos(), records(core, video.id)
    replace_with_frozen(core.database, 20)
    with closing(sqlite3.connect(core.database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 20 and not table_exists(db)

    migrated = open_core(core.database)
    assert (migrated.videos(), records(migrated, video.id)) == before
    with closing(sqlite3.connect(core.database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == LIBRARY_DB_VERSION == 21 and table_exists(db)
    backup, = migrated.automatic_backups()
    assert migrated.inspect_backup(backup).db_version == 20


def test_a_failed_migration_from_v20_changes_nothing(tmp_path):
    core = open_core(tmp_path / 'data/library.sqlite3')
    core.add_file(video_file(tmp_path / 'videos'))
    videos = core.videos()
    replace_with_frozen(core.database, 20)
    before = core.database.read_bytes()
    with closing(sqlite3.connect(core.database)) as db:
        db.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_CREATE_TABLE and name == PAIRS else sqlite3.SQLITE_OK)
        with pytest.raises(sqlite3.DatabaseError):
            migrate_library(db)
        db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        assert not db.in_transaction and db.execute('PRAGMA user_version').fetchone()[0] == 20
    assert core.database.read_bytes() == before
    assert open_core(core.database).videos() == videos


DIMENSION = 8
FRONT = np.eye(DIMENSION, dtype=np.float32)[0]


def scene(*components):
    vector = np.zeros(DIMENSION, dtype=np.float32)
    vector[:len(components)] = components
    return vector


def toward(score, side=1.0):
    return scene(score, side * math.sqrt(1 - score * score))


EXACTLY_94 = scene(47, 17, 1, 1)
assert np.linalg.norm(EXACTLY_94) == 50 and EXACTLY_94 @ FRONT == 47


class Media:
    def __init__(self):
        self.info, self.frames, self.before_frame = {}, 1, lambda number: None

    def read(self, path):
        return self.info[path]

    def capture(self, path, destination, seconds):
        destination.write_bytes(b'thumbnail')

    def scene_frames(self, path, *, start, interval, size, cancellation, hardware=False):
        for number in range(self.frames):
            self.before_frame(number)
            yield number * interval, bytes(size * size * 3)


class FrontEncoder:
    def prepare_images(self, acceleration):
        return 'cpu'

    def encode_images(self, pixels):
        return FRONT[None]

    def release_images(self):
        pass


class Shelf:
    def __init__(self, folder):
        self.folder, self.media = folder, Media()
        self.core = self.open()
        self.core.set_minimum_duration(0)

    def open(self):
        return AppCore(media=self.media, clock=lambda: NOW, database=self.folder / 'data/library.sqlite3',
                       transcriber=Transcriber(), scene_encoder=FrontEncoder())

    def add(self, name, scenes=FRONT, *, duration=100.0, size=100, pixels=(1920, 1080), copies=1):
        for copy in range(copies):
            path = video_file(self.folder / f'videos{copy}', f'{name}.mkv', name.encode().ljust(size, b'.'))
            self.media.info[path] = MediaInfo(duration, 'matroska', *pixels)
            self.core.add_file(path)
        video = next(video for video in self.core.videos() if video.title == name)
        if scenes is not None:
            store = self.core._scenes.store()
            store.append(video.fingerprint, [0.0], [scenes], 2.0)
            assert store.finish(video.fingerprint, 2.0)
        return video.id

    def groups(self):
        return [sorted(video.title for video in group.videos) for group in self.core.near_duplicates().groups]

    def dismissed(self):
        return [[video.title for video in dismissal.videos] for dismissal in self.core.near_duplicates().dismissals]

    def original(self):
        group, = self.core.near_duplicates().groups
        return next(video.title for video in group.videos if video.video_id == group.suggested)


@pytest.fixture
def shelf(tmp_path):
    shelf = Shelf(tmp_path)
    yield shelf
    shelf.core.close()


@pytest.mark.parametrize('scenes, near', [(FRONT, True), (EXACTLY_94, True), (toward(0.939), False)])
def test_scenes_must_be_at_least_94_percent_alike(shelf, scenes, near):
    shelf.add('a')
    shelf.add('b', scenes)
    assert shelf.groups() == ([['a', 'b']] if near else [])


@pytest.mark.parametrize('longer, shorter, near', [
    (100.0, 97.0, True), (100.0, 96.999999, False),
    (14.9, 14.453, True), (14.9, 14.443, False),
    (1000.0, 995.0, True), (1000.0, 994.999999, False)])
def test_length_may_differ_by_the_smaller_of_5_seconds_and_3_percent(shelf, longer, shorter, near):
    shelf.add('a', duration=longer)
    shelf.add('b', duration=shorter)
    assert shelf.groups() == ([['a', 'b']] if near else [])


def test_only_visible_indexed_videos_of_10_seconds_with_a_file_are_compared(shelf):
    shelf.add('a', duration=10.0)
    shelf.add('b', duration=10.0)
    shelf.add('짧음', duration=9.99)
    shelf.add('색인 안 함', None, duration=10.0)
    excluded, missing = shelf.add('제외', duration=10.0), shelf.add('파일 없음', duration=10.0)
    shelf.core.exclude_video(excluded)
    (shelf.folder / 'videos0/파일 없음.mkv').unlink()
    shelf.core.scan()
    assert next(video for video in shelf.core.videos() if video.id == missing).missing

    found = shelf.core.near_duplicates()
    assert shelf.groups() == [['a', 'b']]
    assert (found.compared, found.unindexed) == (2, 1)

    shelf.core.restore_video(excluded)
    video_file(shelf.folder / 'videos0', '파일 없음.mkv', '파일 없음'.encode().ljust(100, b'.'))
    shelf.core.add_file(shelf.folder / 'videos0/파일 없음.mkv')
    assert shelf.groups() == [['a', 'b', '제외', '파일 없음']]


def test_an_indexing_that_has_not_finished_is_not_compared(shelf):
    shelf.add('a')
    shelf.add('b', None)
    fingerprint = next(video.fingerprint for video in shelf.core.videos() if video.title == 'b')
    store = shelf.core._scenes.store()
    store.append(fingerprint, [0.0], [FRONT], 2.0)
    found = shelf.core.near_duplicates()
    assert (found.groups, found.compared, found.unindexed) == ((), 1, 1)
    store.finish(fingerprint, 2.0)
    assert shelf.groups() == [['a', 'b']]


def test_a_library_without_any_scene_index_does_not_get_one(shelf):
    shelf.add('a', None)
    found = shelf.core.near_duplicates()
    assert (found.groups, found.compared, found.unindexed) == ((), 0, 1)
    assert not (shelf.folder / 'data/scene_index.sqlite').exists()


def test_videos_connected_through_another_form_one_group(shelf):
    shelf.add('a', toward(0.95))
    shelf.add('c', toward(0.95, side=-1.0))
    assert shelf.groups() == []
    shelf.add('b', FRONT)
    assert shelf.groups() == [['a', 'b', 'c']]


def test_groups_tell_what_to_compare(shelf):
    video_id = shelf.add('a', duration=100.0, size=500, pixels=(1280, 720), copies=2)
    shelf.add('b', size=400)
    shelf.core.add_video_tag(video_id, '강의')
    shelf.core.switch_to(video_id)
    shelf.core.playback.report(20)
    shelf.core.execute_highlight_command(shelf.core.command_for_key('Insert'))
    shelf.core.playback.end()
    group, = shelf.core.near_duplicates().groups
    video = next(video for video in group.videos if video.video_id == video_id)
    assert (video.title, video.duration, video.format, video.width, video.height) == ('a', 100.0, 'matroska', 1280, 720)
    assert [location.path for location in video.locations] == [shelf.folder / f'videos{copy}/a.mkv' for copy in (0, 1)]
    assert (video.size, video.bitrate) == (500, 40.0)
    assert (video.tag_count, video.highlight_count, video.has_subtitles, video.has_translation) == (1, 1, False, False)


def test_groups_that_free_more_space_come_first(shelf):
    shelf.add('a', scene(1), size=900)
    shelf.add('b', scene(1), size=300)
    shelf.add('c', scene(0, 1), size=500)
    shelf.add('d', scene(0, 1), size=200, copies=2)
    assert shelf.groups() == [['c', 'd'], ['a', 'b']]


@pytest.mark.parametrize('better, worse', [
    (dict(pixels=(1920, 1080), size=50), dict(pixels=(1280, 720), size=900)),
    (dict(pixels=(640, 360), size=50), dict(pixels=(None, None), size=900)),
    (dict(size=1000, duration=100.0), dict(size=1010, duration=102.9)),
])
def test_resolution_then_bitrate_choose_the_original(shelf, better, worse):
    richer = shelf.add('못한 것', **worse)
    shelf.add('나은 것', **better)
    for name in ('강의', '여행'):
        shelf.core.add_video_tag(richer, name)
    assert shelf.original() == '나은 것'


def test_an_unknown_size_is_the_lowest_bitrate(shelf):
    unknown = shelf.add('모름', size=900)
    shelf.add('앎', size=10)
    shelf.core.add_video_tag(unknown, '강의')
    with closing(sqlite3.connect(shelf.core.database)) as db, db:
        db.execute('UPDATE locations SET size=NULL WHERE video_id=?', (unknown,))
    assert shelf.original() == '앎'


def test_records_then_the_older_video_break_a_tie(shelf):
    first, second = shelf.add('첫째'), shelf.add('둘째')
    assert first < second and shelf.original() == '첫째'
    shelf.core.request_subtitles(second)
    assert shelf.core.process_next_subtitle().state == 'completed'
    assert shelf.original() == '둘째'
    shelf.core.add_video_tag(first, '강의')
    assert shelf.original() == '첫째'
    shelf.core.switch_to(second)
    shelf.core.playback.report(20)
    shelf.core.execute_highlight_command(shelf.core.command_for_key('Insert'))
    shelf.core.playback.end()
    assert shelf.original() == '둘째'


def test_a_cancelled_search_gives_nothing(shelf):
    shelf.add('a'), shelf.add('b')
    assert shelf.core.near_duplicates(cancelled=lambda: True) is None


def library_of(count, dimension=768):
    vectors = np.random.default_rng(610).normal(size=(count, dimension)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    return {f'{number:05}': vector for number, vector in enumerate(vectors)}


def against(pairs):
    dismissed = defaultdict(list)
    for a, b in pairs:
        dismissed[a].append(b)
        dismissed[b].append(a)
    return dismissed


def test_five_thousand_videos_are_compared_in_little_memory_without_missing_a_pair():
    count = 5000
    summaries = library_of(count)
    expected = [(f'{number:05}', f'{count - 1 - number:05}') for number in range(0, count // 2, 7)]
    for first, second in expected:
        summaries[second] = summaries[first]
    durations = dict.fromkeys(summaries, 1400.0)
    tracemalloc.start()
    try:
        groups = find_near_duplicates(durations, summaries, {})
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert sorted(groups) == expected
    assert peak <= 8 * 1024 * 1024


def test_a_large_dismissed_group_is_left_out_in_little_memory():
    summaries = library_of(5000)
    dismissed_group = list(summaries)[:450]
    for name in dismissed_group:
        summaries[name] = summaries[dismissed_group[0]]
    summaries['04999'] = summaries['04000']
    durations, dismissed = dict.fromkeys(summaries, 1400.0), against(combinations(dismissed_group, 2))
    tracemalloc.start()
    try:
        groups = find_near_duplicates(durations, summaries, dismissed)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert groups == (('04000', '04999'),)
    assert peak <= 8 * 1024 * 1024


def test_a_long_dismissal_history_is_read_in_little_memory(shelf):
    shelf.add('a'), shelf.add('b')
    pairs = combinations([f'{number:064}' for number in range(450)], 2)
    with closing(sqlite3.connect(shelf.core.database)) as db, db:
        db.executemany(f'INSERT INTO {PAIRS} (fp_a, fp_b, created_at) VALUES (?, ?, ?)', ((*pair, NOW.isoformat()) for pair in pairs))
    shelf.groups()
    tracemalloc.start()
    try:
        groups = shelf.groups()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert groups == [['a', 'b']]
    assert peak <= 8 * 1024 * 1024


def test_rounding_does_not_drop_a_dense_summary_at_the_boundary():
    generator = np.random.default_rng(94)
    for _ in range(200):
        first, other = generator.normal(size=(2, 768))
        first /= np.linalg.norm(first)
        other -= (other @ first) * first
        other /= np.linalg.norm(other)
        summaries = {'a': first.astype(np.float32),
                     'b': (0.94 * first + math.sqrt(1 - 0.94 ** 2) * other).astype(np.float32)}
        assert find_near_duplicates({'a': 60.0, 'b': 60.0}, summaries, {}) == (('a', 'b'),)


def test_a_dismissed_group_stays_away_until_it_is_restored(shelf):
    ids = shelf.add('a', toward(0.95)), shelf.add('b'), shelf.add('c', toward(0.95, side=-1.0))
    shelf.core.dismiss_near_duplicates(DismissalRequest(ids))
    assert shelf.groups() == [] and shelf.dismissed() == [['a', 'b', 'c']]
    shelf.core.close()
    shelf.core = shelf.open()
    assert shelf.groups() == []
    dismissal, = shelf.core.near_duplicates().dismissals
    shelf.core.restore_near_duplicates(dismissal.dismissed_at)
    assert shelf.groups() == [['a', 'b', 'c']] and shelf.dismissed() == []
    with pytest.raises(ValueError):
        shelf.core.restore_near_duplicates(dismissal.dismissed_at)


def test_dismissing_a_group_also_dismisses_videos_linked_only_through_another(shelf):
    a, middle, c = shelf.add('a', toward(0.95)), shelf.add('b'), shelf.add('c', toward(0.95, side=-1.0))
    fingerprints = {video.id: video.fingerprint for video in shelf.core.videos()}
    shelf.core.dismiss_near_duplicates(DismissalRequest((a, middle, c)))
    with closing(sqlite3.connect(shelf.core.database)) as db:
        pairs = db.execute(f'SELECT fp_a, fp_b, created_at FROM {PAIRS}').fetchall()
    assert len(pairs) == 3 and len({created_at for _, _, created_at in pairs}) == 1
    assert tuple(sorted((fingerprints[a], fingerprints[c]))) in {(first, second) for first, second, _ in pairs}


def test_one_video_can_be_set_apart_from_the_rest(shelf):
    a, b, c = (shelf.add(name) for name in 'abc')
    shelf.core.dismiss_near_duplicates(DismissalRequest((a, b, c), apart=b))
    assert shelf.groups() == [['a', 'c']]
    shelf.core.dismiss_near_duplicates(DismissalRequest((c, a)))
    assert shelf.groups() == [] and shelf.dismissed() == [['a', 'c'], ['a', 'b', 'c']]
    newer, older = shelf.core.near_duplicates().dismissals
    shelf.core.restore_near_duplicates(older.dismissed_at)
    assert shelf.groups() == [['a', 'b', 'c']] and shelf.dismissed() == [['a', 'c']]


def test_only_the_videos_the_user_saw_are_dismissed(shelf):
    a, b = shelf.add('a'), shelf.add('b')
    shelf.add('c')
    shelf.core.dismiss_near_duplicates(DismissalRequest((a, b)))
    assert shelf.groups() == [['a', 'b', 'c']] and shelf.dismissed() == [['a', 'b']]


def test_a_pair_is_dismissed_once_whatever_its_order(shelf):
    a, b, c = (shelf.add(name) for name in 'abc')
    shelf.core.dismiss_near_duplicates(DismissalRequest((b, a)))
    first, = shelf.core.near_duplicates().dismissals
    shelf.core.dismiss_near_duplicates(DismissalRequest((a, b)))
    assert shelf.core.near_duplicates().dismissals == (first,)
    shelf.core.dismiss_near_duplicates(DismissalRequest((a, b, c)))
    assert first in shelf.core.near_duplicates().dismissals
    with closing(sqlite3.connect(shelf.core.database)) as db:
        assert db.execute(f'SELECT COUNT(*) FROM {PAIRS} WHERE fp_a < fp_b').fetchone()[0] == 3
        assert db.execute(f'SELECT COUNT(*) FROM {PAIRS}').fetchone()[0] == 3


def test_invalid_dismissals_save_nothing(shelf):
    a, b = shelf.add('a'), shelf.add('b')
    for ids, apart in (((), None), ((a,), None), ((a, a), None), ((a, b, b), None), ((a, b), 999)):
        with pytest.raises(ValueError):
            DismissalRequest(ids, apart)
    with pytest.raises(ValueError):
        shelf.core.dismiss_near_duplicates(DismissalRequest((a, b, 999)))
    assert shelf.groups() == [['a', 'b']] and shelf.dismissed() == []


def test_dismissed_videos_are_shown_with_their_state(shelf):
    ids = [shelf.add(name) for name in ('남음', '제외함', '파일 없음')]
    shelf.core.dismiss_near_duplicates(DismissalRequest(tuple(ids)))
    shelf.core.exclude_video(ids[1])
    (shelf.folder / 'videos0/파일 없음.mkv').unlink()
    shelf.core.scan()
    dismissal, = shelf.core.near_duplicates().dismissals
    assert [(video.id, video.title, video.excluded, video.missing) for video in dismissal.videos] == [
        (ids[0], '남음', False, False), (ids[1], '제외함', True, False), (ids[2], '파일 없음', False, True)]


def test_dismissals_of_unknown_videos_only_are_not_shown(shelf):
    a = shelf.add('a')
    fingerprint = shelf.core.videos()[0].fingerprint
    with closing(sqlite3.connect(shelf.core.database)) as db, db:
        db.executemany(f'INSERT INTO {PAIRS} VALUES (?, ?, ?)', [
            ('없음 1', '없음 2', '2026-12-01T00:00:00+00:00'),
            (*sorted((fingerprint, '없음 1')), '2026-12-02T00:00:00+00:00')])
    dismissal, = shelf.core.near_duplicates().dismissals
    assert [video.id for video in dismissal.videos] == [a]


def test_dismissing_does_not_wait_for_a_scan(shelf, monkeypatch):
    a, b = shelf.add('a'), shelf.add('b')
    shelf.core.add_watched_folder(shelf.folder / 'videos0')
    video_file(shelf.folder / 'videos0', 'c.mkv', b'c')
    scanning, release = threading.Event(), threading.Event()

    def read(path):
        scanning.set()
        assert release.wait(30)
        return MediaInfo(100.0, 'matroska')
    monkeypatch.setattr(shelf.media, 'read', read)
    scan = threading.Thread(target=shelf.core.scan)
    scan.start()
    try:
        assert scanning.wait(30)
        shelf.core.dismiss_near_duplicates(DismissalRequest((a, b)))
        assert shelf.groups() == []
        dismissal, = shelf.core.near_duplicates().dismissals
        shelf.core.restore_near_duplicates(dismissal.dismissed_at)
        assert shelf.groups() == [['a', 'b']]
    finally:
        release.set()
        scan.join()


def test_dismissed_pairs_are_left_out_across_blocks():
    names = [f'{number:03}' for number in range(600)]
    summaries = {name: vector for name, vector in zip(names, np.eye(600, dtype=np.float32))}
    durations = dict.fromkeys(names, 60.0)
    for first, second in (('000', '599'), ('255', '256'), ('300', '301')):
        summaries[second] = summaries[first]
    assert find_near_duplicates(durations, summaries, against([('000', '599'), ('300', '301'), ('000', '없음')])) == (('255', '256'),)


def test_videos_dismissed_against_every_other_half_split_into_two_groups():
    names = [f'{number:03}' for number in range(600)]
    odd, even = names[1::2], names[::2]
    dismissed = against(product(odd, even))
    groups = find_near_duplicates(dict.fromkeys(names, 60.0), dict.fromkeys(names, FRONT), dismissed)
    assert groups == (tuple(even), tuple(odd))


def test_codecs_are_read_for_every_file_of_a_group(shelf):
    ids = shelf.add('a', copies=2), shelf.add('b')
    shelf.add('다른 그룹')
    shelf.media.read_codecs = lambda path, *, cancellation: MediaCodecs('h264' if path.stem == 'a' else 'hevc', ())
    readings = list(shelf.core.read_duplicate_codecs(*ids, cancellation=threading.Event()))
    assert [(reading.video_id, reading.path.parent.name, reading.codecs.video) for reading in readings] == [
        (ids[0], 'videos0', 'h264'), (ids[0], 'videos1', 'h264'), (ids[1], 'videos0', 'hevc')]

"""공개 AppCore 조건 조합, 폴더 복사본, 날짜·정렬과 설정 복원."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import sqlite3

import pytest

from my_video_manager.library import LIBRARY_DB_VERSION
from my_video_manager.core import AppCore, Command, CommandType
from my_video_manager.library_views import (FILTER_DEFAULTS, FOLDER_PANEL_WIDTH, default_options, filter_chips, folder_trail,
                                            nearest_folder, normalize_options)
from test_library_details import Media, Transcriber, Translator


@pytest.fixture
def library(tmp_path):
    now = [datetime(2026, 10, 15, 12, tzinfo=timezone.utc)]
    core = AppCore(media=Media(), clock=lambda: now[0], database=tmp_path / 'data/library.sqlite3',
                   transcriber=Transcriber(), translator=Translator())
    for i, name in enumerate(('Alpha', 'beta', '한글')):
        now[0] -= timedelta(days=i * 10)
        path = tmp_path / f'{name}.mp4'
        path.write_bytes(name.encode())
        core.add_file(path)
    now[0] = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
    # 시계를 옮겨 가며 영상을 더하는 테스트가 쓴다.
    core.now = now
    return core


def ids(core, **changes):
    return core.library_view_ids({**default_options(), **changes})


def test_state_filters_use_shared_viewing_summary_including_glances_and_favorites(library):
    core = library
    a, b, c = core.videos()
    for vid, ends in ((a.id, [4, 4, 4]), (b.id, [40, 1]), (c.id, [95, 40, 40, 2])):
        for end in ends:
            core.playback.start(vid, 0)
            core.playback.report(end)
            core.playback.end()
    assert ids(core, viewing='unwatched') == [a.id]
    assert ids(core, viewing='abandoned') == [b.id]
    assert ids(core, viewing='finished') == [c.id]
    assert ids(core, viewing='favorite') == [c.id]
    # 틀어보기 3회인 a는 즐겨 보는 영상이 아니므로 필터에도 나오지 않는다.
    assert a.id not in ids(core, viewing='favorite')
    assert ids(core, sort='count', descending=True) == [c.id, b.id, a.id]
    assert ids(core, viewed_preset='today') == [a.id, b.id, c.id]
    assert core.library_snapshot().statuses[b.id].resume_point == 1


def test_presence_multi_tag_title_and_missing_combine(library):
    core = library
    a, b, c = core.videos()
    t1 = core.add_video_tag(a.id, '공통')
    t2 = core.add_video_tag(a.id, '특별')
    core.add_video_tag(b.id, '공통')
    assert ids(core, tags=[t1.id, t2.id], query=' ALPHA ') == [a.id]
    assert ids(core, tags=[t1.id, t2.id], query='beta') == []
    core.request_subtitles(a.id, 'en')
    core.process_next_subtitle()
    assert ids(core, original='yes', translated='no') == [a.id]
    core.process_next_translation()
    core.playback.start(a.id, 0)
    core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
    core.playback.end()
    a.locations[0].path.with_suffix('.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nhello\n', encoding='utf-8')
    core.scan()
    assert ids(core, original='yes', translated='yes', external=True, highlights=True, tags=[t1.id, t2.id]) == [a.id]
    assert ids(core, original='no') == [b.id, c.id]
    a.locations[0].path.unlink()
    core.scan()
    assert ids(core, missing=True, translated='yes', highlights=True) == [a.id]
    assert ids(core, external=True) == []
    core.exclude_video(a.id)
    assert ids(core, missing=True) == []


def test_folder_counts_descendants_copies_direct_and_missing_without_disk_io(library, tmp_path, monkeypatch):
    core = library
    a, b, c = core.videos()
    root = tmp_path / 'root'
    nested = root / '긴 이름' / 'deep'
    nested.mkdir(parents=True)
    copy = nested / a.locations[0].path.name
    copy.write_bytes(a.locations[0].path.read_bytes())
    core.add_file(copy)
    other = root / 'other.mp4'
    other.write_bytes(b.locations[0].path.read_bytes())
    core.add_file(other)
    core.add_watched_folder(root)
    core.add_watched_folder(nested)
    c.locations[0].path.unlink()
    core.scan()
    monkeypatch.setattr(Path, 'stat', lambda *_args, **_kwargs: pytest.fail('폴더 보기에서 디스크 접근'))
    index = core.library_view_index()
    node = next(n for n in index.folders if n['path'] == str(root))
    assert node['count'] == 2
    assert core.library_view_ids({**default_options(), 'folder': node['id'], 'include_subfolders': True}, index=index) == [a.id, b.id]
    # "하위 폴더 포함"이 꺼져 있으면 폴더에 바로 든 영상만 보이고, 하위 폴더는 폴더 카드로 나온다.
    shown, cards = core.library_view({**default_options(), 'folder': node['id']}, index=index)
    assert shown == [b.id]
    assert [(card['name'], card['count'], card['folders']) for card in cards] == [('긴 이름', 1, 1)]
    assert len([n for n in index.folders if n['path'] == str(nested)]) == 2
    assert index.members['direct'] == {a.id, b.id}
    assert index.members['missing'] == {c.id}
    assert ids(core, folder='missing') == [c.id]


def test_closed_folder_panel_keeps_selected_folder_applied_across_restart(library):
    # 패널 여닫기는 자리만 바꾼다. 닫아도 고른 폴더의 영상만 보이고(#194의 "닫으면 영상 전체"를 뒤집음), 다시 켜도 그대로다.
    core = library
    a, b, c = core.videos()
    c.locations[0].path.unlink()
    core.scan()
    core.save_library_view_options({**default_options(), 'folders_open': True, 'folder': 'missing'})
    closed = core.save_library_view_options({**core.library_view_options(), 'folders_open': False})
    assert closed['folder'] == 'missing'
    assert core.library_view_ids(closed) == [c.id]
    reopened = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=core.database)
    assert reopened.library_view_options() == closed
    assert reopened.library_view_ids(reopened.library_view_options()) == [c.id]
    assert reopened.library_view_ids({**reopened.library_view_options(), 'folder': ''}) == [a.id, b.id, c.id]


def test_saved_options_from_before_the_panel_split_are_read_in_the_new_shape(library):
    # v1.2.0까지의 저장값(mode·collapsed_folders). 옛 백업을 복원하면 다시 들어오므로 읽을 때마다 바꿔 읽고, 다른 조건은 잃지 않는다.
    core = library
    a, b, c = core.videos()
    c.locations[0].path.unlink()
    core.scan()
    old = {key: value for key, value in default_options().items() if key not in ('folders_open', 'toggled_folders', 'folder_panel_width')}
    old.update(folder='missing', sort='duration', card_size='large', collapsed_folders=['root|child'])
    # 패널이 닫혀 있었으면 영상 전체가 보였다. 고른 폴더를 비워 업데이트 뒤에도 같은 영상이 보인다.
    core.settings.set('library.view', {**old, 'mode': 'all'})
    closed = core.library_view_options()
    assert (closed['folders_open'], closed['folder'], closed['sort'], closed['card_size']) == (False, '', 'duration', 'large')
    assert closed['toggled_folders'] == [] and closed['folder_panel_width'] == FOLDER_PANEL_WIDTH['default']
    assert len(core.library_view_ids(closed)) == 3
    # 패널이 열려 있었으면 고른 폴더가 적용돼 있었다.
    core.settings.set('library.view', {**old, 'mode': 'folders'})
    opened = core.library_view_options()
    assert (opened['folders_open'], opened['folder']) == (True, 'missing')
    assert core.library_view_ids(opened) == [c.id]
    # 저장된 값은 그대로 두고, 다음에 저장할 때 새 모양으로 바뀐다.
    assert 'mode' in core.settings.get('library.view', {})
    core.save_library_view_options(opened)
    assert core.settings.get('library.view', {}) == opened


def test_folder_tree_orders_numbers_as_numbers_and_keeps_direct_and_missing_last(library, tmp_path):
    core = library
    a, b, c = core.videos()
    root = tmp_path / '영상'
    for index, name in enumerate(('10화', '2화', 'Extra', '1화')):
        (root / name).mkdir(parents=True)
        (root / name / f'{name}.mp4').write_bytes(f'episode-{index}'.encode())
    core.add_watched_folder(root)
    c.locations[0].path.unlink()
    core.scan()
    folders = core.library_view_index().folders
    # Windows에서는 감시 폴더 이름에 드라이브가 붙는다.
    watched = f'영상 ({root.drive})' if root.drive else '영상'
    assert [(n['name'], n['kind']) for n in folders if n['depth'] == 0] == [(watched, 'folder'), ('직접 추가', 'direct'), ('파일 없음', 'missing')]
    assert [n['name'] for n in folders if n['depth'] == 1] == ['1화', '2화', '10화', 'Extra']


def test_watched_folders_with_the_same_name_show_their_whole_location(library, tmp_path):
    core = library
    first, second = tmp_path / 'one' / '영상', tmp_path / 'two' / '영상'
    for index, root in enumerate((first, second)):
        root.mkdir(parents=True)
        (root / 'clip.mp4').write_bytes(f'same-name-{index}'.encode())
        core.add_watched_folder(root)
    core.scan()
    names = [n['name'] for n in core.library_view_index().folders if n['kind'] == 'folder' and n['depth'] == 0]
    assert names == [str(first), str(second)]


def test_watched_folder_names_carry_the_drive(monkeypatch):
    from pathlib import PureWindowsPath
    from my_video_manager import library_views
    monkeypatch.setattr(library_views, 'PurePath', PureWindowsPath)
    roots = [dict(name=PureWindowsPath(path).name or path, path=path) for path in
             ('D:\\영상', 'E:\\강의', 'F:\\', '\\\\nas\\share\\영상', 'D:\\보관\\강의', 'E:\\보관\\강의')]
    library_views.name_watched_folders(roots)
    assert [root['name'] for root in roots] == ['영상 (D:)', 'E:\\강의', 'F:\\', '영상 (\\\\nas\\share)', '강의 (D:)', 'E:\\보관\\강의']


def test_folder_trail_before_the_index_matches_the_tree(library, tmp_path):
    # 첫 화면은 인덱스를 만들기 전이라 폴더 ID와 감시 폴더 목록만으로 폴더 위치 줄을 그린다. 그 이름·ID가 나중에 오는 트리와 같아야 글자가 바뀌어 보이지 않는다.
    core = library
    root = tmp_path / '영상'
    (root / '애니' / '2024').mkdir(parents=True)
    (root / '애니' / '2024' / 'clip.mp4').write_bytes(b'trail')
    core.add_watched_folder(root)
    core.scan()
    folders = {node['id']: node for node in core.library_view_index().folders}
    deep = f'{root}|{root / "애니" / "2024"}'
    trail = folder_trail(deep, core.watched_folders())
    assert [node['id'] for node in trail] == [f'{root}|{root}', f'{root}|{root / "애니"}', deep]
    assert [(node['name'], node['path'], node['parent'], node['depth']) for node in trail] == [
        (folders[node['id']]['name'], folders[node['id']]['path'], folders[node['id']]['parent'], folders[node['id']]['depth']) for node in trail]
    assert [node['name'] for node in folder_trail('direct', core.watched_folders())] == ['직접 추가']
    assert [node['name'] for node in folder_trail('missing', ())] == ['파일 없음']
    # 영상 전체, 감시 폴더가 아니게 된 위치, 모양이 틀린 ID는 길이 없다.
    assert folder_trail('', core.watched_folders()) == []
    assert folder_trail(deep, ()) == []
    assert folder_trail(f'{root}|{tmp_path / "other"}', core.watched_folders()) == []
    assert folder_trail('nonsense', core.watched_folders()) == []


def test_missing_folder_falls_back_to_nearest_remaining_parent(tmp_path):
    root = tmp_path / 'root'
    known = {f'{root}|{root}', f'{root}|{root / "a"}', 'direct'}
    assert nearest_folder(f'{root}|{root / "a" / "b" / "c"}', known) == f'{root}|{root / "a"}'
    assert nearest_folder(f'{root}|{root / "x"}', known) == f'{root}|{root}'
    # 감시 폴더 자체가 사라지거나 위치로 만든 폴더가 아니면 영상 전체로 간다.
    assert nearest_folder(f'{root}|{root}', set()) == ''
    assert nearest_folder('missing', known) == ''


def test_folder_panel_width_accepts_whole_numbers_and_stays_in_range():
    assert normalize_options({'folder_panel_width': 12})['folder_panel_width'] == 12.0
    assert normalize_options({'folder_panel_width': 3})['folder_panel_width'] == FOLDER_PANEL_WIDTH['min']
    assert normalize_options({'folder_panel_width': 999.5})['folder_panel_width'] == FOLDER_PANEL_WIDTH['max']
    for invalid in (True, '13', None, float('nan'), float('inf')):
        with pytest.raises(ValueError):
            normalize_options({'folder_panel_width': invalid})
    assert normalize_options({'toggled_folders': ['b', 'a', 'a']})['toggled_folders'] == ['a', 'b']
    with pytest.raises(ValueError):
        normalize_options({'toggled_folders': [1]})


def test_date_presets_inclusive_custom_and_order(library):
    core = library
    a, b, c = core.videos()
    assert ids(core, added_preset='today') == [a.id]
    assert ids(core, added_preset='7') == [a.id]
    assert ids(core, added_preset='30') == [a.id, b.id]
    day = b.registered_at.astimezone().date().isoformat()
    assert ids(core, added_preset='custom', added_from=day, added_to=day) == [b.id]
    assert ids(core, sort='added') == [c.id, b.id, a.id]
    assert ids(core, sort='added', descending=True) == [a.id, b.id, c.id]
    assert ids(core, viewed_preset='7') == []
    core.playback.start(b.id, 0)
    core.playback.end()
    assert ids(core, sort='viewed') == [b.id, a.id, c.id]
    assert ids(core, sort='viewed', descending=True) == [b.id, a.id, c.id]


def test_cached_filter_changes_do_not_query_database_or_details(library, monkeypatch):
    core = library
    index = core.library_view_index()
    monkeypatch.setattr(core, '_connect', lambda: pytest.fail('조건 변경마다 DB 조회'))
    monkeypatch.setattr(core, 'library_details', lambda *_: pytest.fail('목록에서 상세 조회'))
    assert len(core.library_view_ids(default_options(), index=index)) == 3
    assert len(core.library_view_ids({**default_options(), 'query': 'alpha'}, index=index)) == 1


def test_options_persist_and_invalid_options_preserve_saved_settings(library):
    core = library
    options = {**default_options(), 'folders_open': True, 'folder': 'direct', 'viewing': 'unwatched',
               'tags': [1, 2], 'sort': 'duration', 'descending': True, 'card_size': 'large'}
    core.save_library_view_options(options)
    reopened = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=core.database)
    assert reopened.library_view_options() == options
    for invalid in ({'sort': 'unknown'}, {'descending': 1}, {'tags': [True]}, {'added_from': 'bad-date'},
                    {'modified_to': 'bad-date'},
                    {'added_preset': 'custom', 'added_from': '2026-02-02', 'added_to': '2026-01-01'},
                    {'modified_preset': 'custom', 'modified_from': '2026-02-02', 'modified_to': '2026-01-01'}):
        with pytest.raises(ValueError):
            core.save_library_view_options({**options, **invalid})
        assert core.library_view_options() == options
    with sqlite3.connect(core.database) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == LIBRARY_DB_VERSION


def test_date_chips_and_reset_follow_python_defaults():
    options = {**default_options(), 'added_preset': 'custom'}
    assert filter_chips(options, {}) == []
    options['added_from'] = '2026-01-01'
    chip, = filter_chips(options, {})
    assert chip['label'] == '추가일' and chip['range'] == {'start': '2026-01-01', 'end': None}
    assert chip['reset']['added_preset'] == chip['reset']['added_from'] == ''
    assert not FILTER_DEFAULTS.keys() & {'folders_open', 'folder', 'toggled_folders', 'folder_panel_width'}
    options = {**default_options(), 'external': True, 'tags': [1, 2]}
    chips = filter_chips(options, {1: 'one', 2: 'two'})
    assert chips[0]['reset']['external'] is False
    assert chips[1]['reset']['tags'] == [2]


def set_mtime(path, nanoseconds):
    os.utime(path, ns=(nanoseconds, nanoseconds))


def local_noon_ns(day):
    return int(datetime(day.year, day.month, day.day, 12).timestamp()) * 1_000_000_000


@pytest.fixture
def dated_library(tmp_path):
    now = [datetime(2026, 10, 15, 12, tzinfo=timezone.utc)]
    core = AppCore(media=Media(), clock=lambda: now[0], database=tmp_path / 'data/library.sqlite3',
                   transcriber=Transcriber(), translator=Translator())
    today = now[0].astimezone().date()
    offsets = {'오늘': 0, '닷새': 5, '스무아흐레': 29, '서른': 30, '없음': 3}
    paths = {}
    for title, offset in offsets.items():
        path = tmp_path / f'{title}.mp4'
        path.write_bytes(title.encode())
        core.add_file(path)
        set_mtime(path, local_noon_ns(today - timedelta(days=offset)))
        paths[title] = path
    paths['없음'].unlink()
    core.scan()
    return core, today


def test_modified_date_presets_custom_range_and_missing(dated_library):
    core, today = dated_library
    videos = {video.title: video.id for video in core.videos()}
    day = lambda offset: (today - timedelta(days=offset)).isoformat()

    assert set(ids(core, modified_preset='today')) == {videos['오늘']}
    assert set(ids(core, modified_preset='7')) == {videos['오늘'], videos['닷새']}
    # 30일 프리셋은 29일 전까지 포함하고 30일 전은 뺀다.
    assert set(ids(core, modified_preset='30')) == {
        videos['오늘'], videos['닷새'], videos['스무아흐레']}
    assert videos['없음'] not in ids(core, modified_preset='30')

    assert set(ids(core, modified_preset='custom', modified_from=day(5), modified_to=day(5))) == {videos['닷새']}
    assert set(ids(core, modified_preset='custom', modified_from=day(0), modified_to=day(0))) == {videos['오늘']}
    assert set(ids(core, modified_preset='custom', modified_from=day(30))) == {
        videos['오늘'], videos['닷새'], videos['스무아흐레'], videos['서른']}
    assert set(ids(core, modified_preset='custom', modified_to=day(5))) == {
        videos['닷새'], videos['스무아흐레'], videos['서른']}


def test_modified_date_sort_keeps_missing_last_both_ways(dated_library):
    core, _ = dated_library
    videos = {video.title: video.id for video in core.videos()}
    ascending = ids(core, sort='modified')
    descending = ids(core, sort='modified', descending=True)
    assert ascending == [videos['서른'], videos['스무아흐레'], videos['닷새'], videos['오늘'], videos['없음']]
    assert descending == [videos['오늘'], videos['닷새'], videos['스무아흐레'], videos['서른'], videos['없음']]


def test_modified_date_ignores_out_of_range_mtime_in_views(tmp_path):
    now = [datetime(2026, 10, 15, 12, tzinfo=timezone.utc)]
    core = AppCore(media=Media(), clock=lambda: now[0], database=tmp_path / 'data/library.sqlite3',
                   transcriber=Transcriber(), translator=Translator())
    today = now[0].astimezone().date()
    stamps = {'보통': local_noon_ns(today), '옛날': -86400 * 1_000_000_000}
    for title, stamp in stamps.items():
        path = tmp_path / f'{title}.mp4'
        path.write_bytes(title.encode())
        core.add_file(path)
        set_mtime(path, stamp)
    core.scan()
    videos = {video.title: video.id for video in core.videos()}

    # 범위 밖 값이 있어도 기본 보기와 정렬·거르기가 실패하지 않는다.
    assert set(ids(core)) == set(videos.values())
    assert ids(core, sort='modified') == [videos['보통'], videos['옛날']]
    assert ids(core, sort='modified', descending=True) == [videos['보통'], videos['옛날']]
    assert ids(core, modified_preset='today') == [videos['보통']]
    # 범위 밖 값은 없는 날짜로 다뤄 조건에서 빠진다.
    assert ids(core, modified_preset='custom', modified_from='1970-01-01', modified_to='1970-01-01') == []
    assert ids(core, modified_preset='custom', modified_to='1970-01-02') == []


def test_modified_date_filter_compares_local_dates_not_utc(dated_library, tmp_path):
    core, today = dated_library
    target = today - timedelta(days=7)
    # 로컬 날짜와 UTC 날짜가 갈리는 자정 근처 시각을 고른다. 시간대에 따라 00:30이나
    # 23:30 중 하나가 UTC에서는 다른 날짜가 된다.
    for hour, minute in ((0, 30), (23, 30)):
        seconds = int(datetime(target.year, target.month, target.day, hour, minute).timestamp())
        utc_day = datetime.fromtimestamp(seconds, timezone.utc).date()
        if utc_day != target:
            break
    else:
        pytest.skip('로컬 시간대가 UTC와 같아 로컬 날짜와 UTC 날짜가 갈리지 않는다.')

    path = tmp_path / '자정.mp4'
    path.write_bytes(b'night')
    core.add_file(path)
    set_mtime(path, seconds * 1_000_000_000)
    core.scan()
    video = next(video for video in core.videos() if video.title == '자정')

    assert ids(core, modified_preset='custom', modified_from=target.isoformat(),
               modified_to=target.isoformat()) == [video.id]
    # UTC 날짜로 거르면 이 영상이 나오므로, 위 결과가 로컬 날짜 기준임을 알 수 있다.
    assert ids(core, modified_preset='custom', modified_from=utc_day.isoformat(),
               modified_to=utc_day.isoformat()) == []


def test_modified_date_chip_resets_condition_and_is_in_filter_defaults(dated_library):
    core, _ = dated_library
    options = {**default_options(), 'modified_preset': '7'}
    chip, = filter_chips(options, {})
    assert chip['key'] == 'modified_preset'
    assert chip['label'] == '수정한 날짜: 최근 7일' and chip['range'] is None
    assert core.library_view_ids(chip['reset']) == core.library_view_ids(default_options())
    assert FILTER_DEFAULTS['modified_preset'] == FILTER_DEFAULTS['modified_from'] == FILTER_DEFAULTS['modified_to'] == ''

    custom = {**default_options(), 'modified_preset': 'custom', 'modified_from': '2026-10-01'}
    chip, = filter_chips(custom, {})
    assert chip['label'] == '수정한 날짜' and chip['range'] == {'start': '2026-10-01', 'end': None}
    assert chip['reset']['modified_preset'] == chip['reset']['modified_from'] == ''


@pytest.fixture
def tree(library, tmp_path):
    """감시 폴더 root 아래: top.mp4, 시즌/s1.mp4, 시즌/특전/extra.mp4, 빈 줄기/잎/leaf.mp4. 반환은 (core, 경로→폴더 ID, 이름→영상 ID).

    extra만 사흘 뒤에 추가해, 가장 깊은 폴더의 영상이 가장 최근에 추가한 영상이다."""
    core = library
    root = tmp_path / 'root'
    files = {'top': root / 'top.mp4', 's1': root / '시즌' / 's1.mp4', 'leaf': root / '빈 줄기' / '잎' / 'leaf.mp4',
             'extra': root / '시즌' / '특전' / 'extra.mp4'}
    root.mkdir()
    core.add_watched_folder(root)
    for name, path in files.items():
        if name == 'extra':
            core.scan()
            core.now[0] += timedelta(days=3)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    core.scan()
    index = core.library_view_index()
    folders = {Path(node['path']).relative_to(root).as_posix(): node['id'] for node in index.folders if node['kind'] == 'folder'}
    videos = {video.locations[0].path.stem: video.id for video in core.videos() if video.locations[0].path.stem in files}
    return core, folders, videos


def view(core, **changes):
    shown, cards = core.library_view({**default_options(), **changes})
    return shown, [(card['name'], card['count'], card['folders']) for card in cards]


def test_folder_shows_only_its_own_videos_with_subfolders_as_cards_in_panel_order(tree):
    core, folders, videos = tree
    # 하위 폴더는 폴더 패널과 같은 순서의 폴더 카드로, 영상은 그 폴더에 바로 든 것만. 수는 하위 폴더까지 합친 것이다.
    assert view(core, folder=folders['.']) == ([videos['top']], [('빈 줄기', 1, 1), ('시즌', 2, 1)])
    assert view(core, folder=folders['시즌']) == ([videos['s1']], [('특전', 1, 0)])
    # 영상이 바로 든 게 없는 폴더는 폴더 카드만 보인다.
    assert view(core, folder=folders['빈 줄기']) == ([], [('잎', 1, 0)])
    assert view(core, folder=folders['시즌/특전']) == ([videos['extra']], [])


def test_include_subfolders_and_query_replace_folder_cards_with_descendant_videos(tree):
    core, folders, videos = tree
    everything = sorted(videos[name] for name in ('s1', 'extra'))
    shown, cards = view(core, folder=folders['시즌'], include_subfolders=True)
    assert (sorted(shown), cards) == (everything, [])
    # 검색어가 있으면 "하위 폴더 포함"이 꺼져 있어도 하위 폴더의 영상까지 찾고 폴더 카드는 없다. 공백뿐인 검색어는 검색어가 아니다.
    assert view(core, folder=folders['.'], query='extra') == ([videos['extra']], [])
    assert view(core, folder=folders['.'], query='  ') == ([videos['top']], [('빈 줄기', 1, 1), ('시즌', 2, 1)])


def test_filters_keep_folder_cards_and_count_only_matching_videos(tree):
    core, folders, videos = tree
    tag = core.add_video_tag(videos['extra'], '고름')
    # 필터는 폴더 카드를 둔 채 거른다. 맞는 영상이 하위 어디에도 없는 폴더는 카드가 없고, 수는 맞는 영상만 센다.
    assert view(core, folder=folders['.'], tags=[tag.id]) == ([], [('시즌', 1, 1)])
    assert view(core, folder=folders['시즌'], tags=[tag.id]) == ([], [('특전', 1, 0)])
    core.add_video_tag(videos['top'], '고름')
    assert view(core, folder=folders['.'], tags=[tag.id]) == ([videos['top']], [('시즌', 1, 1)])


def test_all_videos_and_groups_have_no_folder_cards(tree):
    core, folders, videos = tree
    # 영상 전체에는 감시 폴더 카드가 없고(모든 영상이 그대로), 직접 추가·파일 없음은 하위 폴더가 없는 묶음이다.
    shown, cards = view(core)
    assert (len(shown), cards) == (len(core.videos()), [])
    shown, cards = view(core, folder='direct')
    assert (len(shown), cards) == (3, [])
    # 파일 없음도 든 영상 전부가 바로 든 영상이다. 감시 폴더 아래에 있던 영상이어도 폴더 카드로 나뉘지 않는다.
    (Path(next(n['path'] for n in core.library_view_index().folders if n['id'] == folders['시즌'])) / 's1.mp4').unlink()
    core.scan()
    assert view(core, folder='missing') == ([videos['s1']], [])


def test_folder_card_shows_latest_added_date_of_everything_inside(tree):
    core, folders, videos = tree
    cards = core.library_view({**default_options(), 'folder': folders['.']})[1]
    added = {video.id: video.registered_at.astimezone().date() for video in core.videos()}
    # 시즌에 바로 든 s1보다 그 하위 폴더(특전)의 extra가 사흘 뒤에 추가됐다. 카드는 하위 폴더까지 본 가장 최근 날이다.
    assert added[videos['extra']] == added[videos['s1']] + timedelta(days=3)
    assert next(card for card in cards if card['name'] == '시즌')['added'] == added[videos['extra']].isoformat()
    assert next(card for card in cards if card['name'] == '빈 줄기')['added'] == added[videos['leaf']].isoformat()
    # 필터가 걸려 맞는 영상이 s1뿐이어도 날짜는 폴더에 든 영상 전체에서 본다(폴더의 사실이지 결과의 사실이 아니다).
    core.add_video_tag(videos['s1'], '고름')
    tagged = core.library_view({**default_options(), 'folder': folders['.'], 'tags': [core.tags()[0].id]})[1]
    assert [(card['name'], card['count'], card['added']) for card in tagged] == [('시즌', 1, added[videos['extra']].isoformat())]
    assert all(card['id'] == folders[name] and Path(card['path']).name == name for card, name in zip(cards, ('빈 줄기', '시즌')))


def test_folder_scope_covers_descendants_whatever_include_subfolders_says(tree):
    core, folders, videos = tree
    tag = core.add_video_tag(videos['extra'], '고름')
    by_title = [videos[name] for name in ('extra', 'leaf', 's1', 'top')]
    for include in (False, True):
        options = {**default_options(), 'folder': folders['.'], 'include_subfolders': include}
        # 묶음에는 순서가 없으므로 지금 정렬로 줄 세워 넘긴다(다음·이전 영상이 이 순서를 따른다).
        assert core.library_folder_scope(options) == by_title
        assert core.library_folder_scope({**options, 'descending': True}) == by_title[::-1]
        assert core.library_folder_scope({**options, 'tags': [tag.id]}) == [videos['extra']]


def test_video_in_two_folders_is_directly_in_each(tree, tmp_path):
    core, folders, videos = tree
    # 같은 영상의 복사본이 두 폴더에 있으면 두 폴더 모두에 바로 든 영상이다.
    copy = tmp_path / 'root' / '시즌' / '특전' / 'top-copy.mp4'
    copy.write_bytes(b'top')
    core.scan()
    assert videos['top'] in core.library_view({**default_options(), 'folder': folders['.']})[0]
    assert videos['top'] in core.library_view({**default_options(), 'folder': folders['시즌/특전']})[0]
    assert videos['top'] not in core.library_view({**default_options(), 'folder': folders['시즌']})[0]
    assert view(core, folder=folders['.'])[1] == [('빈 줄기', 1, 1), ('시즌', 3, 1)]


def test_include_subfolders_is_saved_and_is_not_a_filter(library):
    core = library
    assert default_options()['include_subfolders'] is False and 'include_subfolders' not in FILTER_DEFAULTS
    saved = core.save_library_view_options({**default_options(), 'include_subfolders': True})
    assert saved['include_subfolders'] is True and core.library_view_options()['include_subfolders'] is True
    assert filter_chips(saved, {}) == []
    with pytest.raises(ValueError):
        normalize_options({**default_options(), 'include_subfolders': 'yes'})


def test_folder_card_counts_only_subfolders_holding_matching_videos(tree):
    core, folders, videos = tree
    tag = core.add_video_tag(videos['s1'], '고름')
    # 시즌 아래의 특전에는 맞는 영상이 없다. 들어가도 폴더 카드가 없으므로 시즌 카드는 하위 폴더를 0개로 적는다.
    assert view(core, folder=folders['.'], tags=[tag.id]) == ([], [('시즌', 1, 0)])
    assert view(core, folder=folders['시즌'], tags=[tag.id]) == ([videos['s1']], [])


def test_holding_folders_are_the_folders_a_video_sits_directly_in(tree, tmp_path):
    core, folders, videos = tree

    def holding(video_id):
        return [node['id'] for node in core.library_view_index().holding_folders(video_id)]

    # 하위 폴더까지 합친 묶음(시즌)이 아니라 바로 든 폴더(특전)만이다.
    assert holding(videos['extra']) == [folders['시즌/특전']]
    assert holding(videos['top']) == [folders['.']]
    # 복사본이 다른 폴더에도 있으면 폴더 패널 순서로 둘 다 나온다.
    (tmp_path / 'root' / '시즌' / '특전' / 'top-copy.mp4').write_bytes(b'top')
    core.scan()
    assert holding(videos['top']) == [folders['.'], folders['시즌/특전']]
    # 감시 폴더 밖에서 직접 추가한 영상은 직접 추가, 위치가 없어진 영상은 파일 없음이다.
    direct = next(video.id for video in core.videos() if video.id not in videos.values())
    assert holding(direct) == ['direct']
    (tmp_path / 'root' / '시즌' / 's1.mp4').unlink()
    core.scan()
    assert holding(videos['s1']) == ['missing']


def test_holding_folders_gives_one_folder_when_watched_folders_overlap(tree, tmp_path):
    core, folders, videos = tree
    # 감시 폴더 안의 폴더를 또 감시하면 같은 위치가 트리에 두 번 있다. 가장 안쪽 감시 폴더의 것 하나만 준다.
    core.add_watched_folder(tmp_path / 'root' / '시즌')
    index = core.library_view_index()
    holding = index.holding_folders(videos['extra'])
    assert [node['path'] for node in holding] == [str(tmp_path / 'root' / '시즌' / '특전')]
    assert holding[0]['depth'] == min(node['depth'] for node in index.folders if node['path'] == holding[0]['path'])
    assert sum(node['path'] == holding[0]['path'] for node in index.folders) == 2


@pytest.fixture
def shows(library, tmp_path):
    """감시 폴더 root 아래 드라마/{1화, 2화, 10화}, 드라마/특별편/{특별 1, 특별 2}, 영화/{영화 1}. 영상 길이는 100초다.

    파일 이름에는 번호가 없어 시리즈로 묶이지 않는다. 반환은 (core, 경로→폴더 ID, 제목→영상 ID)이고 감시 폴더의 경로는 '.'이다."""
    core = library
    root = tmp_path / 'root'
    files = {'드라마/a': '1화', '드라마/b': '2화', '드라마/c': '10화', '드라마/특별편/d': '특별 1', '드라마/특별편/e': '특별 2', '영화/f': '영화 1'}
    for place, title in files.items():
        path = root / f'{place}.mp4'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(title.encode())
    core.add_watched_folder(root)
    core.scan()
    videos = {}
    for video in core.videos():
        path = video.locations[0].path
        if path.is_relative_to(root):
            title = files[path.relative_to(root).with_suffix('').as_posix()]
            core.rename_video(video.id, title)
            videos[title] = video.id
    assert not core.series()
    folders = {Path(node['path']).relative_to(root).as_posix(): node['id'] for node in core.library_view_index().folders if node['kind'] == 'folder'}
    return core, folders, videos


def watch(core, video_id, end):
    """1분 뒤에 그 영상을 처음부터 end초까지 본다. 길이가 100초라 5 미만은 틀어보기, 90 이상은 다 본 시청이다."""
    core.now[0] += timedelta(minutes=1)
    core.playback.start(video_id, 0)
    core.playback.report(end)
    core.playback.end()


def resumes(core, **changes):
    """폴더 ID → (종류, 영상 ID, 이어볼 위치)."""
    return {resume['folder']: (resume['kind'], resume['video'], resume['resume_point'])
            for resume in core.library_folder_resumes({**default_options(), **changes})}


def test_folder_resume_continues_the_latest_abandoned_video_and_ignores_glances(shows):
    core, folders, videos = shows
    assert resumes(core) == {}
    watch(core, videos['1화'], 40)
    watch(core, videos['특별 1'], 30)
    # 틀어보기는 최근 시청으로 치지 않는다. 1화를 더 늦게 틀어봤어도 가장 최근에 본 영상은 특별 1이다.
    watch(core, videos['1화'], 2)
    # 틀어보기만 있는 영상은 대상이 아니다.
    watch(core, videos['영화 1'], 3)
    special = ('resume', videos['특별 1'], 30)
    assert resumes(core) == {folders['.']: special, folders['드라마']: special, folders['드라마/특별편']: special}
    # 대상이 있는 폴더만 폴더 패널 순서로 담고, 보다 만 영상은 이어볼 위치와 그 %를 함께 준다.
    assert core.library_folder_resumes(default_options()) == [
        dict(folder=folders[name], kind='resume', video=videos['특별 1'], title='특별 1', resume_point=30, stopped_percent=30)
        for name in ('.', '드라마', '드라마/특별편')]
    # 범위는 그 폴더와 하위 폴더다. 드라마에서 더 늦게 본 영상이 있어도 특별편의 대상은 그대로다.
    watch(core, videos['2화'], 50)
    second = ('resume', videos['2화'], 50)
    assert resumes(core) == {folders['.']: second, folders['드라마']: second, folders['드라마/특별편']: special}


def test_folder_next_is_the_next_unfinished_title_in_natural_order(shows):
    core, folders, videos = shows
    watch(core, videos['1화'], 95)
    watch(core, videos['2화'], 95)
    # 가장 최근에 본 영상이 다 본 영상이면 그 영상이 바로 든 폴더에서 제목 자연 정렬로 다음 영상이다(2화 < 10화).
    following = ('next', videos['10화'], None)
    assert resumes(core) == {folders['.']: following, folders['드라마']: following}
    assert core.library_folder_resumes(default_options())[1] == dict(
        folder=folders['드라마'], kind='next', video=videos['10화'], title='10화', resume_point=None, stopped_percent=None)
    # 뒤에 놓인 영상이 보다 만 영상이어도 아직 다 안 본 영상이라 다음 화다.
    watch(core, videos['10화'], 40)
    watch(core, videos['2화'], 95)
    assert resumes(core)[folders['드라마']] == following
    # 이미 다 본 영상은 건너뛴다. 1화 뒤의 2화·10화를 다 봤으면 그 폴더는 끝까지 본 것이다.
    watch(core, videos['10화'], 95)
    watch(core, videos['1화'], 95)
    assert resumes(core)[folders['드라마']] == ('next', videos['특별 1'], None)


def test_folder_next_moves_on_to_the_following_subfolder_when_the_folder_is_finished(shows):
    core, folders, videos = shows
    for title in ('1화', '2화', '10화'):
        watch(core, videos[title], 95)
    # 드라마에 바로 든 영상을 다 봤으면 폴더 패널 순서로 다음 폴더(특별편)의 첫 안 본 영상이다. 특별편 자체에는 본 영상이 없다.
    special = ('next', videos['특별 1'], None)
    assert resumes(core) == {folders['.']: special, folders['드라마']: special}
    watch(core, videos['특별 1'], 95)
    second = ('next', videos['특별 2'], None)
    assert resumes(core) == {folders['.']: second, folders['드라마']: second, folders['드라마/특별편']: second}
    # 다음 폴더는 그 폴더 카드의 범위 안에서만 찾는다. 드라마 범위는 끝났고, 감시 폴더 범위에는 영화가 남았다.
    watch(core, videos['특별 2'], 95)
    assert resumes(core) == {folders['.']: ('next', videos['영화 1'], None)}
    watch(core, videos['영화 1'], 95)
    assert resumes(core) == {}


def test_folder_next_prefers_the_next_episode_of_the_series(shows):
    core, folders, videos = shows
    # 시리즈 순서가 제목 순서와 다르다: 10화 → 1화 → 2화.
    core.create_series('드라마', (videos['10화'], videos['1화'], videos['2화']))
    watch(core, videos['10화'], 95)
    assert resumes(core)[folders['드라마']] == ('next', videos['1화'], None)
    # 시리즈의 다음 볼 화가 그 폴더 범위 밖이면 폴더의 순서로 찾는다.
    core.create_series('섞임', (videos['특별 1'], videos['영화 1']))
    watch(core, videos['특별 1'], 95)
    assert resumes(core) == {folders['.']: ('next', videos['영화 1'], None), folders['드라마']: ('next', videos['특별 2'], None),
                             folders['드라마/특별편']: ('next', videos['특별 2'], None)}


def test_folder_resume_scope_follows_filters_and_leaves_out_missing_and_excluded(shows, tmp_path):
    core, folders, videos = shows
    drama = folders['드라마']
    tag = core.add_video_tag(videos['1화'], '보는 중')
    core.add_video_tag(videos['10화'], '보는 중')
    watch(core, videos['1화'], 40)
    watch(core, videos['2화'], 30)
    assert resumes(core)[drama] == ('resume', videos['2화'], 30)
    # 필터에 맞는 영상만 범위다. 고른 폴더와 "하위 폴더 포함"은 폴더마다의 범위를 바꾸지 않는다.
    assert resumes(core, tags=[tag.id]) == {folders['.']: ('resume', videos['1화'], 40), drama: ('resume', videos['1화'], 40)}
    assert resumes(core, folder=folders['영화'], include_subfolders=True)[drama] == ('resume', videos['2화'], 30)
    assert resumes(core, query='10화') == resumes(core, missing=True) == {}
    # 다음 화도 필터 범위 안에서 찾는다. 1화 다음의 2화가 필터에 맞지 않으면 10화다.
    watch(core, videos['1화'], 95)
    assert resumes(core)[drama] == ('next', videos['2화'], None)
    assert resumes(core, tags=[tag.id])[drama] == ('next', videos['10화'], None)
    # 제외한 영상과 파일 없음 영상은 범위 밖이다.
    core.exclude_video(videos['2화'])
    assert resumes(core)[drama] == ('next', videos['10화'], None)
    (tmp_path / 'root' / '드라마' / 'c.mp4').unlink()
    core.scan()
    assert resumes(core)[drama] == ('next', videos['특별 1'], None)
    (tmp_path / 'root' / '드라마' / 'a.mp4').unlink()
    core.scan()
    assert resumes(core) == {}


def test_only_folders_made_from_locations_have_a_folder_resume(shows):
    core, folders, videos = shows
    # 감시 폴더 밖에서 직접 추가한 영상을 보다 말아도 직접 추가 묶음에는 대상이 없다.
    direct = next(video.id for video in core.videos() if video.id not in videos.values())
    watch(core, direct, 40)
    assert 'direct' in core.library_view_index().members and resumes(core) == {}
    watch(core, videos['영화 1'], 40)
    assert set(resumes(core)) == {folders['.'], folders['영화']}

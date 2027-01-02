from contextlib import closing
from datetime import datetime, timezone
import importlib.util
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import sys
import tempfile

import numpy as np
import pytest

from my_video_manager import library_views
from my_video_manager.core import AppCore, MediaInfo

SCRIPT_PATH = Path(__file__).resolve().parents[1] / 'scripts' / 'check_web_similar_videos.py'


def _load_script_module():
    spec = importlib.util.spec_from_file_location('check_web_similar_videos', SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _windows_nodes(paths, monkeypatch):
    monkeypatch.setattr(library_views, 'PurePath', PureWindowsPath)
    roots = [
        {
            'id': f'{path}|{path}',
            'parent': '',
            'name': PureWindowsPath(path).name or path,
            'path': path,
            'count': 1,
            'depth': 0,
            'kind': 'folder',
        }
        for path in paths
    ]
    library_views.name_watched_folders(roots)
    return roots


class _Media:
    def read(self, path):
        return MediaInfo(120, 'matroska')

    def capture(self, path, destination, seconds):
        destination.write_bytes(b'thumbnail')


def test_watched_folder_id_matches_windows_drive_display_name(monkeypatch):
    module = _load_script_module()
    root = PureWindowsPath(r'C:\temp\mvm-535\영상')
    folders = _windows_nodes([str(root)], monkeypatch)
    assert folders[0]['name'] == '영상 (C:)'
    assert module.watched_folder_id(folders, root) == f'{root}|{root}'


def test_watched_folder_id_matches_colliding_names_using_full_path(monkeypatch):
    module = _load_script_module()
    first = PureWindowsPath(r'C:\one\영상')
    second = PureWindowsPath(r'C:\two\영상')
    folders = _windows_nodes([str(first), str(second)], monkeypatch)
    assert [node['name'] for node in folders] == [str(first), str(second)]
    assert module.watched_folder_id(folders, first) == f'{first}|{first}'
    assert module.watched_folder_id(folders, second) == f'{second}|{second}'


def test_watched_folder_id_matches_unc_and_linux_paths(monkeypatch):
    module = _load_script_module()
    unc = PureWindowsPath(r'\\nas\share\영상')
    unc_folders = _windows_nodes([str(unc)], monkeypatch)
    assert unc_folders[0]['name'] == r'영상 (\\nas\share)'
    assert module.watched_folder_id(unc_folders, unc) == f'{unc}|{unc}'

    linux = PurePosixPath('/tmp/mvm-535/영상')
    linux_folders = [
        {
            'id': f'{linux}|{linux}',
            'parent': '',
            'name': '영상',
            'path': str(linux),
            'count': 1,
            'depth': 0,
            'kind': 'folder',
        }
    ]
    assert module.watched_folder_id(linux_folders, linux) == f'{linux}|{linux}'


def test_watched_folder_id_excludes_direct_and_missing_group_nodes(monkeypatch):
    module = _load_script_module()
    watched = PureWindowsPath(r'C:\library\직접 추가')
    group_nodes = [
        {'id': 'direct', 'parent': '', 'name': '직접 추가', 'path': '직접 추가', 'count': 1, 'depth': 0, 'kind': 'direct'},
        {'id': 'missing', 'parent': '', 'name': '파일 없음', 'path': '파일 없음', 'count': 1, 'depth': 0, 'kind': 'missing'},
    ]
    folder_nodes = _windows_nodes([str(watched)], monkeypatch)
    folders = [*group_nodes, *folder_nodes]
    assert module.watched_folder_id(folders, watched) == f'{watched}|{watched}'
    with pytest.raises(StopIteration):
        module.watched_folder_id(group_nodes, PurePosixPath('직접 추가'))
    with pytest.raises(StopIteration):
        module.watched_folder_id(group_nodes, PurePosixPath('파일 없음'))


def test_watched_folder_id_matches_real_library_view_index(tmp_path):
    module = _load_script_module()
    core = AppCore(media=_Media(), clock=lambda: datetime.now(timezone.utc), database=tmp_path / 'library.sqlite3')
    try:
        root = tmp_path / '영상'
        root.mkdir()
        clip = root / '1.mp4'
        clip.write_bytes(b'video-1')
        core.add_watched_folder(root)
        core.scan()
        index = core.library_view_index()
        assert module.watched_folder_id(index.folders, root) == f'{root}|{root}'
    finally:
        core.close()


def test_restore_synthetic_locations_writes_native_paths(tmp_path):
    module = _load_script_module()
    core = AppCore(media=_Media(), clock=lambda: datetime.now(timezone.utc), database=tmp_path / 'library.sqlite3')
    try:
        root = tmp_path / '영상'
        root.mkdir()
        with closing(sqlite3.connect(core.database)) as db, db:
            for index in range(1, 9):
                db.execute(
                    '''INSERT INTO videos(fingerprint,title,duration,format,thumbnail,registered_at,width,height,resolution_checked)
                       VALUES (?,?,?,?,?,?,?,?,1)''',
                    (f'fp-{index}', f'영상 {index}', 60, 'mp4', '', '2026-08-01T12:00:00+00:00', 1920, 1080),
                )
        module.restore_synthetic_locations(core.database, root)
        with closing(sqlite3.connect(core.database)) as db:
            rows = db.execute('SELECT video_id, path FROM locations ORDER BY video_id').fetchall()
        expected = [(video_id, str(root / f'{video_id}.mp4')) for video_id in (1, 2, 3, 4, 5, 6, 8)]
        assert rows == expected
    finally:
        core.close()


def test_cleanup_resources_closes_sqlite_and_removes_temp_dir():
    module = _load_script_module()
    temporary = tempfile.TemporaryDirectory(prefix='mvm-535-cleanup-')
    directory = Path(temporary.name)
    core = AppCore(media=_Media(), clock=lambda: datetime.now(timezone.utc), database=directory / 'library.sqlite3')
    root = directory / '영상'
    root.mkdir()
    core.add_watched_folder(root)
    store = core._scenes.store()
    store.append('fp-1', [0.0], [np.ones(16, dtype=np.float32)], 2.0)
    assert store.finish('fp-1', 2.0)

    class _Tray:
        def quit(self):
            pass

    class _Window:
        worker = None
        tray = _Tray()

        def wait_for_database_workers(self):
            pass

        def deleteLater(self):
            pass

    class _App:
        def sendPostedEvents(self, receiver, event_type):
            pass

        def processEvents(self):
            pass

    try:
        module.cleanup_resources(
            window=_Window(),
            app=_App(),
            core=core,
            temporary=temporary,
            wait=lambda predicate, seconds=30: predicate(),
        )
        assert not directory.exists()
    finally:
        if directory.exists():
            core.close()
            temporary.cleanup()


def test_cleanup_resources_closes_core_before_temp_cleanup_and_handles_quit_error():
    module = _load_script_module()

    def run_case(*, fail_quit):
        events = []

        class _Tray:
            def quit(self):
                events.append('tray.quit')
                if fail_quit:
                    raise RuntimeError('quit failed')

        class _Window:
            worker = None
            tray = _Tray()

            def wait_for_database_workers(self):
                events.append('wait_for_database_workers')

            def deleteLater(self):
                events.append('deleteLater')

        class _App:
            def sendPostedEvents(self, receiver, event_type):
                events.append('sendPostedEvents')

            def processEvents(self):
                events.append('processEvents')

        class _Core:
            closed = False

            def close(self):
                self.closed = True
                events.append('core.close')

        core = _Core()

        class _Temporary:
            cleaned = False

            def cleanup(self):
                if not core.closed:
                    raise PermissionError('library.sqlite3 is still open')
                self.cleaned = True
                events.append('temporary.cleanup')

        temporary = _Temporary()
        if fail_quit:
            with pytest.raises(RuntimeError, match='quit failed'):
                module.cleanup_resources(
                    window=_Window(),
                    app=_App(),
                    core=core,
                    temporary=temporary,
                    wait=lambda predicate, seconds=30: predicate(),
                )
        else:
            module.cleanup_resources(
                window=_Window(),
                app=_App(),
                core=core,
                temporary=temporary,
                wait=lambda predicate, seconds=30: predicate(),
            )
        return events, core.closed, temporary.cleaned

    events, closed, cleaned = run_case(fail_quit=False)
    assert closed and cleaned
    assert events.index('wait_for_database_workers') < events.index('core.close') < events.index('temporary.cleanup')

    fail_events, fail_closed, fail_cleaned = run_case(fail_quit=True)
    assert fail_closed and fail_cleaned
    assert fail_events.index('core.close') < fail_events.index('temporary.cleanup')


def test_watched_folder_id_handles_windows_case_and_separator_differences(monkeypatch):
    module = _load_script_module()
    canonical = PureWindowsPath(r'C:\MixedTemp\mvm-535\영상')
    folders = _windows_nodes([str(canonical)], monkeypatch)
    assert module.watched_folder_id(folders, PureWindowsPath('c:/mixedTEMP/mvm-535/영상')) == f'{canonical}|{canonical}'

    posix_canonical = PurePosixPath('/tmp/MixedTemp/영상')
    posix_folders = [
        {
            'id': f'{posix_canonical}|{posix_canonical}',
            'parent': '',
            'name': '영상',
            'path': str(posix_canonical),
            'count': 1,
            'depth': 0,
            'kind': 'folder',
        }
    ]
    with pytest.raises(StopIteration):
        module.watched_folder_id(posix_folders, PurePosixPath('/tmp/mixedTEMP/영상'))


def test_prepare_watched_folder_and_index_handle_non_canonical_path(tmp_path):
    module = _load_script_module()
    real_dir = tmp_path / 'MixedTemp'
    real_dir.mkdir()
    if sys.platform == 'win32':
        non_canonical = tmp_path / 'mixedTEMP'
    else:
        non_canonical = tmp_path / 'mixed-link'
        non_canonical.symlink_to(real_dir)

    core = AppCore(media=_Media(), clock=lambda: datetime.now(timezone.utc), database=tmp_path / 'library.sqlite3')
    try:
        root = module.prepare_watched_folder(core, non_canonical)
        expected_root = core.watched_folders()[0].path
        assert root == expected_root
        assert str(root) == str(expected_root)
        with closing(sqlite3.connect(core.database)) as db, db:
            db.execute(
                '''INSERT INTO videos(fingerprint,title,duration,format,thumbnail,registered_at,width,height,resolution_checked)
                   VALUES (?,?,?,?,?,?,?,?,1)''',
                ('fp-1', '영상 1', 60, 'mp4', '', '2026-08-01T12:00:00+00:00', 1920, 1080),
            )
        module.restore_synthetic_locations(core.database, root)
        index = core.library_view_index()
        assert module.watched_folder_id(index.folders, root) == f'{expected_root}|{expected_root}'
        if sys.platform == 'win32':
            assert module.watched_folder_id(index.folders, non_canonical / '영상') == f'{expected_root}|{expected_root}'
    finally:
        core.close()


def test_finalize_run_cleans_sqlite_temp_dir_when_metrics_write_fails(tmp_path):
    module = _load_script_module()
    temporary = tempfile.TemporaryDirectory(prefix='mvm-535-finalize-')
    directory = Path(temporary.name)
    core = AppCore(media=_Media(), clock=lambda: datetime.now(timezone.utc), database=directory / 'library.sqlite3')
    root = directory / '영상'
    root.mkdir()
    core.add_watched_folder(root)
    store = core._scenes.store()
    store.append('fp-1', [0.0], [np.ones(16, dtype=np.float32)], 2.0)
    assert store.finish('fp-1', 2.0)

    output = tmp_path / 'out'
    (output / 'metrics.json').mkdir(parents=True)

    class _Tray:
        def quit(self):
            pass

    class _Window:
        worker = None
        tray = _Tray()

        def wait_for_database_workers(self):
            pass

        def deleteLater(self):
            pass

    class _App:
        def sendPostedEvents(self, receiver, event_type):
            pass

        def processEvents(self):
            pass

    try:
        with pytest.raises(OSError):
            module.finalize_run(
                output=output,
                metrics={'result': 'passed', 'checks': []},
                window=_Window(),
                app=_App(),
                core=core,
                temporary=temporary,
                wait=lambda predicate, seconds=30: predicate(),
            )
        assert not directory.exists()
    finally:
        if directory.exists():
            core.close()
            temporary.cleanup()

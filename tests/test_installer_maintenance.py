import ctypes
import importlib
from pathlib import Path
import os
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

import pytest

from test_patch_installer import bundle, inno_compiler, snapshot, write_test_icon  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / 'installer/my-video-manager.iss'
PROBE = ROOT / 'tests/fixtures/installer_maintenance_probe.iss'
DATA_FOLDER = '.my-video-manager'
VERSION = '0.4.2'
UNINSTALL_KEYS = r'Software\Microsoft\Windows\CurrentVersion\Uninstall'
TEST_APP_ID_PREFIX = 'VideoCabinet-MaintenanceTest-'


def run_tree(arguments, timeout=60):
    process = subprocess.Popen([str(argument) for argument in arguments])
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(process.pid)], capture_output=True)
        process.wait(timeout=30)
        raise


def build_probe(directory, *defines):
    profile = directory / 'profile'
    result = subprocess.run([inno_compiler(), '/Q', f'/DProbeOutput={directory}',
                             f'/DMaintenanceTestProfile={profile}', *defines, str(PROBE)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr

    def run(cases, *switches):
        case_file, result_file = directory / 'cases.txt', directory / 'results.txt'
        case_file.write_text(''.join('\t'.join(map(str, case)) + '\n' for case in cases), encoding='utf-8-sig')
        result_file.unlink(missing_ok=True)
        run_tree([directory / 'maintenance-probe.exe', '/VERYSILENT', f'/Cases={case_file}',
                  f'/Results={result_file}', *switches])
        results = result_file.read_text(encoding='utf-8-sig').splitlines()
        assert len(results) == len(cases), results
        return results

    run.profile = profile
    return run


@pytest.fixture(scope='module')
def probe(tmp_path_factory):
    return build_probe(tmp_path_factory.mktemp('maintenance-probe'))


@pytest.fixture
def profile(probe):
    shutil.rmtree(probe.profile, ignore_errors=True)
    probe.profile.mkdir()
    yield probe.profile
    shutil.rmtree(probe.profile, ignore_errors=True)


VERSION_ORDERS = [
    ('1.10.0', '1.2.0', 'newer'),
    ('1.3.0', '1.3.0', 'same'),
    ('1.2.0', '1.3.0', 'older'),
    ('2.0.0', '10.0.0', 'older'),
    ('1.3', '1.3.0', 'same'),
    ('1.3.0', '1.3.0.0', 'same'),
    ('1', '1.0.0.0', 'same'),
    ('1.3.0.1', '1.3', 'newer'),
    ('1.3', '1.3.0.1', 'older'),
    ('1.65535.0', '1.65535', 'same'),
    ('1.3.0', '1.3.0-rc1', 'incomparable'),
    ('1.3.0-rc1', '1.3.0', 'incomparable'),
    ('1.3.0', '', 'incomparable'),
    ('', '1.3.0', 'incomparable'),
    ('', '', 'incomparable'),
    ('1.3.0', '1..0', 'incomparable'),
    ('1.3.0', '1.3.', 'incomparable'),
    ('1.3.0', '.1.3', 'incomparable'),
    ('1.3.0', '1.3.0.0.0', 'incomparable'),
    ('1.3.0', '1.65536.0', 'incomparable'),
    ('1.3.0', '1.99999999999999999999.0', 'incomparable'),
    ('99999999999999999999', '1.3.0', 'incomparable'),
    ('1.3.0', ' 1.3.0', 'incomparable'),
    ('1.3.0', 'v1.3.0', 'incomparable'),
    ('1.3.0', '+1.3.0', 'incomparable'),
    ('1.3.0', '-1.3.0', 'incomparable'),
    ('1.3.0', '$1.3.0', 'incomparable'),
    ('1.3.0', '１.3.0', 'incomparable'),
]


def test_versions_compare_by_numeric_segments(probe):
    results = probe([('version', left, right) for left, right, _ in VERSION_ORDERS])
    assert list(zip(VERSION_ORDERS, results)) == [(case, case[2]) for case in VERSION_ORDERS]


def offer(setup='1.3.0', installed='1.3.0', patch=0, unattended=0, record_found=1):
    return 'offer', patch, unattended, record_found, setup, installed


MAINTENANCE_OFFERS = [
    (offer(), 'yes'),
    (offer(setup='1.2.0'), 'yes'),
    (offer(setup='1.2.0', installed='1.10.0'), 'yes'),
    (offer(setup='1.3'), 'yes'),
    (offer(setup='1.10.0', installed='1.2.0'), 'no'),
    (offer(patch=1), 'no'),
    (offer(unattended=1), 'no'),
    (offer(record_found=0), 'no'),
    (offer(installed=''), 'no'),
    (offer(installed='1.3.0-rc1'), 'no'),
    (offer(installed='99999999999999999999.0.0'), 'no'),
]


def test_maintenance_choice_needs_interactive_full_installer_and_not_older_record(probe):
    results = probe([case for case, _ in MAINTENANCE_OFFERS])
    assert list(zip(MAINTENANCE_OFFERS, results)) == [(row, row[1]) for row in MAINTENANCE_OFFERS]


@pytest.mark.parametrize('switches, silent, expected', [
    ((), 0, 'no'),
    ((), 1, 'yes'),
    (('/SUPPRESSMSGBOXES',), 0, 'yes'),
    (('/suppressmsgboxes',), 0, 'yes'),
    (('/NORESTART', '/SuppressMsgBoxes'), 0, 'yes'),
    (('/SUPPRESSMSGBOXESX',), 0, 'no'),
    (('SUPPRESSMSGBOXES',), 0, 'no'),
])
def test_unattended_means_silent_or_suppressed_message_boxes(probe, switches, silent, expected):
    assert probe([('unattended', silent)], *switches) == [expected]


USER_DATA_FOLDERS = [
    (r'C:\Users\tester', r'C:\Users\tester\.my-video-manager'),
    (r'C:\Users\tester' + '\\', r'C:\Users\tester\.my-video-manager'),
    (r'd:\profiles\한글 이름', r'd:\profiles\한글 이름\.my-video-manager'),
    ('', 'unsafe'),
    ('C:', 'unsafe'),
    ('C:\\', 'unsafe'),
    ('C:\\\\', 'unsafe'),
    (r'C:\Users\tester\..', 'unsafe'),
    (r'C:\Users\..\tester', 'unsafe'),
    (r'C:\Users\.\tester', 'unsafe'),
    (r'C:\Users\tester.', 'unsafe'),
    ('C:/Users/tester', 'unsafe'),
    (r'C:Users\tester', 'unsafe'),
    (r'Users\tester', 'unsafe'),
    (r'\Users\tester', 'unsafe'),
    (r'\\server\share\tester', 'unsafe'),
    (r'\\?\C:\Users\tester', 'unsafe'),
    (r'1:\Users\tester', 'unsafe'),
]


def test_user_data_folder_is_only_named_under_an_absolute_profile(probe):
    results = probe([('folder', profile) for profile, _ in USER_DATA_FOLDERS])
    assert list(zip(USER_DATA_FOLDERS, results)) == [(case, case[1]) for case in USER_DATA_FOLDERS]


READ_ONLY, HIDDEN, DIRECTORY, ARCHIVE, REPARSE = 0x1, 0x2, 0x10, 0x20, 0x400
ERROR_PRIVILEGE_NOT_HELD = 1314


def guard(profile_safe=1, found=1, attributes=DIRECTORY):
    return 'guard', profile_safe, found, attributes


USER_DATA_GUARDS = [
    (guard(), 'removable'),
    (guard(attributes=DIRECTORY | HIDDEN | READ_ONLY), 'removable'),
    (guard(attributes=DIRECTORY | REPARSE), 'linked'),
    (guard(found=0, attributes=0), 'absent'),
    (guard(attributes=ARCHIVE), 'absent'),
    (guard(attributes=ARCHIVE | REPARSE), 'absent'),
    (guard(profile_safe=0, found=0, attributes=0), 'unsafe-profile'),
    (guard(profile_safe=0), 'unsafe-profile'),
]


def test_user_data_guard_allows_only_a_real_folder(probe):
    results = probe([case for case, _ in USER_DATA_GUARDS])
    assert list(zip(USER_DATA_GUARDS, results)) == [(row, row[1]) for row in USER_DATA_GUARDS]


def test_program_files_remain_when_any_file_is_left_under_the_install_folder(probe, tmp_path):
    import _winapi
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    folders = {name: tmp_path / name for name in (
        'missing', 'empty', 'empty-subfolders', 'file', 'file-in-subfolder', 'uninstaller-only', 'link-inside',
        'a-file-not-a-folder')}
    folders['empty'].mkdir()
    (folders['empty-subfolders'] / 'my_video_manager/web').mkdir(parents=True)
    folders['file'].mkdir()
    (folders['file'] / 'python310.dll').write_bytes(b'runtime')
    (folders['file-in-subfolder'] / 'my_video_manager/web').mkdir(parents=True)
    (folders['file-in-subfolder'] / 'my_video_manager/web/index.html').write_bytes(b'html')
    folders['uninstaller-only'].mkdir()
    (folders['uninstaller-only'] / 'unins000.exe').write_bytes(b'uninstaller')
    folders['link-inside'].mkdir()
    _winapi.CreateJunction(str(elsewhere), str(folders['link-inside'] / 'linked'))
    folders['a-file-not-a-folder'].write_bytes(b'not a folder')
    results = probe([('program-files-remain', folder) for folder in folders.values()])
    assert dict(zip(folders, results)) == {
        'missing': 'no', 'empty': 'no', 'empty-subfolders': 'no', 'file': 'yes', 'file-in-subfolder': 'yes',
        'uninstaller-only': 'yes', 'link-inside': 'yes', 'a-file-not-a-folder': 'yes'}


def test_program_files_remain_when_the_install_folder_cannot_be_read(probe, tmp_path):
    folder = tmp_path / 'unreadable'
    folder.mkdir()
    account = os.environ['USERNAME']
    subprocess.run(['icacls', str(folder), '/deny', f'{account}:(RD)'], check=True, capture_output=True)
    try:
        assert probe([('program-files-remain', folder)]) == ['yes']
    finally:
        subprocess.run(['icacls', str(folder), '/remove:d', account], check=True, capture_output=True)


def test_a_sized_form_is_scaled_once_and_does_not_grow(probe, tmp_path):
    scaled, client = probe([('form-size', 460, 150)])[0].split('\t')
    assert client == scaled

    with_larger_font = build_probe(tmp_path, '/DProbeDialogFontSize=12')
    scaled, client = with_larger_font([('form-size', 460, 150)])[0].split('\t')
    assert scaled != '460x150'
    assert client == scaled


def make_user_data(profile):
    data = profile / DATA_FOLDER
    (data / 'thumbnails/ab').mkdir(parents=True)
    (data / 'library.sqlite3').write_bytes(b'watch history')
    (data / 'thumbnails/ab/1.jpg').write_bytes(b'thumbnail')
    read_only = data / 'settings.json'
    read_only.write_text('{}')
    read_only.chmod(0o444)
    return data


def test_removal_deletes_the_whole_folder_and_only_unlinks_links_inside(probe, profile, tmp_path):
    data = make_user_data(profile)
    sibling = profile / 'Documents'
    sibling.mkdir()
    (sibling / 'keep.txt').write_text('keep')
    videos = tmp_path / 'videos'
    videos.mkdir()
    (videos / 'movie.mkv').write_bytes(b'original video')
    import _winapi
    _winapi.CreateJunction(str(videos), str(data / 'linked-videos'))
    links = ['linked-videos']
    try:
        os.symlink(videos, data / 'symlinked-videos', target_is_directory=True)
        os.symlink(videos / 'movie.mkv', data / 'symlinked-movie.mkv')
        links += ['symlinked-videos', 'symlinked-movie.mkv']
    except OSError as error:
        if error.winerror != ERROR_PRIVILEGE_NOT_HELD:
            raise
    assert (data / 'linked-videos/movie.mkv').read_bytes() == b'original video'
    assert probe([('remove',)]) == [f'removed\t{data}']
    assert not data.exists() and not [name for name in links if os.path.lexists(data / name)]
    assert (videos / 'movie.mkv').read_bytes() == b'original video'
    assert (sibling / 'keep.txt').read_text() == 'keep'
    assert sorted(path.name for path in profile.iterdir()) == ['Documents']


def test_removal_refuses_a_data_folder_that_is_a_link(probe, profile, tmp_path):
    target = tmp_path / 'moved-data'
    target.mkdir()
    (target / 'library.sqlite3').write_bytes(b'watch history')
    data = profile / DATA_FOLDER
    import _winapi
    _winapi.CreateJunction(str(target), str(data))
    assert probe([('remove',)]) == [f'linked\t{data}']
    assert (target / 'library.sqlite3').read_bytes() == b'watch history'
    assert os.path.lexists(data)


def test_removal_reports_nothing_to_delete(probe, profile):
    assert probe([('remove',)]) == [f'absent\t{profile / DATA_FOLDER}']
    (profile / DATA_FOLDER).write_text('a file, not the data folder')
    assert probe([('remove',)]) == [f'absent\t{profile / DATA_FOLDER}']
    assert (profile / DATA_FOLDER).read_text() == 'a file, not the data folder'


def test_removal_reports_what_it_could_not_delete(probe, profile):
    data = make_user_data(profile)
    with open(data / 'library.sqlite3', 'rb'):
        assert probe([('remove',)]) == [f'leftover\t{data}']
    assert (data / 'library.sqlite3').read_bytes() == b'watch history'


@pytest.fixture
def check_script(monkeypatch):
    if sys.platform != 'win32':
        pytest.skip('scripts/check_installer_maintenance.py requires Windows')
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    return importlib.import_module('check_installer_maintenance')


def real_state(**changed):
    return {'데이터 폴더': {'library.sqlite3': (2000000, 100), 'settings.json': (20, 50)},
            '설치 폴더': {'my-video-manager.exe': (1000, 10)},
            '제품 제거 키': {'DisplayVersion': '1.1.1'}, **changed}


@pytest.mark.parametrize('after, differences', [
    (real_state(), []),
    (real_state(**{'데이터 폴더': {'library.sqlite3': (0, 101), 'settings.json': (20, 50)}}),
     ['데이터 폴더/library.sqlite3: (2000000, 100) → (0, 101)']),
    (real_state(**{'데이터 폴더': {'library.sqlite3': (2000000, 100), 'settings.json': (20, 50), 'new.tmp': (1, 200)}}),
     ['데이터 폴더/new.tmp: 없음 → (1, 200)']),
    (real_state(**{'데이터 폴더': {'settings.json': (20, 50)}}),
     ['데이터 폴더/library.sqlite3: (2000000, 100) → 없음']),
    (real_state(**{'데이터 폴더': None}), ['데이터 폴더: 있음 → 없음']),
    (real_state(**{'설치 폴더': {}}), ['설치 폴더/my-video-manager.exe: (1000, 10) → 없음']),
    (real_state(**{'제품 제거 키': {'DisplayVersion': '1.9.0'}}), ['제품 제거 키/DisplayVersion: 1.1.1 → 1.9.0']),
    (real_state(**{'제품 제거 키': None}), ['제품 제거 키: 있음 → 없음']),
    (real_state(**{'제품 제거 키': {'DisplayVersion': '1.1.1', 'EmptyBinary': None}}),
     ['제품 제거 키/EmptyBinary: 없음 → None']),
], ids=['same', 'data-changed', 'data-added', 'data-removed', 'data-folder-removed', 'install-emptied',
        'record-changed', 'record-removed', 'empty-value-added'])
def test_every_change_to_the_real_folders_or_record_is_a_difference(check_script, after, differences):
    assert check_script.real_state_differences(real_state(), after) == differences


def test_removing_an_empty_value_from_the_real_record_is_a_difference(check_script):
    with_empty_value = real_state(**{'제품 제거 키': {'DisplayVersion': '1.1.1', 'EmptyBinary': None}})
    assert check_script.real_state_differences(with_empty_value, with_empty_value) == []
    assert check_script.real_state_differences(with_empty_value, real_state()) == ['제품 제거 키/EmptyBinary: None → 없음']


def test_real_folder_or_record_that_appears_is_a_difference(check_script):
    absent = real_state(**{'설치 폴더': None, '제품 제거 키': None})
    assert check_script.real_state_differences(absent, absent) == []
    assert check_script.real_state_differences(absent, real_state()) == ['설치 폴더: 없음 → 있음', '제품 제거 키: 없음 → 있음']


@pytest.fixture
def closed_window_handle(check_script):
    user32 = ctypes.WinDLL('user32')
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.CreateWindowExW.argtypes = (
        ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    user32.DestroyWindow.argtypes = (ctypes.c_void_p,)
    handle = user32.CreateWindowExW(0, 'Static', None, 0, 0, 0, 0, 0, None, None, None, None)
    assert handle and user32.DestroyWindow(handle)
    return handle


def run_that_sees(check_script, *window_lists, processes_left):
    run = object.__new__(check_script.Run)
    remaining = list(window_lists)
    run.windows = lambda: remaining.pop(0) if len(remaining) > 1 else remaining[0]
    run.job = SimpleNamespace(pids=lambda: [1] * processes_left)
    run.shot = lambda window, name: None
    return run


def test_a_window_that_closes_before_it_is_read_again_is_not_an_unexpected_window(check_script, closed_window_handle):
    closing = check_script.Window(closed_window_handle, 'TWizardForm', '설치', [])
    run = run_that_sees(check_script, [closing], [], processes_left=0)

    run.expect_exit()


def test_a_window_that_closes_before_it_is_read_again_is_not_the_expected_window(check_script, closed_window_handle):
    closing = check_script.Window(closed_window_handle, 'TWizardForm', '닫히는 창', [])
    staying = check_script.Window(closed_window_handle + 4, 'TWizardForm', '남는 창', [])
    run = run_that_sees(check_script, [closing], [staying], processes_left=1)

    assert run.expect('wizard') is staying
    assert run.next_window() is staying


def test_expecting_a_window_that_closed_with_its_process_reports_that_no_window_is_left(check_script, closed_window_handle):
    closing = check_script.Window(closed_window_handle, 'TWizardForm', '닫히는 창', [])
    run = run_that_sees(check_script, [closing], [], processes_left=0)

    with pytest.raises(check_script.CheckFailed, match='wizard 창을 기대했는데 창이 없다'):
        run.expect('wizard')


def test_a_window_that_stays_where_the_run_should_have_ended_is_still_unexpected(check_script, closed_window_handle):
    staying = check_script.Window(closed_window_handle, '#32770', '설치', [])
    run = run_that_sees(check_script, [staying], processes_left=1)

    with pytest.raises(check_script.CheckFailed, match="끝나야 하는데 창이 떴다: .*'role': 'message'"):
        run.expect_exit()


@pytest.fixture
def compile_setup_script(check_script, bundle, tmp_path):
    compiler = inno_compiler()
    write_test_icon(bundle)

    def compile_setup_script(*defines, patch=False):
        return check_script.compile_setup_script(compiler, bundle, tmp_path / 'out', VERSION, *defines, patch=patch)

    return compile_setup_script


@pytest.fixture
def compile_recordless_product_app_id_installer(check_script, bundle, tmp_path):
    compiler = inno_compiler()
    write_test_icon(bundle)

    def compile_recordless_product_app_id_installer(patch=False):
        return check_script.compile_recordless_product_app_id_installer(
            compiler, bundle, tmp_path / 'out', VERSION, patch=patch)

    return compile_recordless_product_app_id_installer


@pytest.fixture
def compile_test_app_id_installer(check_script, bundle, tmp_path):
    compiler = inno_compiler()
    write_test_icon(bundle)

    def compile_test_app_id_installer(app_id, profile, patch=False):
        return check_script.compile_test_app_id_installer(
            compiler, bundle, tmp_path / 'out', VERSION, app_id, profile, patch=patch)

    return compile_test_app_id_installer


@pytest.fixture
def test_app_id():
    inno_compiler()
    import winreg
    app_id = TEST_APP_ID_PREFIX + uuid.uuid4().hex[:12]
    yield app_id
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf'{UNINSTALL_KEYS}\{app_id}_is1')
    except FileNotFoundError:
        pass


def install_record(app_id):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf'{UNINSTALL_KEYS}\{app_id}_is1') as key:
            return {name: winreg.QueryValueEx(key, name)[0] for name in ('DisplayVersion', 'UninstallString')}
    except FileNotFoundError:
        return None


def assert_compiled_without_warnings(result):
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'Successful compile' in output
    assert 'warning' not in output.lower() and 'hint:' not in output.lower(), output


@pytest.mark.parametrize('patch', [False, True], ids=['setup', 'patch'])
def test_product_build_compiles_without_warnings(compile_setup_script, tmp_path, patch):
    assert_compiled_without_warnings(compile_setup_script(patch=patch))
    assert [path.name for path in (tmp_path / 'out').glob('*.exe')] == [
        f'VideoCabinet-{"Patch" if patch else "Setup"}-{VERSION}.exe']


@pytest.mark.parametrize('patch', [False, True], ids=['setup', 'patch'])
def test_recordless_product_app_id_build_compiles_without_warnings(compile_recordless_product_app_id_installer, patch):
    result, installer = compile_recordless_product_app_id_installer(patch=patch)
    assert_compiled_without_warnings(result)
    assert installer.is_file()


@pytest.mark.parametrize('patch', [False, True], ids=['setup', 'patch'])
def test_test_app_id_build_compiles_without_warnings(compile_test_app_id_installer, tmp_path, test_app_id, patch):
    result, installer = compile_test_app_id_installer(test_app_id, tmp_path / 'profile', patch=patch)
    assert_compiled_without_warnings(result)
    assert installer.is_file()


@pytest.mark.parametrize('defines, isolated, message', [
    (['/DMaintenanceTestAppId=<id>', '/DMaintenanceTestProfile=<profile>'], False, 'require IsolatedTest'),
    (['/DMaintenanceTestAppId=<id>'], True, 'MaintenanceTestProfile is required'),
    (['/DMaintenanceTestProfile=<profile>'], True, 'MaintenanceTestAppId is required'),
    (['/DMaintenanceTestAppId=<id>', '/DMaintenanceTestProfile='], True, 'MaintenanceTestProfile is required'),
    (['/DMaintenanceTestAppId={C50CA559-BED4-4FA2-AD83-C399DAEF2FBD}', '/DMaintenanceTestProfile=<profile>'],
     True, 'never the product AppId'),
    (['/DMaintenanceTestAppId={{C50CA559-BED4-4FA2-AD83-C399DAEF2FBD}', '/DMaintenanceTestProfile=<profile>'],
     True, 'never the product AppId'),
    (['/DMaintenanceTestAppId=', '/DMaintenanceTestProfile=<profile>'], True, 'never the product AppId'),
], ids=['no-isolated-test', 'no-profile', 'no-app-id', 'empty-profile', 'product-app-id', 'product-app-id-escaped',
        'empty-app-id'])
def test_maintenance_test_defines_must_come_together_and_never_name_the_product(
        check_script, compile_setup_script, tmp_path, test_app_id, defines, isolated, message):
    defines = [define.replace('<id>', test_app_id).replace('<profile>', str(tmp_path / 'profile')) for define in defines]
    if isolated:
        defines = [*check_script.isolated_test_defines(tmp_path / 'out'), *defines]
    result = compile_setup_script(*defines)
    assert result.returncode != 0
    assert message in result.stdout + result.stderr
    assert not list((tmp_path / 'out').glob('*.exe'))


def test_iss_files_with_korean_are_utf8_with_bom():
    scripts = [*(ROOT / 'installer').glob('*.iss'), *(ROOT / 'tests').rglob('*.iss')]
    assert {SETUP, ROOT / 'installer/maintenance.iss', PROBE} <= set(scripts)
    missing = [path.relative_to(ROOT).as_posix() for path in scripts
               if not path.read_bytes().isascii() and not path.read_bytes().startswith(b'\xef\xbb\xbf')]
    assert missing == []
    for path in scripts:
        path.read_bytes().decode('utf-8-sig')


def setup_section_entries(section):
    entries, inside = [], False
    for line in SETUP.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip()
        if line.startswith('['):
            inside = line == f'[{section}]'
        elif inside and line and not line.startswith((';', '#')):
            parameters = (parameter.split(':', 1) for parameter in line.split(';') if parameter.strip())
            entries.append({name.strip(): value.strip().strip('"') for name, value in parameters})
    return entries


def test_setup_wizard_messages_are_korean_only_and_the_desktop_task_is_named_in_korean():
    assert [entry['MessagesFile'] for entry in setup_section_entries('Languages')] == [r'compiler:Languages\Korean.isl']
    descriptions = {entry['Name']: entry['Description'] for entry in setup_section_entries('Tasks')}
    assert descriptions['desktopicon'] == '바탕 화면에 바로 가기 만들기'


def wait_until_removed(installed, timeout=30):
    """제거 프로그램은 처음 띄운 프로세스가 끝난 뒤에 자기 자신과 설치 폴더를 마저 지운다."""
    deadline = time.monotonic() + timeout
    while installed.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not installed.exists(), sorted(path.name for path in installed.iterdir())


def silent(executable, *switches):
    return run_tree([executable, '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', *switches])


@pytest.mark.parametrize('uninstall_switches', [
    ('/VERYSILENT',), ('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'),
], ids=['verysilent', 'update-style'])
def test_unattended_install_and_uninstall_end_without_input_and_keep_user_data(
        compile_test_app_id_installer, bundle, tmp_path, test_app_id, uninstall_switches):
    profile = tmp_path / 'profile'
    data = make_user_data(profile)
    before = snapshot(data)
    result, installer = compile_test_app_id_installer(test_app_id, profile)
    assert result.returncode == 0, result.stdout + result.stderr
    installed = tmp_path / 'installed'
    assert silent(installer, f'/DIR={installed}', f'/LOG={tmp_path / "install.log"}') == 0
    record = install_record(test_app_id)
    assert record == {'DisplayVersion': VERSION, 'UninstallString': f'"{installed / "unins000.exe"}"'}
    assert (installed / 'my-video-manager.exe').read_bytes() == (bundle / 'my-video-manager.exe').read_bytes()
    (installed / 'my-video-manager.exe').write_bytes(b'damaged')
    assert silent(installer, f'/DIR={installed}', f'/LOG={tmp_path / "reinstall.log"}') == 0
    assert (installed / 'my-video-manager.exe').read_bytes() == (bundle / 'my-video-manager.exe').read_bytes()
    assert run_tree([installed / 'unins000.exe', *uninstall_switches]) == 0
    wait_until_removed(installed)
    assert install_record(test_app_id) is None
    assert snapshot(data) == before


def test_default_isolated_build_makes_no_uninstaller_and_leaves_the_product_record_as_it_was(
        check_script, compile_recordless_product_app_id_installer, tmp_path):
    result, installer = compile_recordless_product_app_id_installer()
    assert result.returncode == 0, result.stdout + result.stderr
    product_record = check_script.registry_values(check_script.PRODUCT_KEY)
    installed = tmp_path / 'installed'
    assert silent(installer, f'/DIR={installed}', f'/LOG={tmp_path / "install.log"}') == 0
    assert (installed / 'my-video-manager.exe').is_file()
    assert not list(installed.glob('unins*'))
    assert check_script.registry_values(check_script.PRODUCT_KEY) == product_record

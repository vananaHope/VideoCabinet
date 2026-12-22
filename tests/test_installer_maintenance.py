"""설치 기록이 있을 때의 선택 화면 판단과 제거 때 사용자 데이터 삭제를 Inno 컴파일 결과로 검사한다.

창을 띄우지 않는다. 화면이 있는 흐름은 scripts/check_installer_maintenance.py가 실제 창에서 본다.
"""
from pathlib import Path
import _winapi
import os
import shutil
import subprocess
import time
import uuid
import winreg

import pytest

from test_patch_installer import bundle, inno_compiler, metadata, payload, snapshot, write_test_icon

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / 'installer/my-video-manager.iss'
PROBE = ROOT / 'tests/fixtures/installer_maintenance_probe.iss'
DATA_FOLDER = '.my-video-manager'
VERSION = '0.4.2'
UNINSTALL_KEYS = r'Software\Microsoft\Windows\CurrentVersion\Uninstall'
TEST_APP_ID_PREFIX = 'VideoCabinet-MaintenanceTest-'


def run_tree(arguments, timeout=60):
    """화면 없이 끝나야 하는 프로그램을 실행한다. 끝나지 않으면 이 프로세스와 그 자식만 종료하고 실패한다."""
    process = subprocess.Popen([str(argument) for argument in arguments])
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(process.pid)], capture_output=True)
        process.wait(timeout=30)
        raise


@pytest.fixture(scope='module')
def probe(tmp_path_factory):
    """순수 함수를 부르는 시험용 설치 파일. 사용자 프로필 역할은 이 모듈의 임시 폴더다."""
    directory = tmp_path_factory.mktemp('maintenance-probe')
    profile = directory / 'profile'
    result = subprocess.run([inno_compiler(), '/Q', f'/DProbeOutput={directory}',
                             f'/DMaintenanceTestProfile={profile}', str(PROBE)],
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


@pytest.fixture
def profile(probe):
    """probe에 컴파일된 사용자 프로필 폴더를 비워서 준다."""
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


# (패치 설치 파일, 무인 실행, 설치 기록 있음, 설치 파일 버전, 설치 기록의 버전, 선택 화면)
MAINTENANCE_OFFERS = [
    (0, 0, 1, '1.3.0', '1.3.0', 'yes'),
    (0, 0, 1, '1.2.0', '1.3.0', 'yes'),
    (0, 0, 1, '1.2.0', '1.10.0', 'yes'),
    (0, 0, 1, '1.3', '1.3.0', 'yes'),
    (0, 0, 1, '1.10.0', '1.2.0', 'no'),
    (1, 0, 1, '1.3.0', '1.3.0', 'no'),
    (0, 1, 1, '1.3.0', '1.3.0', 'no'),
    (0, 0, 0, '1.3.0', '1.3.0', 'no'),
    (0, 0, 1, '1.3.0', '', 'no'),
    (0, 0, 1, '1.3.0', '1.3.0-rc1', 'no'),
    (0, 0, 1, '1.3.0', '99999999999999999999.0.0', 'no'),
]


def test_maintenance_choice_needs_interactive_full_installer_and_not_older_record(probe):
    results = probe([('offer', *case[:5]) for case in MAINTENANCE_OFFERS])
    assert list(zip(MAINTENANCE_OFFERS, results)) == [(case, case[5]) for case in MAINTENANCE_OFFERS]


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
    ('', ''),
    ('C:', ''),
    ('C:\\', ''),
    ('C:\\\\', ''),
    (r'C:\Users\tester\..', ''),
    (r'C:\Users\..\tester', ''),
    (r'C:\Users\.\tester', ''),
    (r'C:\Users\tester.', ''),
    ('C:/Users/tester', ''),
    (r'C:Users\tester', ''),
    (r'Users\tester', ''),
    (r'\Users\tester', ''),
    (r'\\server\share\tester', ''),
    (r'\\?\C:\Users\tester', ''),
    (r'1:\Users\tester', ''),
]


def test_user_data_folder_is_only_named_under_an_absolute_profile(probe):
    results = probe([('folder', profile) for profile, _ in USER_DATA_FOLDERS])
    assert list(zip(USER_DATA_FOLDERS, results)) == [(case, case[1]) for case in USER_DATA_FOLDERS]


FOLDER, DIRECTORY, REPARSE = r'C:\Users\tester\.my-video-manager', 0x10, 0x400
# (대상 폴더, 찾음, 파일 특성, 판정)
USER_DATA_GUARDS = [
    (FOLDER, 1, DIRECTORY, 'removable'),
    (FOLDER, 1, DIRECTORY | 0x2 | 0x1, 'removable'),
    (FOLDER, 1, DIRECTORY | REPARSE, 'linked'),
    (FOLDER, 0, 0, 'absent'),
    (FOLDER, 1, 0x20, 'absent'),
    (FOLDER, 1, 0x20 | REPARSE, 'absent'),
    ('', 0, 0, 'unsafe-profile'),
    ('', 1, DIRECTORY, 'unsafe-profile'),
]


def test_user_data_guard_allows_only_a_real_folder(probe):
    results = probe([('guard', *case[:3]) for case in USER_DATA_GUARDS])
    assert list(zip(USER_DATA_GUARDS, results)) == [(case, case[3]) for case in USER_DATA_GUARDS]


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
    _winapi.CreateJunction(str(videos), str(data / 'linked-videos'))
    links = ['linked-videos']
    try:
        os.symlink(videos, data / 'symlinked-videos', target_is_directory=True)
        os.symlink(videos / 'movie.mkv', data / 'symlinked-movie.mkv')
        links += ['symlinked-videos', 'symlinked-movie.mkv']
    except OSError:
        # 심볼릭 링크를 만들 권한이 없는 계정에서는 junction만 본다.
        pass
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


def compile_installer(bundle, output, *defines, isolated=True, patch=False):
    """제품 .iss를 컴파일한다. isolated=False는 제품 빌드이므로 만든 설치 파일을 실행하지 않는다."""
    write_test_icon(bundle)
    output.mkdir(exist_ok=True)
    display_name = metadata.write_display_name_include(output / 'display-name.iss')
    arguments = [inno_compiler(), f'/DAppVersion={VERSION}', f'/DAppDirectory={bundle}',
                 f'/DInstallerOutput={output}', f'/DDisplayNameInclude={display_name}', *defines]
    if isolated:
        arguments += ['/DIsolatedTest', f'/DShortcutRoot={output / "shortcuts"}']
    if patch:
        include = output / 'payload.iss'
        payload.write_patch_include(bundle, include, VERSION)
        arguments.append(f'/DPatchInclude={include}')
    result = subprocess.run([*arguments, str(SETUP)], capture_output=True, text=True, timeout=120)
    kind = 'Patch' if patch else 'Setup'
    return result, output / f'VideoCabinet-{kind}-{VERSION}.exe'


@pytest.fixture
def test_app_id():
    """이 테스트만 쓰는 시험 AppId. 끝나면 남은 시험용 제거 키를 지운다(제품 키는 건드리지 않는다)."""
    app_id = TEST_APP_ID_PREFIX + uuid.uuid4().hex[:12]
    yield app_id
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf'{UNINSTALL_KEYS}\{app_id}_is1')
    except FileNotFoundError:
        pass


def install_record(app_id):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf'{UNINSTALL_KEYS}\{app_id}_is1') as key:
            return {name: winreg.QueryValueEx(key, name)[0] for name in ('DisplayVersion', 'UninstallString')}
    except FileNotFoundError:
        return None


def maintenance_defines(app_id, profile):
    return [f'/DMaintenanceTestAppId={app_id}', f'/DMaintenanceTestProfile={profile}']


@pytest.mark.parametrize('isolated, maintenance, patch', [
    (False, False, False), (False, False, True),
    (True, False, False), (True, False, True),
    (True, True, False), (True, True, True),
], ids=['product-setup', 'product-patch', 'isolated-setup', 'isolated-patch', 'maintenance-setup', 'maintenance-patch'])
def test_every_build_compiles_without_warnings(bundle, tmp_path, test_app_id, isolated, maintenance, patch):
    defines = maintenance_defines(test_app_id, tmp_path / 'profile') if maintenance else []
    result, installer = compile_installer(bundle, tmp_path / 'out', *defines, isolated=isolated, patch=patch)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'Successful compile' in output
    assert 'warning' not in output.lower() and 'hint:' not in output.lower(), output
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
        bundle, tmp_path, test_app_id, defines, isolated, message):
    defines = [define.replace('<id>', test_app_id).replace('<profile>', str(tmp_path / 'profile')) for define in defines]
    result, installer = compile_installer(bundle, tmp_path / 'out', *defines, isolated=isolated)
    assert result.returncode != 0
    assert message in result.stdout + result.stderr
    assert not installer.exists()


def test_iss_files_with_korean_are_utf8_with_bom():
    """BOM이 없으면 ISCC가 ANSI로 읽어 한글이 깨질 수 있다."""
    scripts = [*(ROOT / 'installer').glob('*.iss'), *(ROOT / 'tests').rglob('*.iss')]
    assert {SETUP, ROOT / 'installer/maintenance.iss', PROBE} <= set(scripts)
    missing = [path.relative_to(ROOT).as_posix() for path in scripts
               if not path.read_bytes().isascii() and not path.read_bytes().startswith(b'\xef\xbb\xbf')]
    assert missing == []
    for path in scripts:
        path.read_bytes().decode('utf-8-sig')


def test_setup_uses_korean_only_and_names_the_desktop_task_in_korean():
    lines = [line.strip() for line in SETUP.read_text(encoding='utf-8-sig').splitlines()]
    languages = lines[lines.index('[Languages]') + 1:]
    languages = languages[:next(i for i, line in enumerate(languages) if line.startswith('['))]
    assert [line for line in languages if line] == [r'Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"']
    assert 'Name: "desktopicon"; Description: "바탕 화면에 바로 가기 만들기"; Flags: unchecked' in lines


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
def test_unattended_install_and_uninstall_show_nothing_and_keep_user_data(
        bundle, tmp_path, test_app_id, uninstall_switches):
    profile = tmp_path / 'profile'
    data = make_user_data(profile)
    before = snapshot(data)
    result, installer = compile_installer(bundle, tmp_path / 'out', *maintenance_defines(test_app_id, profile))
    assert result.returncode == 0, result.stdout + result.stderr
    installed = tmp_path / 'installed'
    assert silent(installer, f'/DIR={installed}', f'/LOG={tmp_path / "install.log"}') == 0
    record = install_record(test_app_id)
    assert record == {'DisplayVersion': VERSION, 'UninstallString': f'"{installed / "unins000.exe"}"'}
    assert (installed / 'my-video-manager.exe').read_bytes() == (bundle / 'my-video-manager.exe').read_bytes()
    # 같은 버전이 설치돼 있어도 무인 실행은 묻지 않고 덮어 설치한다(물으면 이 실행이 끝나지 않는다).
    (installed / 'my-video-manager.exe').write_bytes(b'damaged')
    assert silent(installer, f'/DIR={installed}', f'/LOG={tmp_path / "reinstall.log"}') == 0
    assert (installed / 'my-video-manager.exe').read_bytes() == (bundle / 'my-video-manager.exe').read_bytes()
    assert run_tree([installed / 'unins000.exe', *uninstall_switches]) == 0
    wait_until_removed(installed)
    assert install_record(test_app_id) is None
    assert snapshot(data) == before


def test_default_isolated_build_still_registers_no_uninstaller(bundle, tmp_path):
    result, installer = compile_installer(bundle, tmp_path / 'out')
    assert result.returncode == 0, result.stdout + result.stderr
    installed = tmp_path / 'installed'
    assert silent(installer, f'/DIR={installed}', f'/LOG={tmp_path / "install.log"}') == 0
    assert (installed / 'my-video-manager.exe').is_file()
    assert not list(installed.glob('unins*'))

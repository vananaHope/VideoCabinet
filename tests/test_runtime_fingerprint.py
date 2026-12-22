"""Public runtime identity behavior; no PyInstaller or installer execution."""
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sys

import pytest

from my_video_manager.runtime_fingerprint import (
    FILENAME, NATIVE_FILES, installed_runtime_fingerprint, load_runtime_fingerprint,
    make_runtime_fingerprint,
)


@pytest.fixture
def inputs():
    return dict(
        dependencies={'PySide6': '6.10.2', 'av': '17.1.0', 'my-video-manager': '0.4.1'},
        python={'implementation': 'CPython', 'version': '3.10.6', 'platform': 'win32', 'machine': 'AMD64'},
        tools={'pyinstaller': '6.16.0', 'pyinstaller-hooks-contrib': '2026.8'},
        native_files={name: hashlib.sha256(name.encode()).hexdigest() for name in NATIVE_FILES},
        hooks={'hook-PySide6.QtQml.py': hashlib.sha256(b'hook').hexdigest()},
        bundle_files=['PySide6/Qt6Core.dll', 'faster_whisper/assets/tokenizer.json'],
    )


def test_identity_is_order_independent_and_excludes_app_metadata(inputs):
    before = deepcopy(inputs)
    expected = make_runtime_fingerprint(**inputs)
    assert inputs == before
    reordered = {group: (list(reversed(values)) if group == 'bundle_files' else
                         dict(reversed(list(values.items())))) for group, values in inputs.items()}
    reordered['dependencies'].pop('my-video-manager')
    reordered['dependencies']['My_Video.Manager'] = '99.0.0'
    assert make_runtime_fingerprint(**reordered) == expected
    assert expected['inputs']['dependencies'] == {'pyside6': '6.10.2', 'av': '17.1.0'}
    assert len(expected['fingerprint']) == 64


@pytest.mark.parametrize('group,key', [
    ('dependencies', 'av'), ('dependencies', 'PySide6'),
    ('python', 'implementation'), ('python', 'version'), ('python', 'platform'), ('python', 'machine'),
    ('tools', 'pyinstaller'), ('tools', 'pyinstaller-hooks-contrib'),
    *(('native_files', name) for name in NATIVE_FILES), ('hooks', 'hook-PySide6.QtQml.py'),
])
def test_every_runtime_input_changes_identity(inputs, group, key):
    original = make_runtime_fingerprint(**inputs)
    inputs[group][key] = hashlib.sha256(b'changed').hexdigest() if group in ('native_files', 'hooks') else 'different'
    assert make_runtime_fingerprint(**inputs)['fingerprint'] != original['fingerprint']


@pytest.mark.parametrize('frozen,present', [(False, False), (False, True), (True, False), (True, True)])
def test_installed_reader_uses_executable_directory_not_cwd(inputs, tmp_path, monkeypatch, frozen, present):
    monkeypatch.setattr(sys, 'frozen', frozen, raising=False)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'app.exe'))
    document = make_runtime_fingerprint(**inputs)
    if present:
        (tmp_path / FILENAME).write_text(json.dumps(document), encoding='utf-8')
    assert installed_runtime_fingerprint() == (document['fingerprint'] if frozen and present else None)


@pytest.mark.parametrize('damage', ['json', 'schema', 'digest', 'inputs', 'hash', 'shape'])
def test_invalid_installation_never_returns_an_identity(inputs, tmp_path, monkeypatch, damage):
    document = make_runtime_fingerprint(**inputs)
    if damage == 'schema':
        document['schema_version'] = 999
    elif damage == 'digest':
        document['fingerprint'] = '0' * 64
    elif damage == 'inputs':
        document['inputs']['dependencies']['av'] = 'changed'
    elif damage == 'hash':
        document['inputs']['native_files'][NATIVE_FILES[0]] = 'invalid'
    elif damage == 'shape':
        document['inputs']['dependencies'] = []
    path = tmp_path / FILENAME
    path.write_text('{' if damage == 'json' else json.dumps(document), encoding='utf-8')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'app.exe'))
    assert installed_runtime_fingerprint() is None
    with pytest.raises(ValueError):
        load_runtime_fingerprint(path)


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    module = importlib.import_module('bundle_fingerprint')
    monkeypatch.setattr(module.metadata, 'version', lambda name: '1.0')
    for name in NATIVE_FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    manifest = tmp_path / 'licenses/python/manifest.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps([
        {'name': 'my-video-manager', 'version': '0.4.1', 'urls': ['file:///private/build']},
        {'name': 'av', 'version': '17.1.0'}, {'name': 'python', 'version': sys.version},
    ]))
    hooks = tmp_path / 'hooks'
    hooks.mkdir()
    (hooks / 'hook-example.py').write_text('collect_runtime = True')
    return module, tmp_path, hooks


def test_build_document_survives_app_only_changes_and_relocation(bundle, monkeypatch):
    module, stage, hooks = bundle
    path = module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    original = path.read_bytes()
    fingerprint = module.verify_bundle_fingerprint(stage)
    (stage / 'my-video-manager.exe').write_bytes(b'changed application code')
    (stage / 'web').mkdir()
    (stage / 'web/index.html').write_text('changed UI')
    manifest = stage / 'licenses/python/manifest.json'
    packages = json.loads(manifest.read_text())
    packages[0]['version'] = '99.0.0'
    packages[0]['urls'] = ['file:///other/build']
    manifest.write_text(json.dumps(packages))
    module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    assert path.read_bytes() == original
    assert str(stage) not in path.read_text()
    assert 'file:///' not in path.read_text()
    assert set(load_runtime_fingerprint(path)['input_reasons']) == set(load_runtime_fingerprint(path)['inputs'])
    relocated = stage.with_name(stage.name + '-relocated')
    stage.rename(relocated)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(relocated / 'my-video-manager.exe'))
    assert installed_runtime_fingerprint() == fingerprint
    assert module.verify_bundle_fingerprint(relocated) == fingerprint


@pytest.mark.parametrize('name', NATIVE_FILES)
def test_missing_binary_fails_build_and_preserves_previous_document(bundle, name):
    module, stage, hooks = bundle
    path = module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    before = path.read_bytes()
    (stage / name).unlink()
    with pytest.raises(FileNotFoundError):
        module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    assert path.read_bytes() == before
    assert not path.with_suffix('.json.tmp').exists()
    with pytest.raises(FileNotFoundError):
        module.verify_bundle_fingerprint(stage)


@pytest.mark.parametrize('name', NATIVE_FILES)
def test_bundle_check_rejects_changed_native_file(bundle, name):
    module, stage, hooks = bundle
    module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    (stage / name).write_bytes(b'changed runtime')
    with pytest.raises(ValueError, match='binary mismatch'):
        module.verify_bundle_fingerprint(stage)


def test_build_detects_custom_hook_content_change(bundle):
    module, stage, hooks = bundle
    path = module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    original = load_runtime_fingerprint(path)['fingerprint']
    (hooks / 'hook-example.py').write_text('collect_runtime = False')
    module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    assert load_runtime_fingerprint(path)['fingerprint'] != original


def test_write_failure_keeps_previous_fingerprint_and_cleans_temporary(bundle, monkeypatch):
    module, stage, hooks = bundle
    path = module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    original = path.read_bytes()
    def fail_replace(*args):
        raise PermissionError('locked')
    monkeypatch.setattr(Path, 'replace', fail_replace)
    with pytest.raises(PermissionError):
        module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    assert path.read_bytes() == original
    assert not path.with_suffix('.json.tmp').exists()


def test_bundle_paths_ignore_app_owned_changes(bundle):
    module, stage, hooks = bundle
    original = module.write_bundle_fingerprint(stage, stage / 'mpv', hooks,
                                               bundle_files=NATIVE_FILES).read_bytes()
    app_paths = ['my_video_manager/web/assets/new.js', 'my_video_manager/web_tokens.json',
                 'my_video_manager-99.0.dist-info/METADATA', 'licenses/python/manifest.json',
                 'THIRD-PARTY-NOTICES.txt', FILENAME]
    path = module.write_bundle_fingerprint(stage, stage / 'mpv', hooks,
                                           bundle_files=[*NATIVE_FILES, *app_paths])
    assert path.read_bytes() == original
    assert load_runtime_fingerprint(path)['inputs']['bundle_files'] == sorted(NATIVE_FILES)


@pytest.mark.parametrize('destination', ['PySide6/Qt6Multimedia.dll', 'faster_whisper/assets/extra.json'])
def test_bundle_runtime_path_addition_and_removal_change_identity(bundle, destination):
    module, stage, hooks = bundle
    path = module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    original = load_runtime_fingerprint(path)['fingerprint']
    module.write_bundle_fingerprint(stage, stage / 'mpv', hooks,
                                    bundle_files=[*NATIVE_FILES, destination])
    added = load_runtime_fingerprint(path)['fingerprint']
    assert added != original
    module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    assert load_runtime_fingerprint(path)['fingerprint'] == original


def test_bundle_paths_normalize_order_separators_case_and_duplicates(inputs):
    original = make_runtime_fingerprint(**inputs)
    inputs['bundle_files'] = [name.upper().replace('/', '\\') for name in reversed(inputs['bundle_files'])] + inputs['bundle_files']
    assert make_runtime_fingerprint(**inputs) == original


def test_explicit_exe_ownership_preserves_pre_patch_fingerprint(inputs):
    """The entry exe must be app-owned: adding it to bundle_files leaves the identity unchanged.

    Dropping 'my-video-manager.exe' from APP_OWNED_PATHS makes this test fail.
    """
    without_exe = make_runtime_fingerprint(**inputs)['fingerprint']
    inputs['bundle_files'] = [*inputs['bundle_files'], 'my-video-manager.exe']
    assert make_runtime_fingerprint(**inputs)['fingerprint'] == without_exe


def test_fixture_inputs_match_pre_patch_golden_fingerprint(inputs):
    # Golden obtained by running git show f447c83:src/my_video_manager/runtime_fingerprint.py
    # on this exact fixture input; guards the #136 input policy against unrelated edits.
    assert make_runtime_fingerprint(**inputs)['fingerprint'] == \
        'c1423283827ea5cb61205437e1d2bb2a7328fba58e6ab83a06040429d1176b7c'


def test_hook_line_endings_do_not_change_identity(bundle):
    module, stage, hooks = bundle
    hook = hooks / 'hook-example.py'
    hook.write_bytes(b'collect_runtime = True\n# same policy\n')
    path = module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    original = path.read_bytes()
    hook.write_bytes(b'collect_runtime = True\r\n# same policy\r\n')
    module.write_bundle_fingerprint(stage, stage / 'mpv', hooks, bundle_files=NATIVE_FILES)
    assert path.read_bytes() == original


def test_deeply_nested_installation_json_returns_no_identity(tmp_path, monkeypatch):
    (tmp_path / FILENAME).write_text('[' * 100000 + '0' + ']' * 100000, encoding='utf-8')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'app.exe'))
    assert installed_runtime_fingerprint() is None


RELEASED_DOCUMENT = Path(__file__).parent / 'fixtures/runtime-fingerprint-1.3.0.json'
RELEASED_FINGERPRINT = '3c491fea88ae4307834cea6b0b1d3ef3bcc11010e9951b23aae9c8c0ace34926'
V1_2_0_ONLY_REQUESTED = [
    'click-8.5.1.dist-info/requested', 'httpcore2-2.14.0.dist-info/requested',
    'httpx2-2.14.0.dist-info/requested', 'numpy-2.2.6.dist-info/requested',
    'pyreadline3-3.5.6.dist-info/requested', 'tqdm-4.70.1.dist-info/requested',
]


@pytest.fixture
def released():
    return json.loads(RELEASED_DOCUMENT.read_text(encoding='utf-8'))


def test_released_v1_3_0_document_keeps_its_inputs_and_fingerprint(released):
    assert released['fingerprint'] == RELEASED_FINGERPRINT
    recomputed = make_runtime_fingerprint(**released['inputs'])
    assert recomputed['inputs'] == released['inputs']
    assert recomputed['fingerprint'] == RELEASED_FINGERPRINT
    assert load_runtime_fingerprint(RELEASED_DOCUMENT)['fingerprint'] == RELEASED_FINGERPRINT


@pytest.mark.parametrize('markers', [
    V1_2_0_ONLY_REQUESTED,
    [name.replace('/requested', '\\REQUESTED') for name in V1_2_0_ONLY_REQUESTED],
    ['click-8.5.1.dist-info\\REQUESTED', 'Numpy-2.2.6.DIST-INFO/Requested'],
    None,
], ids=['v1.2.0 markers', 'windows spelling', 'mixed spelling', 'no markers'])
def test_requested_markers_do_not_change_released_identity(released, markers):
    recorded = released['inputs']['bundle_files']
    if markers is None:
        bundle_files = [name for name in recorded if not name.endswith('.dist-info/requested')]
        assert len(bundle_files) == len(recorded) - 1
    else:
        bundle_files = [*recorded, *markers]
    document = make_runtime_fingerprint(**{**released['inputs'], 'bundle_files': bundle_files})
    assert document['fingerprint'] == RELEASED_FINGERPRINT
    assert document['inputs'] == released['inputs']


@pytest.mark.parametrize('added', [
    'click-8.5.1.dist-info/direct_url.json', 'newpkg-1.0.dist-info/INSTALLER',
    'REQUESTED', 'PySide6/REQUESTED', 'click-8.5.1.dist-info/licenses/REQUESTED',
    'vendor/click-8.5.1.dist-info/REQUESTED',
])
def test_added_runtime_file_changes_released_identity(released, added):
    inputs = released['inputs']
    original = make_runtime_fingerprint(**inputs)['fingerprint']
    inputs['bundle_files'] = [*inputs['bundle_files'], added]
    assert make_runtime_fingerprint(**inputs)['fingerprint'] != original


@pytest.mark.parametrize('removed', [
    'click-8.5.1.dist-info/installer', 'tqdm-4.70.1.dist-info/record',
    'cryptography-50.0.2.dist-info/wheel', 'numpy-2.2.6.dist-info/metadata',
])
def test_removed_distribution_metadata_changes_released_identity(released, removed):
    inputs = released['inputs']
    assert removed in inputs['bundle_files']
    original = make_runtime_fingerprint(**inputs)['fingerprint']
    inputs['bundle_files'] = [name for name in inputs['bundle_files'] if name != removed]
    assert make_runtime_fingerprint(**inputs)['fingerprint'] != original


def test_other_cryptography_version_records_no_requested_marker(released):
    inputs = released['inputs']
    inputs['dependencies']['cryptography'] = '51.0.0'
    inputs['bundle_files'] = [name.replace('cryptography-50.0.2.dist-info/', 'cryptography-51.0.0.dist-info/')
                              for name in inputs['bundle_files']]
    recorded = make_runtime_fingerprint(**inputs)['inputs']['bundle_files']
    assert 'cryptography-51.0.0.dist-info/metadata' in recorded
    assert not [name for name in recorded if name.endswith('/requested')]


V1_2_0_FINGERPRINT = '962762afd2dce5f166e2d1d5ec728e85248c9eaebdd2b4aaedb9de804660387f'


@pytest.fixture
def archived(released):
    released['inputs']['bundle_files'] = sorted([*released['inputs']['bundle_files'], *V1_2_0_ONLY_REQUESTED])
    released['fingerprint'] = V1_2_0_FINGERPRINT
    return released


def test_archived_v1_2_0_document_is_read_with_its_stored_identity(archived, tmp_path, monkeypatch):
    path = tmp_path / FILENAME
    path.write_text(json.dumps(archived), encoding='utf-8')
    loaded = load_runtime_fingerprint(path)
    assert loaded['fingerprint'] == V1_2_0_FINGERPRINT
    assert loaded['inputs'] == archived['inputs']
    assert len([name for name in loaded['inputs']['bundle_files'] if name.endswith('.dist-info/requested')]) == 7
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'app.exe'))
    assert installed_runtime_fingerprint() == V1_2_0_FINGERPRINT


@pytest.mark.parametrize('damage', ['inputs', 'fingerprint'])
def test_altered_archived_document_is_rejected(archived, tmp_path, damage):
    if damage == 'inputs':
        archived['inputs']['bundle_files'] = [name for name in archived['inputs']['bundle_files']
                                              if name not in V1_2_0_ONLY_REQUESTED]
    else:
        archived['fingerprint'] = RELEASED_FINGERPRINT
    path = tmp_path / FILENAME
    path.write_text(json.dumps(archived), encoding='utf-8')
    with pytest.raises(ValueError):
        load_runtime_fingerprint(path)

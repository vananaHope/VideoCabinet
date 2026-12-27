"""지난 화면 저장 파일(#518)을 읽고 쓰는 규칙. Qt 없이 돈다."""

import json
import os

from my_video_manager import last_screen


class Image:
    """QImage 대신 쓰는 그림. save()가 파일을 쓴다."""

    def __init__(self, ok=True):
        self.ok = ok

    def save(self, path, kind):
        assert kind == 'PNG'
        if self.ok:
            with open(path, 'wb') as file:
                file.write(b'png')
        return self.ok


def test_write_then_read_keeps_geometry_picture_place_and_ratio(tmp_path):
    last_screen.Snapshot(tmp_path, b'\x01geometry', Image(), (10, 20, 800, 600), 1.5).write()

    saved = last_screen.read(tmp_path)

    assert saved == last_screen.Saved(b'\x01geometry', tmp_path / 'last-screen.png', (10, 20, 800, 600), 1.5)
    assert sorted(path.name for path in tmp_path.iterdir()) == ['last-screen.json', 'last-screen.png']


def test_snapshot_without_picture_keeps_geometry_and_removes_old_picture(tmp_path):
    last_screen.Snapshot(tmp_path, b'old', Image(), (0, 0, 10, 10), 1.0).write()
    (tmp_path / 'last-screen.png.tmp').write_bytes(b'half')

    last_screen.Snapshot(tmp_path, b'new').write()

    assert last_screen.read(tmp_path) == last_screen.Saved(b'new', None, None, None)
    assert not (tmp_path / 'last-screen.png').exists()
    assert not (tmp_path / 'last-screen.png.tmp').exists()


def test_forget_without_saved_geometry_does_not_create_window_state(tmp_path):
    last_screen.forget_picture(tmp_path)

    assert last_screen.read(tmp_path) is None


def test_locked_picture_loses_permission_before_deletion(tmp_path, monkeypatch):
    from pathlib import Path

    last_screen.Snapshot(tmp_path, b'place', Image(), (0, 0, 10, 10), 1.0).write()
    picture = tmp_path / 'last-screen.png'
    attempts = []
    unlink = Path.unlink

    def locked(path, **kwargs):
        if path == picture:
            attempts.append(last_screen.read(tmp_path).picture)
            raise PermissionError
        return unlink(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', locked)
        last_screen.forget_picture(tmp_path)

    assert picture.exists() and last_screen.read(tmp_path).picture is None
    assert len(attempts) >= 2 and not any(attempts)
    assert last_screen.show_cover(tmp_path) is None
    assert not picture.exists()


def test_locked_state_and_picture_stay_revoked_until_a_new_snapshot(tmp_path, monkeypatch):
    from pathlib import Path

    snapshot = last_screen.Snapshot(tmp_path, b'place', Image(), (0, 0, 10, 10), 1.0)
    snapshot.write()
    with monkeypatch.context() as patch:
        def locked(*args, **kwargs):
            raise PermissionError
        patch.setattr(last_screen.os, 'replace', locked)
        patch.setattr(Path, 'unlink', locked)
        last_screen.forget_picture(tmp_path)

    assert (tmp_path / 'last-screen.png').exists()
    assert last_screen.read(tmp_path).picture is None
    snapshot.write()
    assert last_screen.read(tmp_path).picture is not None


def test_failed_picture_save_leaves_no_picture(tmp_path):
    last_screen.Snapshot(tmp_path, b'old', Image(), (0, 0, 10, 10), 1.0).write()

    last_screen.Snapshot(tmp_path, b'new', Image(ok=False), (0, 0, 10, 10), 1.0).write()

    assert not (tmp_path / 'last-screen.png').exists()
    assert last_screen.read(tmp_path).picture is None
    assert not list(tmp_path.glob('*.tmp'))


def test_forget_picture_keeps_window_place(tmp_path):
    last_screen.Snapshot(tmp_path, b'place', Image(), (0, 0, 10, 10), 1.0).write()

    last_screen.forget_picture(tmp_path)

    assert last_screen.read(tmp_path) == last_screen.Saved(b'place', None, None, None)


def test_unreadable_or_other_version_state_is_ignored(tmp_path, deeply_nested_json):
    state = tmp_path / 'last-screen.json'
    assert last_screen.read(tmp_path) is None
    state.write_text('not json', encoding='utf-8')
    assert last_screen.read(tmp_path) is None
    state.write_text(json.dumps({'version': 99, 'geometry': ''}), encoding='utf-8')
    assert last_screen.read(tmp_path) is None
    state.write_text(json.dumps({'version': 1, 'geometry': '!!'}), encoding='utf-8')
    assert last_screen.read(tmp_path) is None
    state.write_text(deeply_nested_json, encoding='utf-8')
    assert last_screen.read(tmp_path) is None


def test_bad_picture_place_drops_only_the_picture(tmp_path):
    (tmp_path / 'last-screen.png').write_bytes(b'png')
    for rect, ratio in (([0, 0, 0, 10], 1.0), ([0, 0, 10], 1.0), ([0, 0, 10, 10.5], 1.0),
                        ([0, 0, 10, 10], 0), ([0, 0, 10, 10], 10 ** 320), ([0, 0, 10, 10], float('inf')),
                        ([2 ** 32, 0, 10, 10], 1.0)):
        (tmp_path / 'last-screen.json').write_text(
            json.dumps({'version': 1, 'geometry': 'AQ==', 'rect': rect, 'ratio': ratio}), encoding='utf-8')
        assert last_screen.read(tmp_path) == last_screen.Saved(b'\x01', None, None, None), (rect, ratio)


def test_snapshot_does_not_overwrite_other_files_linked_to_staging_names(tmp_path):
    for name in (last_screen.PICTURE, last_screen.STATE):
        other = tmp_path / ('other-' + name)
        other.write_bytes(b'keep')
        os.link(other, tmp_path / (name + '.tmp'))

    last_screen.Snapshot(tmp_path, b'place', Image(), (0, 0, 10, 10), 1.0).write()

    assert last_screen.read(tmp_path).picture.read_bytes() == b'png'
    assert (tmp_path / 'other-last-screen.png').read_bytes() == b'keep'
    assert (tmp_path / 'other-last-screen.json').read_bytes() == b'keep'


def test_forget_picture_also_removes_half_written_picture(tmp_path):
    (tmp_path / 'last-screen.png.tmp').write_bytes(b'half')

    last_screen.forget_picture(tmp_path)

    assert not (tmp_path / 'last-screen.png.tmp').exists()

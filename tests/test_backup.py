from wait_helpers import CHILD_READY_TIMEOUT

from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
import zipfile

import pytest
from PySide6.QtCore import QLockFile

from my_video_manager.backup import (
    AUTO_BACKUP_KEEP, BackupError, BackupBusyError, BackupStorageError, MAX_BACKUP_RESTARTS,
    apply_pending_backup_restore, backup_before_migration,
    backup_error_message,
    create_automatic_backup, create_backup, inspect_backup, request_backup_restore,
)
from my_video_manager.api_key_store import ApiKeyStore
from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.library import migrate_library, LIBRARY_DB_VERSION
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine


NOW = datetime(2026, 10, 15, tzinfo=timezone.utc)


def test_new_backup_missing_drive_message(core, tmp_path, monkeypatch):
    destination = tmp_path / 'missing' / 'backup.zip'
    exists = Path.exists
    monkeypatch.setattr(Path, 'exists', lambda path: False if str(path) == path.anchor else exists(path))
    with pytest.raises(OSError) as caught:
        core.create_backup(destination)
    assert '백업을 저장할 드라이브를 찾을 수 없습니다' in backup_error_message(caught.value)


def test_backup_message_survives_drive_probe_error(tmp_path, monkeypatch):
    def denied(path):
        raise PermissionError('root unavailable')
    monkeypatch.setattr(Path, 'exists', denied)
    message = backup_error_message(FileNotFoundError(errno.ENOENT, 'missing', str(tmp_path / 'backup.zip')))
    assert '백업 파일이나 폴더를 찾을 수 없습니다' in message


def test_missing_backup_is_distinct_from_unavailable_device(tmp_path):
    with pytest.raises(FileNotFoundError) as caught:
        inspect_backup(tmp_path / 'removed.zip')
    message = backup_error_message(caught.value)
    assert '찾을 수 없습니다' in message and '지워졌거나 옮겨졌습니다' in message
    assert '저장 장치' not in message
    assert str(tmp_path) not in message
    assert '저장 장치' in backup_error_message(OSError(errno.ENODEV, 'device removed'))


@pytest.mark.skipif(os.name != 'nt', reason='Windows 파일 공유 및 ACL 동작')
def test_open_destination_reports_usage_and_permissions(core, tmp_path, caplog):
    destination = tmp_path / 'opened.zip'
    destination.write_bytes(b'original')
    with destination.open('rb'):
        with pytest.raises(OSError) as caught:
            core.create_backup(destination)
    message = backup_error_message(caught.value)
    assert '사용 중' in message and '권한' in message and '프로그램을 닫고' in message
    assert f'오류 코드 {caught.value.winerror}' in message
    assert str(tmp_path) not in message
    assert str(caught.value) in caplog.text
    assert destination.read_bytes() == b'original'
    assert not list(tmp_path.glob('.backup-*'))


@pytest.mark.skipif(os.name != 'nt', reason='Windows 파일 공유 및 ACL 동작')
@pytest.mark.parametrize('operation', ['create', 'automatic', 'request', 'apply'])
def test_directory_creation_denied_finishes_promptly(core, tmp_path, operation):
    archive = core.create_backup(tmp_path / 'source.zip').path
    database = core.database
    if operation == 'apply':
        core.request_backup_restore(archive)
    directory = (tmp_path / 'destination' if operation == 'create' else
                 database.parent / 'backups' if operation == 'automatic' else database.parent)
    directory.mkdir(exist_ok=True)
    # AD denies only child-directory creation; ordinary file creation still works.
    user = os.environ['USERNAME']
    script = '''
import sys
from pathlib import Path
from types import SimpleNamespace
from PySide6.QtCore import QLockFile
from my_video_manager.backup import *
database, archive, directory = map(Path, sys.argv[1:4])
operation = sys.argv[4]
try:
    if operation == 'create': create_backup(database, directory / 'out.zip')
    elif operation == 'automatic': create_automatic_backup(database)
    elif operation == 'request': request_backup_restore(database, archive)
    else:
        lock_path = database.parent / 'acl-test.lock'
        lock = QLockFile(str(lock_path))
        assert lock.tryLock(0)
        try:
            result = apply_pending_backup_restore(database, instance=SimpleNamespace(lock=lock, lock_path=lock_path))
            assert result.status == 'deferred'
            assert '권한' in result.error_message and '사용 중' in result.error_message
            assert '오류 코드 5' in result.error_message
        finally: lock.unlock()
except OSError as error:
    message = backup_error_message(error)
    assert '권한' in message and '오류 코드 5' in message
else:
    assert operation == 'apply', '백업 작업이 거부 ACL을 무시했습니다'
'''
    try:
        subprocess.run(['icacls', str(directory), '/deny', f'{user}:(AD)'], check=True, capture_output=True)
        probe = directory / 'file-creation-allowed'
        probe.write_bytes(b'ok')
        probe.unlink()
        completed = subprocess.run([sys.executable, '-c', script, str(database), str(archive),
                                    str(directory), operation], capture_output=True, timeout=CHILD_READY_TIMEOUT)
        assert completed.returncode == 0, completed.stderr.decode(errors='replace')
    finally:
        subprocess.run(['icacls', str(directory), '/remove:d', user], check=True, capture_output=True)
    assert not list(directory.glob('.backup-*'))
    assert not list(directory.glob('.restore-*'))


class Media:
    def read(self, path):
        return MediaInfo(100, "matroska")

    def capture(self, path, destination, seconds):
        destination.write_bytes(b"thumbnail")


class Transcriber:
    def transcribe(self, path, language, **kwargs):
        return TranscriberResult("en", (TranscriptSegment(0, 3, "hello"),), model="large-v3")


class Translator:
    def translate(self, lines, language, **kwargs):
        return tuple(TranslatedLine(line.id, "안녕하세요") for line in lines)


def open_core(database):
    return AppCore(database=database, media=Media(), clock=lambda: NOW,
                   transcriber=Transcriber(), translator=Translator())


@contextmanager
def ownership(database):
    """시작 경로와 동일한 실제 QLockFile 소유권, 창/IPC는 필요 없다."""
    lock_path = database.parent / "instance.lock"
    lock = QLockFile(str(lock_path))
    lock.setStaleLockTime(0)
    assert lock.tryLock(0)
    try:
        yield SimpleNamespace(lock=lock, lock_path=lock_path)
    finally:
        lock.unlock()


def apply(database):
    with ownership(database) as instance:
        return apply_pending_backup_restore(database, instance=instance)


@pytest.fixture
def core(tmp_path):
    core = open_core(tmp_path / "data" / "library.sqlite3")
    folder = tmp_path / "videos"
    folder.mkdir()
    for number in range(3):
        (folder / f"video-{number}.mkv").write_bytes(f"video-{number}".encode())
    core.add_watched_folder(folder)
    core.scan()
    return core


def populate(core):
    first, second, third = core.videos()
    core.rename_video(first.id, "보존할 제목")
    core.update_series(core.series()[0].id, name="보존할 시리즈", video_ids=(second.id, first.id))
    core.add_video_tag(first.id, "공부")
    core.switch_to(first.id, start=0)
    core.playback.report(20)
    core.execute_highlight_command(core.command_for_key("Insert"))
    highlight, = core.highlights(first.id)
    core.update_highlight(highlight.id, start=20, end=25, note="보존할 메모")
    core.add_highlight_tag(highlight.id, "장면")
    core.playback.end()
    core.start_reel()
    core.playback.report(25)
    core.advance_reel_if_due()
    core.playback.end()
    core.request_subtitles(first.id)
    core.process_next_subtitle()
    core.process_next_translation()
    line, = core.transcript(first.id).lines
    core.edit_transcript_line(first.id, line.id, "reviewed hello")
    core.process_next_translation()
    core.edit_translation_line(first.id, line.id, "검수 번역")
    core.request_subtitles(second.id)
    core.set_auto_subtitle_rule(folder=first.locations[0].path.parent, spoken_language="en")
    core.set_minimum_duration(7)
    keys = {row.command: row.keys for row in core.key_bindings()}
    keys[Command(CommandType.TOGGLE_PAUSE)] = ("Space",)
    core.save_key_bindings(keys)
    core.settings.set("backup.test", {"한글": [1, True]})
    core.dismiss_video(second.id)
    core.exclude_video(third.id)
    return first.id


def public_records(core):
    videos = core.videos() + core.excluded_videos()
    return dict(
        videos=videos, folders=core.watched_folders(), series=core.series(), tags=core.tags(),
        viewings={v.id: core.viewings(v.id) for v in videos},
        highlights=core.all_highlights(), video_tags=core.video_tags_map(),
        highlight_tags={h.id: core.highlight_tags(h.id) for h in core.all_highlights()},
        transcript={v.id: core.transcript(v.id) for v in videos},
        translation={v.id: core.translation(v.id) for v in videos},
        review={v.id: core.review_lines(v.id) for v in videos},
        subtitles=core.subtitle_queue(), translations=core.translation_queue(),
        queue=tuple(item for item in core.subtitle_queue_items() if item.state != "completed"),
        rules=core.auto_subtitle_rules(),
        dismissed=core.dismissed_videos(), keys=core.key_bindings(),
        minimum_duration=core.minimum_duration, setting=core.settings.get("backup.test"),
        revisits={h.id: core.last_highlight_revisited_at(h.id) for h in core.all_highlights()},
    )


class _ReversibleProtector:
    def protect(self, data):
        return bytes(reversed(data))

    def unprotect(self, data):
        return bytes(reversed(data))


@pytest.mark.parametrize("thumbnails", [False, True])
def test_backup_never_contains_api_key(core, tmp_path, thumbnails):
    key = "sk-backup-key-never-archived-1234"
    store = ApiKeyStore(core.database.parent, protector=_ReversibleProtector())
    store.save(key, "https://api.example.com")
    encrypted = store.path.read_bytes()
    archive = core.create_backup(tmp_path / "backup.zip", include_thumbnails=thumbnails).path
    with zipfile.ZipFile(archive) as bundle:
        assert not any("secrets" in name or "api-key" in name for name in bundle.namelist())
        assert thumbnails == any(name.startswith("thumbnails/") for name in bundle.namelist())
        contents = b"".join(bundle.read(name) for name in bundle.namelist())
    assert key.encode() not in contents and encrypted not in contents


@pytest.mark.parametrize("thumbnails", [False, True])
@pytest.mark.parametrize("playing", [False, True])
def test_round_trip_all_public_user_data_and_unsaved_viewing(core, tmp_path, thumbnails, playing):
    video_id = populate(core)
    if playing:
        core.switch_to(video_id, start=30)
        core.playback.report(45)  # 저장 주기가 지나지 않은 메모리 진행분
    expected = public_records(core)
    if playing:
        expected["viewings"][video_id] = tuple(
            replace(v, ended_at=v.updated_at) if v.ended_at is None else v
            for v in expected["viewings"][video_id])
    archive = tmp_path / "backup.zip"
    result = core.create_backup(archive, include_thumbnails=thumbnails)
    assert result.metadata.video_count == 3
    assert result.metadata.db_version == LIBRARY_DB_VERSION
    assert result.metadata.includes_thumbnails == thumbnails
    assert result.snapshot_seconds >= result.max_step_seconds >= 0
    assert core.inspect_backup(archive) == result.metadata
    if playing:
        assert core.playback.session is not None
        core.playback.report(60)
        core.playback.end()
    core.rename_video(video_id, "백업 뒤 바뀐 제목")
    request = core.request_backup_restore(archive)
    assert request.restart_required
    assert "내용 지문" in request.guidance
    assert core.video(video_id).title == "백업 뒤 바뀐 제목"
    assert core.pending_backup_restore() == result.metadata
    archive.unlink()  # 예약은 원본 파일에 의존하지 않는다.
    restored = apply(core.database)
    assert not restored.restart_required
    assert restored.safety_backup in core.automatic_backups()
    assert core.pending_backup_restore() is None
    assert apply(core.database) is None
    reopened = open_core(core.database)
    assert public_records(reopened) == expected


@pytest.mark.parametrize("no_speech", [False, True])
def test_backup_restore_preserves_transcription_model(core, tmp_path, no_speech):
    class ModelTranscriber:
        model = "custom-model"

        def transcribe(self, *args, **kwargs):
            segments = () if no_speech else (TranscriptSegment(0, 1, "hello"),)
            return TranscriberResult("en", segments, model=self.model)

    transcriber = ModelTranscriber()
    core = AppCore(database=core.database, media=Media(), clock=lambda: NOW, transcriber=transcriber)
    video = core.videos()[0]
    core.request_subtitles(video.id)
    assert core.process_next_subtitle().state == "completed"
    expected = core.transcript(video.id)
    archive = core.create_backup(tmp_path / "model.zip").path
    transcriber.model = "replacement-model"
    core.request_subtitles(video.id)
    assert core.process_next_subtitle().state == "completed"
    assert core.transcript(video.id).model == "replacement-model"
    core.request_backup_restore(archive)
    assert apply(core.database).status == "applied"
    restored = open_core(core.database).transcript(video.id)
    assert restored == expected
    assert restored.model == "custom-model"
    assert restored.no_speech is no_speech


def test_bundle_contains_only_requested_data_and_matching_hashes(core, tmp_path):
    for directory in ("models", "translation-temp", "playback-subtitles"):
        (core.database.parent / directory).mkdir()
        (core.database.parent / directory / "private").write_bytes(b"excluded")
    (core.database.parent / "instance.lock").write_bytes(b"not a real lock")
    for include in (False, True):
        archive = tmp_path / f"backup-{include}.zip"
        core.create_backup(archive, include_thumbnails=include)
        with zipfile.ZipFile(archive) as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            assert set(bundle.namelist()) == {*manifest["files"], "manifest.json"}
            assert len(manifest["files"]) == (4 if include else 1)
            for member, digest in manifest["files"].items():
                assert hashlib.sha256(bundle.read(member)).hexdigest() == digest
            assert manifest["application"] == "my-video-manager"
            assert manifest["app_version"]


def rewrite_archive(archive, *, change_manifest=None, change_files=None):
    with zipfile.ZipFile(archive) as bundle:
        files = {name: bundle.read(name) for name in bundle.namelist()}
    manifest = json.loads(files["manifest.json"])
    if change_manifest:
        change_manifest(manifest)
    if change_files:
        change_files(files, manifest)
    files["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, content in files.items():
            bundle.writestr(name, content)


@pytest.mark.parametrize("suffix", [".jpg", ".640.jpg"])
def test_thumbnail_backup_restores_version_and_excludes_temporary_files(core, tmp_path, suffix):
    video = core.videos()[0]
    original = video.thumbnail
    thumbnail = original.with_name("backup-test" + suffix)
    original.rename(thumbnail)
    temporary = thumbnail.with_name("unfinished.tmp.jpg")
    temporary.write_bytes(b"partial")
    with closing(sqlite3.connect(core.database)) as db, db:
        db.execute("UPDATE videos SET thumbnail=? WHERE id=?",
                   ("thumbnails/" + thumbnail.name, video.id))
        # Even an invalid stale DB reference must not archive an in-progress capture.
        db.execute("UPDATE videos SET thumbnail=? WHERE id!=?",
                   ("thumbnails/" + temporary.name, video.id))
    archive = tmp_path / "thumbnails.zip"
    core.create_backup(archive, include_thumbnails=True)
    with zipfile.ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == {"manifest.json", "library.sqlite3",
                                          "thumbnails/" + thumbnail.name}
    inspect_backup(archive)
    thumbnail.write_bytes(b"different current cache")
    core.request_backup_restore(archive)
    assert apply(core.database).status == "applied"
    restored = open_core(core.database).video(video.id).thumbnail
    assert restored.read_bytes() == b"thumbnail"
    assert restored.name.endswith(suffix)
    assert restored.name.endswith(".640.jpg") == (suffix == ".640.jpg")


@pytest.mark.parametrize("member", [
    "thumbnails/../outside.640.jpg", "thumbnails/nested/x.640.jpg",
    "thumbnails/x.tmp.jpg", "thumbnails/x.1280.jpg", "thumbnails/x.640.jpg/extra",
    "thumbnails/x.640.jpg",
])
def test_versioned_thumbnail_validation_rejects_unsafe_paths_and_bad_hashes(core, tmp_path, member):
    archive = tmp_path / "invalid-thumbnail.zip"
    core.create_backup(archive)
    def inject(files, manifest):
        files[member] = b"thumbnail"
        manifest["includes_thumbnails"] = True
        manifest["files"][member] = hashlib.sha256(
            b"wrong" if member == "thumbnails/x.640.jpg" else files[member]).hexdigest()
    rewrite_archive(archive, change_files=inject)
    with pytest.raises(BackupError):
        inspect_backup(archive)


@pytest.mark.parametrize("damage", [
    "not_zip", "foreign_app", "future_version", "bad_hash", "missing_db", "bad_db",
    "metadata_count", "bad_date", "path_traversal", "extra_file", "duplicate", "bad_json",
])
def test_rejects_invalid_backup_without_changing_data_or_pending_request(core, tmp_path, damage):
    archive = tmp_path / "backup.zip"
    core.create_backup(archive)
    core.request_backup_restore(archive)
    pending_before = core.pending_backup_restore()
    before = core.database.read_bytes()
    if damage == "not_zip":
        archive.write_bytes(b"broken")
    elif damage == "foreign_app":
        rewrite_archive(archive, change_manifest=lambda m: m.update(application="other"))
    elif damage == "future_version":
        rewrite_archive(archive, change_manifest=lambda m: m.update(db_version=999))
    elif damage == "bad_hash":
        rewrite_archive(archive, change_manifest=lambda m: m["files"].update({"library.sqlite3": "0" * 64}))
    elif damage == "missing_db":
        rewrite_archive(archive, change_files=lambda f, m: f.pop("library.sqlite3"))
    elif damage == "bad_db":
        def bad_db(files, manifest):
            files["library.sqlite3"] = b"not SQLite"
            manifest["files"]["library.sqlite3"] = hashlib.sha256(b"not SQLite").hexdigest()
        rewrite_archive(archive, change_files=bad_db)
    elif damage == "metadata_count":
        rewrite_archive(archive, change_manifest=lambda m: m.update(video_count=999))
    elif damage == "bad_date":
        rewrite_archive(archive, change_manifest=lambda m: m.update(created_at="bad"))
    elif damage == "path_traversal":
        def traversal(files, manifest):
            files["../outside"] = b"bad"
            manifest["files"]["../outside"] = hashlib.sha256(b"bad").hexdigest()
            manifest["includes_thumbnails"] = True
        rewrite_archive(archive, change_files=traversal)
    elif damage == "extra_file":
        rewrite_archive(archive, change_files=lambda f, m: f.update({"models/model": b"bad"}))
    elif damage == "duplicate":
        with pytest.warns(UserWarning), zipfile.ZipFile(archive, "a") as bundle:
            bundle.writestr("library.sqlite3", b"bad")
    else:
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("manifest.json", "[")
    for action in (core.inspect_backup, core.request_backup_restore):
        with pytest.raises(BackupError):
            action(archive)
    assert core.database.read_bytes() == before
    assert core.pending_backup_restore() == pending_before
    assert not (tmp_path / "outside").exists()


def test_revalidates_pending_request_at_startup(core, tmp_path):
    archive = tmp_path / "backup.zip"
    core.create_backup(archive)
    core.request_backup_restore(archive)
    pending, = core.database.parent.glob("*.restore-pending.zip")
    pending.write_bytes(b"corrupted after request")
    core.close()
    before = core.database.read_bytes()
    assert apply(core.database).status == "rejected"
    assert core.database.read_bytes() == before
    assert core.automatic_backups() == ()


def corrupt_deflate(archive, member):
    with zipfile.ZipFile(archive) as bundle:
        entry = bundle.getinfo(member)
        assert entry.compress_type == zipfile.ZIP_DEFLATED
    with archive.open('r+b') as stream:
        stream.seek(entry.header_offset + 26)
        lengths = stream.read(4)
        offset = stream.tell() + int.from_bytes(lengths[:2], 'little') + int.from_bytes(lengths[2:], 'little')
        stream.seek(offset)
        # 첫 블록의 BTYPE을 예약 값 11로 바꾼다. ZIP 목록은 여전히 읽을 수 있다.
        stream.write(b'\x07')


@pytest.mark.parametrize("member", ["manifest.json", "library.sqlite3"])
def test_corrupt_compressed_backup_is_rejected_once(core, member):
    archive = create_automatic_backup(core.database).path
    core.request_backup_restore(archive)
    pending, = core.database.parent.glob('*.restore-pending.zip')
    corrupt_deflate(pending, member)
    core.close()
    before = core.database.read_bytes()
    result = apply(core.database)
    assert result.status == 'rejected' and result.error_kind == 'invalid_backup'
    assert not pending.exists() and result.rejected_path.is_file()
    assert apply(core.database) is None
    assert core.database.read_bytes() == before


def test_one_broken_manifest_does_not_hide_other_automatic_backups(core):
    good = create_automatic_backup(core.database)
    bad = create_automatic_backup(core.database)
    corrupt_deflate(bad.path, 'manifest.json')
    rows = {entry.path: entry for entry in core.backup_inventory().automatic}
    assert rows[str(bad.path)].error
    assert not rows[str(good.path)].error and rows[str(good.path)].created_at == good.metadata.created_at
    with pytest.raises(BackupError):
        core.inspect_backup(bad.path)


def test_thumbnail_manifest_can_grow_with_real_zip_entries(core):
    archive = create_automatic_backup(core.database).path
    with zipfile.ZipFile(archive) as bundle:
        database = bundle.read('library.sqlite3')
        manifest = json.loads(bundle.read('manifest.json'))
    manifest['includes_thumbnails'] = True
    digest = hashlib.sha256(b'jpg').hexdigest()
    with zipfile.ZipFile(archive, 'w') as bundle:
        bundle.writestr('library.sqlite3', database)
        for index in range(7200):
            name = f'thumbnails/{index:064x}.640.jpg'
            bundle.writestr(name, b'jpg')
            manifest['files'][name] = digest
        bundle.writestr('manifest.json', json.dumps(manifest))
        assert bundle.getinfo('manifest.json').file_size > 1024 * 1024
    row, = core.backup_inventory().automatic
    assert not row.error and row.created_at == manifest['created_at']
    # 큰 목록과 무관한 메타데이터에는 기존 크기 제한을 유지한다.
    rewrite_archive(archive, change_manifest=lambda data: data.update(padding='x' * (1024 * 1024)))
    with pytest.raises(BackupError, match='메타데이터가 너무'):
        inspect_backup(archive)


def test_restore_relinks_all_thumbnail_collisions_without_overwriting_current_files(core, tmp_path):
    videos = core.videos()
    for video in videos:
        video.thumbnail.write_bytes(f'backup-{video.id}'.encode())
    archive = tmp_path / '여러 썸네일.zip'
    core.create_backup(archive, include_thumbnails=True)
    for video in videos[:2]:
        video.thumbnail.write_bytes(b'new')
    core.request_backup_restore(archive)
    assert apply(core.database).status == 'applied'

    restored = open_core(core.database)
    for video in videos:
        result = restored.video(video.id).thumbnail
        assert result.read_bytes() == f'backup-{video.id}'.encode()
        if video in videos[:2]:
            assert result != video.thumbnail and video.thumbnail.read_bytes() == b'new'
        else:
            assert result == video.thumbnail


def test_backup_does_not_include_unrestorable_oversize_cache(core):
    thumbnail = core.videos()[0].thumbnail
    with thumbnail.open('wb') as output:
        output.truncate(8 * 1024 * 1024 + 1)
    archive = create_automatic_backup(core.database, include_thumbnails=True)
    assert inspect_backup(archive.path) == archive.metadata
    with zipfile.ZipFile(archive.path) as bundle:
        assert 'thumbnails/' + thumbnail.name not in bundle.namelist()
        assert len([name for name in bundle.namelist() if name.startswith('thumbnails/')]) == 2
    assert thumbnail.stat().st_size == 8 * 1024 * 1024 + 1


def test_newer_database_backup_rejects_preview_and_schedule_preserving_pending(core, tmp_path):
    from my_video_manager.library import LIBRARY_DB_VERSION

    current = core.create_backup(tmp_path / 'current.zip').path
    core.request_backup_restore(current)
    pending_before = core.pending_backup_restore()
    before = core.database.read_bytes()
    future_db = tmp_path / 'future.sqlite3'
    with closing(sqlite3.connect(core.database)) as source, closing(sqlite3.connect(future_db)) as target:
        source.backup(target)
        target.execute(f'PRAGMA user_version={LIBRARY_DB_VERSION + 1}')
    future = create_backup(future_db, tmp_path / 'future.zip').path
    for operation in (core.inspect_backup, core.request_backup_restore):
        with pytest.raises(BackupError, match='더 최신 DB 버전.*업데이트'):
            operation(future)
    assert core.database.read_bytes() == before
    assert core.pending_backup_restore() == pending_before


def test_cancel_backup_restore_and_require_correct_instance_ownership(core, tmp_path):
    archive = tmp_path / "backup.zip"
    core.create_backup(archive)
    core.request_backup_restore(archive)
    lock = QLockFile(str(core.database.parent / "instance.lock"))
    fake = SimpleNamespace(lock=lock, lock_path=core.database.parent / "instance.lock")
    with pytest.raises(RuntimeError, match="잠금"):
        apply_pending_backup_restore(core.database, instance=fake)
    other = tmp_path / "other"
    other.mkdir()
    with ownership(other / "library.sqlite3") as instance, pytest.raises(RuntimeError, match="잠금"):
        apply_pending_backup_restore(core.database, instance=instance)
    core.cancel_backup_restore()
    core.cancel_backup_restore()
    assert core.pending_backup_restore() is None
    assert apply(core.database) is None


@pytest.mark.parametrize("failure", ["replace", "disk_full_backup", "disk_full_prepare"])
def test_restore_failure_leaves_original_database_and_thumbnails(core, tmp_path, monkeypatch, failure):
    archive = tmp_path / "backup.zip"
    core.create_backup(archive, include_thumbnails=True)
    video = core.videos()[0]
    core.rename_video(video.id, "원래 상태")
    video.thumbnail.write_bytes(b"current thumbnail")
    core.request_backup_restore(archive)
    before = public_records(core)
    thumbnails_before = {p.name: p.read_bytes() for p in video.thumbnail.parent.iterdir()}
    replace_file, copy_file = os.replace, __import__("shutil").copyfileobj

    def fail_replace(source, target):
        if ((failure == "replace" and Path(target) == core.database)
                or (failure == "disk_full_backup" and Path(target).parent.name == "backups")):
            raise OSError(errno.ENOSPC if failure == "disk_full_backup" else errno.EACCES, "injected")
        return replace_file(source, target)

    def fail_copy(*args, **kwargs):
        raise OSError(errno.ENOSPC, "injected full disk")

    monkeypatch.setattr(os, "replace", fail_replace)
    if failure == "disk_full_prepare":
        monkeypatch.setattr("shutil.copyfileobj", fail_copy)
    result = apply(core.database)
    assert result.status == "deferred"
    assert result.error_kind in ("file_in_use", "disk_full")
    monkeypatch.setattr("shutil.copyfileobj", copy_file)
    assert public_records(core) == before
    assert {p.name: p.read_bytes() for p in video.thumbnail.parent.iterdir()} == thumbnails_before
    assert core.pending_backup_restore() is not None
    if failure == "replace":
        assert len(core.automatic_backups()) == 1
    monkeypatch.setattr(os, "replace", replace_file)
    apply(core.database)
    reopened = open_core(core.database)
    assert reopened.video(video.id).title == video.title
    assert reopened.video(video.id).thumbnail.read_bytes() == b"thumbnail"


def test_backup_failure_preserves_existing_destination(core, tmp_path, monkeypatch):
    archive = tmp_path / "backup.zip"
    core.create_backup(archive)
    original = archive.read_bytes()

    def full_disk(*args, **kwargs):
        raise OSError(errno.ENOSPC, "injected full disk")

    monkeypatch.setattr(zipfile.ZipFile, "write", full_disk)
    with pytest.raises(OSError):
        core.create_backup(archive)
    assert archive.read_bytes() == original
    assert not list(tmp_path.glob(".backup-*"))


def test_missing_locations_reconnect_by_fingerprint_on_other_pc(core, tmp_path):
    video_id = populate(core)
    video = core.video(video_id)
    archive = tmp_path / "backup.zip"
    core.create_backup(archive, include_thumbnails=True)
    new_folder = tmp_path / "new-pc-videos"
    video.locations[0].path.parent.rename(new_folder)
    target = open_core(tmp_path / "new-pc-data" / "library.sqlite3")
    target.request_backup_restore(archive)
    result = apply(target.database)
    target = open_core(target.database)
    assert all(v.missing for v in target.videos() + target.excluded_videos())
    assert target.video(video_id).thumbnail.read_bytes() == b"thumbnail"
    target.add_watched_folder(new_folder)
    assert target.scan().added == 0
    assert target.video(video_id).fingerprint == video.fingerprint
    assert not target.video(video_id).missing
    assert target.video_tags(video_id) == core.video_tags(video_id)
    assert target.highlights(video_id) == core.highlights(video_id)
    assert target.viewings(video_id) == core.viewings(video_id)
    assert target.transcript(video_id) == core.transcript(video_id)
    assert "감시 폴더" in result.guidance and "다시 검사" in result.guidance


@pytest.mark.parametrize("old_version", [0, 1])
def test_old_backup_is_migrated_before_replacement(core, tmp_path, old_version):
    from test_library import legacy_database
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    database, path = legacy_database(old_dir, old_version)
    archive = tmp_path / "legacy.zip"
    create_backup(database, archive)
    core.request_backup_restore(archive)
    apply(core.database)
    reopened = open_core(core.database)
    assert reopened.video(42).title == "옛 제목"
    assert reopened.highlights(42)[0].note.text == "옛 메모"
    assert reopened.video_tags(42)[0].name == "옛 태그"
    assert reopened.transcript(42).lines[0].text == "old words"
    assert reopened.viewing_status(42).finished
    assert reopened.inspect_backup(reopened.create_backup(tmp_path / "new.zip").path).db_version == LIBRARY_DB_VERSION


def test_linked_automatic_backup_directory_preserves_existing_backups(core, tmp_path, make_directory_link):
    outside = tmp_path / 'old-library-backups'
    outside.mkdir()
    make_directory_link(core.database.parent / 'backups', outside)
    previous = []
    for i in range(AUTO_BACKUP_KEEP):
        name = f'auto-20260101T000000000000Z-{i:032x}.zip'
        previous.append(core.create_backup(outside / name).path)
    new = create_automatic_backup(core.database)
    assert new.path.exists()
    assert all(path.exists() for path in previous)


def test_automatic_retention_keeps_latest_five_and_never_removes_manual_zip(core):
    directory = core.database.parent / "backups"
    directory.mkdir()
    manual = core.create_backup(directory / "auto-manual.zip").path
    results = [create_automatic_backup(core.database) for _ in range(AUTO_BACKUP_KEEP + 2)]
    assert core.automatic_backups() == tuple(result.path for result in reversed(results[-AUTO_BACKUP_KEEP:]))
    assert manual.exists()
    assert all(core.inspect_backup(path).db_version == LIBRARY_DB_VERSION for path in core.automatic_backups())


def test_v2_backup_restores_records_and_upgrades_before_reopening(core, tmp_path):
    from legacy_schema import replace_with_frozen

    video = core.videos()[0]
    core.add_video_tag(video.id, 'v2 기록')
    replace_with_frozen(core.database, 2)
    archive = create_backup(core.database, tmp_path / 'v2.zip').path
    upgraded = open_core(core.database)
    upgraded.rename_video(video.id, 'v3에서 바꾼 제목')
    upgraded.request_backup_restore(archive)
    assert upgraded.pending_backup_restore().db_version == 2
    assert upgraded.video(video.id).title == 'v3에서 바꾼 제목'

    result = apply(core.database)
    assert result.status == 'applied' and result.metadata.db_version == 2
    # 시작 경로는 임시 DB의 이전이 성공해야 교체한다. AppCore를 열기 전부터 현재 버전이다.
    with closing(sqlite3.connect(core.database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == LIBRARY_DB_VERSION
    reopened = open_core(core.database)
    assert reopened.video(video.id).title == video.title
    assert reopened.video_tags(video.id)[0].name == 'v2 기록'
    assert reopened.video(video.id).width is None
    assert reopened.statistics_dashboard(30).inventory.resolution_pending_count == len(reopened.videos())
    assert reopened.pending_backup_restore() is None
    assert inspect_backup(result.safety_backup).db_version == LIBRARY_DB_VERSION


def test_fake_next_migration_backs_up_before_ddl_and_survives_rollback(core):
    # 다음 버전의 실패하는 가짜 이전으로 공개 연결 지점을 검증한다.
    with closing(sqlite3.connect(core.database)) as db:
        saved = backup_before_migration(db, LIBRARY_DB_VERSION + 1)
        assert saved.metadata.db_version == LIBRARY_DB_VERSION
        with zipfile.ZipFile(saved.path) as archive:
            assert json.loads(archive.read('manifest.json'))['reason'] == 'before_migration'
        with pytest.raises(RuntimeError), db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE videos ADD COLUMN fake_migration TEXT")
            db.execute(f"PRAGMA user_version={LIBRARY_DB_VERSION + 1}")
            raise RuntimeError("fake migration failure")
        assert db.execute("PRAGMA user_version").fetchone()[0] == LIBRARY_DB_VERSION
    assert core.inspect_backup(saved.path).db_version == LIBRARY_DB_VERSION
    assert open_core(core.database).videos() == core.videos()
    with closing(sqlite3.connect(core.database)) as db:
        assert backup_before_migration(db, 2) is None


def test_real_migration_calls_backup_before_transaction_and_aborts_if_backup_fails(tmp_path, monkeypatch):
    from test_library import legacy_database
    database, _ = legacy_database(tmp_path, 1)
    before = database.read_bytes()

    def fail_backup(*args, **kwargs):
        raise OSError(errno.ENOSPC, "injected full disk")

    monkeypatch.setattr("my_video_manager.backup.create_automatic_backup", fail_backup)
    with closing(sqlite3.connect(database)) as db, pytest.raises(OSError):
        migrate_library(db)
    assert database.read_bytes() == before


def test_wal_snapshot_and_restore_include_committed_wal(core, tmp_path):
    archive = tmp_path / "wal.zip"
    with closing(sqlite3.connect(core.database)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("SELECT count(*) FROM videos").fetchone()
        core.rename_video(core.videos()[0].id, "WAL에 저장한 제목")
        assert Path(str(core.database) + "-wal").exists()
        core.create_backup(archive)
    core.rename_video(core.videos()[0].id, "백업 뒤 제목")
    core.request_backup_restore(archive)
    apply(core.database)
    assert "WAL에 저장한 제목" in {v.title for v in open_core(core.database).videos()}


def test_backup_allows_viewing_and_subtitle_writes_while_copying(core, tmp_path):
    core.settings.set("large-fixture", "x" * (4 * 1024 * 1024))
    video_id = core.videos()[0].id
    core.switch_to(video_id, start=0)
    core.request_subtitles(video_id)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(core.create_backup, tmp_path / "concurrent.zip")
        core.process_next_subtitle()
        for position in range(1, 11):
            core.playback.report(position)
            core.settings.set("concurrent-write", position)
            time.sleep(0.002)
        try:
            result = future.result(timeout=10)
        except BackupBusyError as error:
            # 쓰기 빈도가 복사보다 높으면 이제 명확히 중단한다. 쓰기가
            # 멎은 뒤 재시도는 성공하며, 시청/자막 작업은 계속 보존된다.
            assert error.reason == "source_changed"
            assert error.restart_count == MAX_BACKUP_RESTARTS
            result = core.create_backup(tmp_path / "concurrent.zip")
    assert core.transcript(video_id).lines[0].text == "hello"
    assert core.viewings(video_id)[-1].last_position == 10
    assert core.settings.get("concurrent-write") == 10
    assert core.inspect_backup(result.path).video_count == 3


def test_failed_staged_migration_does_not_touch_current_library(core, tmp_path, monkeypatch):
    archive = tmp_path / "backup.zip"
    core.create_backup(archive)
    core.request_backup_restore(archive)
    core.close()
    before = core.database.read_bytes()

    def fail_migration(db, **kwargs):
        raise RuntimeError("migration failed")

    monkeypatch.setattr("my_video_manager.library.migrate_library", fail_migration)
    result = apply(core.database)
    assert result.status == "rejected"
    assert "이전" in result.error_message
    assert core.database.read_bytes() == before
    assert core.pending_backup_restore() is None


def test_post_commit_cleanup_failure_never_reapplies_restore(core, tmp_path, monkeypatch):
    archive = tmp_path / "backup.zip"
    core.create_backup(archive)
    core.request_backup_restore(archive)
    original_unlink = Path.unlink

    def fail_cleanup(path, *args, **kwargs):
        if path.name.endswith(".applying"):
            raise PermissionError("injected cleanup failure")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_cleanup)
    assert apply(core.database).restart_required is False
    reopened = open_core(core.database)
    video_id = reopened.videos()[0].id
    reopened.rename_video(video_id, "되돌리기 이후 새 기록")
    assert apply(core.database) is None
    assert open_core(core.database).video(video_id).title == "되돌리기 이후 새 기록"


def test_review_corrupt_request_does_not_block_startup(core, tmp_path):
    core.create_backup(tmp_path / "backup.zip")
    core.request_backup_restore(tmp_path / "backup.zip")
    pending, = core.database.parent.glob("*.restore-pending.zip")
    pending.write_bytes(b"corrupt")
    before = public_records(core)
    result = apply(core.database)
    assert result.status == "rejected"
    assert not pending.exists()
    assert list(core.database.parent.glob("*.rejected"))
    assert public_records(open_core(core.database)) == before
    assert apply(core.database) is None


def test_review_locked_old_backup_does_not_block_new_backup(core, monkeypatch):
    for _ in range(AUTO_BACKUP_KEEP):
        create_automatic_backup(core.database)
    oldest = core.automatic_backups()[-1]
    unlink = Path.unlink

    def locked(path, *args, **kwargs):
        if path == oldest:
            raise PermissionError("archive in use")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    latest = create_automatic_backup(core.database)
    assert latest.path.is_file()
    assert oldest.exists()
    monkeypatch.setattr(Path, "unlink", unlink)
    create_automatic_backup(core.database)
    assert not oldest.exists()
    assert len(core.automatic_backups()) == AUTO_BACKUP_KEEP


@pytest.mark.parametrize("failure", ["corrupt", "migration", "disk_full", "damaged_and_full"])
def test_main_opens_current_library_after_failed_backup_restore(core, tmp_path, monkeypatch, failure):
    """실제 main → 복원 → AppCore 시작 순서. 화면/엔진 대신 관찰용 경계만 주입한다."""
    import sys
    from PySide6 import QtWidgets
    from my_video_manager import __main__, adapters, single_instance, theme, transcription, translation_cli, ui
    # 시작 경로는 app.ico로 QIcon을 만든다. 실제 앱처럼 Qt 앱 인스턴스가 먼저 있어야 한다.
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    archive = core.create_backup(tmp_path / "backup.zip").path
    core.request_backup_restore(archive)
    video_id = core.videos()[0].id
    core.rename_video(video_id, "지금 라이브러리")
    expected = public_records(core)
    # 앱이 끝난 뒤 다시 시작하는 순서다. 열어 둔 연결이 없어야 DB 파일을 직접 망가뜨릴 수 있다.
    core.close()
    if failure == "corrupt":
        pending, = core.database.parent.glob("*.restore-pending.zip")
        pending.write_bytes(b"bad")
    elif failure == "migration":
        real_migration = migrate_library
        def fail_staging(db, **kwargs):
            if kwargs.get("before_upgrade"):
                raise RuntimeError("invalid migration")
            return real_migration(db, **kwargs)
        monkeypatch.setattr("my_video_manager.library.migrate_library", fail_staging)
    elif failure == "disk_full":
        def full_disk(*args, **kwargs):
            raise OSError(errno.ENOSPC, "disk full")
        monkeypatch.setattr("shutil.copyfileobj", full_disk)
    else:
        # 정상 예약의 추출은 되지만 현재 손상 DB의 안전용 원시 복사는 공간 부족이다.
        import shutil
        real_copy = shutil.copyfile
        def full_raw_copy(source, target, *args, **kwargs):
            if Path(source) == core.database:
                raise OSError(errno.ENOSPC, "disk full")
            return real_copy(source, target, *args, **kwargs)
        monkeypatch.setattr(shutil, "copyfile", full_raw_copy)
        core.database.write_bytes(b"damaged header")

    class Signal:
        def __init__(self):
            self.callbacks = []
        def connect(self, callback):
            self.callbacks.append(callback)

    class Application:
        def __init__(self, *args):
            self.aboutToQuit = Signal()
        def setWindowIcon(self, icon):
            pass
        def setQuitOnLastWindowClosed(self, value):
            pass
        def property(self, name):
            return None
        def exec(self):
            for callback in self.aboutToQuit.callbacks:
                callback()
            return 0

    class Instance:
        def __init__(self, directory, parent):
            self.lock_path = directory / "instance.lock"
            self.lock = QLockFile(str(self.lock_path))
            self.activated = Signal()
        def start(self):
            return self.lock.tryLock(0)
        def close(self):
            self.lock.unlock()

    started = []
    class Window:
        def __init__(self, opened):
            started.append(opened)
            self.tray = SimpleNamespace(open=lambda: None)
        def show(self):
            pass

    monkeypatch.setattr(sys, "argv", ["my-video-manager", "--data-dir", str(core.database.parent)])
    monkeypatch.setattr(QtWidgets, "QApplication", Application)
    monkeypatch.setattr(theme, "apply_theme", lambda app: None)
    monkeypatch.setattr(single_instance, "SingleInstance", Instance)
    monkeypatch.setattr(ui, "MainWindow", Window)
    monkeypatch.setattr(adapters, "FFmpegMediaReader", Media)
    monkeypatch.setattr(transcription, "FasterWhisperTranscriber", lambda path: Transcriber())
    monkeypatch.setattr(translation_cli, "SubscriptionCLITranslator", lambda path: Translator())
    errors = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical", lambda *args: errors.append(args))
    from my_video_manager import backup_recovery
    recovery_messages = []
    class Recovery:
        def __init__(self, database, result, error):
            recovery_messages.append(result.error_message + '\n' + result.guidance + '\n' + str(error))
        def exec(self):
            return 0
        def deleteLater(self):
            pass
    monkeypatch.setattr(backup_recovery, 'BackupRecoveryDialog', Recovery)
    for attempt in range(2):
        if failure == "damaged_and_full":
            assert __main__.main() == 1
            assert started == []
            assert core.database.read_bytes() == b"damaged header"
            assert core.pending_backup_restore() is not None
            message = recovery_messages[-1]
            assert "디스크 공간을 확보한 뒤 다시 시작하면 예약된 백업 복원이 적용" in message
            assert str(core.database.with_name(core.database.name + ".restore-pending.zip")) in message
            assert "[Errno" not in message
            assert "file is not a database" in message
            continue
        assert __main__.main() == 0
        assert public_records(started[-1]) == expected
        state = started[-1].backup_restore_status()
        if failure == "disk_full":
            assert state.status == "deferred" and state.error_kind == "disk_full"
        elif attempt == 0:
            assert state.status == "rejected"
        else:
            assert state is None
    if failure == "damaged_and_full":
        assert len(recovery_messages) == 2 and not errors
        monkeypatch.setattr(shutil, "copyfile", real_copy)
        assert __main__.main() == 0
        assert started[-1].backup_restore_status().status == "applied"
        assert len(recovery_messages) == 2 and not errors
        return
    assert errors == []
    if failure == "disk_full":
        started[-1].cancel_backup_restore()
        assert started[-1].backup_restore_status() is None
        assert started[-1].pending_backup_restore() is None


@pytest.mark.parametrize("operation", ["restore", "migration"])
def test_retention_failure_does_not_block_restore_or_migration(core, tmp_path, monkeypatch, operation):
    for _ in range(AUTO_BACKUP_KEEP):
        create_automatic_backup(core.database)
    oldest = core.automatic_backups()[-1]
    unlink = Path.unlink
    def locked(path, *args, **kwargs):
        if path == oldest:
            raise PermissionError("old backup open")
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", locked)
    if operation == "restore":
        core.request_backup_restore(core.create_backup(tmp_path / "restore.zip").path)
        assert apply(core.database).status == "applied"
    else:
        from test_library import legacy_database
        legacy = tmp_path / "legacy"
        legacy.mkdir()
        database, _ = legacy_database(legacy, 1)
        # 이전 대상과 같은 데이터 폴더의 보존 목록을 사용한다.
        core.close()
        os.replace(database, core.database)
        reopened = open_core(core.database)
        assert reopened.video(42).title == "옛 제목"
        assert inspect_backup(reopened.automatic_backups()[0]).db_version == 1
    assert oldest.exists()


def test_successful_legacy_migration_has_one_pre_upgrade_backup(tmp_path):
    from test_library import legacy_database
    database, _ = legacy_database(tmp_path, 1)
    core = open_core(database)
    saved, = core.automatic_backups()
    assert core.inspect_backup(saved).db_version == 1
    assert core.video(42).title == "옛 제목"
    assert open_core(database).automatic_backups() == (saved,)


def test_automatic_backup_disk_full_is_actionable_and_still_blocks_migration(tmp_path, monkeypatch):
    from test_library import legacy_database
    database, _ = legacy_database(tmp_path, 1)
    def full_disk(*args, **kwargs):
        raise OSError(errno.ENOSPC, "disk full")
    monkeypatch.setattr(zipfile.ZipFile, "write", full_disk)
    with pytest.raises(BackupStorageError) as caught:
        open_core(database)
    assert caught.value.kind == "disk_full"
    assert "공간" in str(caught.value)
    # AppCore가 settings 테이블을 준비하는 기존 시작 동작 외 이전은 실행되지 않는다.
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT title FROM videos WHERE id=42").fetchone()[0] == "옛 제목"


def test_repeated_source_writes_fail_with_count_and_guidance(core, tmp_path, monkeypatch):
    core.settings.set("large-fixture", "x" * (4 * 1024 * 1024))
    archive = core.create_backup(tmp_path / "backup.zip").path
    original = archive.read_bytes()
    connect = sqlite3.connect
    class UpdatingSource(sqlite3.Connection):
        def backup(self, target, *, progress, **kwargs):
            steps = 0
            def progress_and_write(status, remaining, total):
                nonlocal steps
                progress(status, remaining, total)
                steps += 1
                if status == sqlite3.SQLITE_OK and steps % 2 == 0:
                    core.settings.set("force-restart", steps)
            return super().backup(target, progress=progress_and_write, **kwargs)
    def instrument(database, *args, **kwargs):
        if str(database).startswith(core.database.as_uri()) and kwargs.get("uri"):
            kwargs["factory"] = UpdatingSource
        return connect(database, *args, **kwargs)
    monkeypatch.setattr(sqlite3, "connect", instrument)
    with pytest.raises(BackupBusyError) as caught:
        core.create_backup(archive)
    assert caught.value.restart_count == MAX_BACKUP_RESTARTS
    assert caught.value.reason == "source_changed"
    assert "재생" in str(caught.value) and "다시 시도" in str(caught.value)
    assert archive.read_bytes() == original


@pytest.mark.parametrize("invalid", ["case_collision", "thumbnail_too_large", "insufficient_space"])
def test_extract_preflight_rejects_before_writing_members(core, tmp_path, monkeypatch, invalid):
    archive = core.create_backup(tmp_path / "backup.zip").path
    if invalid == "case_collision":
        def add_twins(files, manifest):
            manifest["includes_thumbnails"] = True
            for name in ("thumbnails/x.jpg", "thumbnails/X.jpg"):
                files[name] = name.encode()
                manifest["files"][name] = hashlib.sha256(files[name]).hexdigest()
        rewrite_archive(archive, change_files=add_twins)
    elif invalid == "thumbnail_too_large":
        def oversized(files, manifest):
            manifest["includes_thumbnails"] = True
            files["thumbnails/large.jpg"] = b"x" * (8 * 1024 * 1024 + 1)
            manifest["files"]["thumbnails/large.jpg"] = hashlib.sha256(files["thumbnails/large.jpg"]).hexdigest()
        rewrite_archive(archive, change_files=oversized)
    else:
        monkeypatch.setattr("shutil.disk_usage", lambda path: SimpleNamespace(free=1))
    def must_not_extract(*args, **kwargs):
        pytest.fail("preflight must reject before extracting")
    monkeypatch.setattr("shutil.copyfileobj", must_not_extract)
    with pytest.raises(BackupStorageError if invalid == "insufficient_space" else BackupError):
        core.inspect_backup(archive)


def test_offline_drive_location_is_missing_and_guidance_explains_exception(core, tmp_path):
    video = core.videos()[0]
    archive = core.create_backup(tmp_path / "backup.zip").path
    video.locations[0].path.unlink()
    core.request_backup_restore(archive)
    result = apply(core.database)
    assert open_core(core.database).video(video.id).missing
    assert "외장 드라이브" in result.guidance
    assert "다시 검사" in result.guidance


@pytest.mark.parametrize('prefix', ['.restore-', '.restore-request-'])
def test_startup_cleans_only_old_internal_restore_artifacts(core, prefix):
    directory = core.database.parent
    stale = directory / (prefix + 'a' * 32)
    stale.mkdir()
    (stale / "partial.sqlite3").write_bytes(b"temporary")
    applying = directory / "library.sqlite3.restore-pending.zip.applying"
    applying.write_bytes(b"consumed request")
    fresh = directory / (prefix + 'b' * 32)
    fresh.mkdir()
    rejected = directory / "library.sqlite3.restore-pending.zip.saved.rejected"
    rejected.write_bytes(b"keep rejected backup")
    unrelated = directory / '.restore-old'
    unrelated.mkdir()
    (unrelated / 'notes').write_bytes(b'notes')
    unrelated_file = directory / (prefix + 'c' * 32)
    unrelated_file.write_bytes(b'keep')
    for path in (stale, applying, rejected, unrelated, unrelated_file):
        os.utime(path, (0, 0))
    assert apply(core.database) is None
    assert not stale.exists() and not applying.exists()
    assert fresh.exists() and rejected.exists()
    assert (unrelated / 'notes').read_bytes() == b'notes'
    assert unrelated_file.read_bytes() == b'keep'


@pytest.mark.skipif(sys.platform != "win32", reason="열린 파일의 삭제를 막는 Windows 파일 잠금")
def test_open_delete_journal_database_defers_restore_with_actionable_error(core, tmp_path):
    archive = core.create_backup(tmp_path / "backup.zip").path
    core.request_backup_restore(archive)
    expected = public_records(core)
    core.close()
    with closing(sqlite3.connect(core.database)) as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        writer.execute("BEGIN IMMEDIATE")
        result = apply(core.database)
        assert result.status == "deferred"
        assert result.error_kind == "file_in_use"
        assert "사용" in result.error_message
        assert not result.error_message.startswith("[Errno")
        assert apply(core.database).status == "deferred"
        assert core.automatic_backups() == ()
        writer.rollback()
    assert public_records(open_core(core.database)) == expected
    assert core.pending_backup_restore() is not None
    assert apply(core.database).status == "applied"


@pytest.mark.parametrize("damage", ["index", "header"])
def test_valid_backup_restores_damaged_current_database(core, tmp_path, damage):
    expected = public_records(core)
    core.request_backup_restore(core.create_backup(tmp_path / "healthy.zip").path)
    core.close()
    with closing(sqlite3.connect(core.database)) as db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        root = db.execute("SELECT rootpage FROM sqlite_master WHERE name='locations_video_id'").fetchone()[0]
    with core.database.open("r+b") as stream:
        stream.seek((root - 1) * page_size if damage == "index" else 0)
        stream.write(b"broken database!")
    original = core.database.read_bytes()
    sidecars = {}
    if damage == "header":
        # 원시 보존은 SQLite가 열 수 없는 DB의 동반 파일도 빠뜨리지 않는다.
        for suffix in ("-wal", "-journal"):
            path = Path(str(core.database) + suffix)
            sidecars[suffix] = ("damaged" + suffix).encode()
            path.write_bytes(sidecars[suffix])
    result = apply(core.database)
    assert result.status == "applied"
    assert result.safety_backup.name.startswith("damaged-")
    assert result.safety_backup.read_bytes() == original
    for suffix, contents in sidecars.items():
        assert Path(str(result.safety_backup) + suffix).read_bytes() == contents
        assert not Path(str(core.database) + suffix).exists()
    # 다시 연 코어는 WAL 파일을 새로 만들므로 손상된 동반 파일이 치워졌는지 본 뒤에 연다.
    assert public_records(open_core(core.database)) == expected
    assert core.pending_backup_restore() is None
    assert apply(core.database) is None
    for _ in range(AUTO_BACKUP_KEEP + 1):
        create_automatic_backup(core.database)
    assert len(core.automatic_backups()) == AUTO_BACKUP_KEEP
    assert result.safety_backup.read_bytes() == original


@pytest.mark.parametrize("failure", ["raw_copy", "wal_copy", "journal_copy", "sidecar_move", "database_replace"])
def test_damaged_database_restore_failure_keeps_original_and_pending(core, tmp_path, monkeypatch, failure):
    expected = public_records(core)
    core.request_backup_restore(core.create_backup(tmp_path / "healthy.zip").path)
    core.close()
    core.database.write_bytes(b"damaged original database")
    originals = {core.database: core.database.read_bytes()}
    for suffix in ("-wal", "-journal"):
        path = Path(str(core.database) + suffix)
        originals[path] = ("original" + suffix).encode()
        path.write_bytes(originals[path])
    import shutil
    copyfile, replace_file = shutil.copyfile, os.replace
    def copy(source, target, *args, **kwargs):
        if failure in ("raw_copy", "wal_copy", "journal_copy") and Path(source) == Path(str(core.database) + {"raw_copy": "", "wal_copy": "-wal", "journal_copy": "-journal"}[failure]):
            Path(target).write_bytes(Path(source).read_bytes()[:5])
            raise OSError(errno.ENOSPC, "disk full")
        return copyfile(source, target, *args, **kwargs)
    def move(source, target):
        if ((failure == "database_replace" and Path(target) == core.database)
                or (failure == "sidecar_move" and Path(source) == Path(str(core.database) + "-journal"))):
            raise PermissionError(errno.EACCES, "in use")
        return replace_file(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfile", copy)
        patch.setattr(os, "replace", move)
        for _ in range(2):
            result = apply(core.database)
            copies = list((core.database.parent / "backups").glob("damaged-*"))
            assert len(copies) == (0 if failure.endswith("copy") else 3)
            assert not list(core.database.parent.glob(".restore-*"))
    assert result.status == "deferred"
    assert result.error_kind == ("disk_full" if failure.endswith("copy") else "file_in_use")
    assert not result.error_message.startswith("[Errno")
    for path, contents in originals.items():
        assert path.read_bytes() == contents
    assert core.pending_backup_restore() is not None
    assert apply(core.database).status == "applied"
    assert public_records(open_core(core.database)) == expected


@pytest.mark.skipif(os.name != "nt", reason="Windows 읽기 전용 파일 속성")
def test_readonly_database_defers_without_accumulating_backups(core, tmp_path):
    import stat
    core.request_backup_restore(core.create_backup(tmp_path / "healthy.zip").path)
    core.close()
    original = core.database.read_bytes()
    core.database.chmod(stat.S_IREAD)
    try:
        for _ in range(2):
            result = apply(core.database)
            assert result.status == "deferred"
            assert result.error_kind == "file_in_use"
            assert "읽기 전용" in result.error_message
            assert core.automatic_backups() == ()
            assert core.database.read_bytes() == original
            assert core.pending_backup_restore() is not None
    finally:
        core.database.chmod(stat.S_IREAD | stat.S_IWRITE)
    assert apply(core.database).status == "applied"


@pytest.mark.parametrize("changed_suffix", ["", "-wal", "-journal"])
def test_changed_damaged_original_gets_new_safety_copy(core, tmp_path, monkeypatch, changed_suffix):
    core.request_backup_restore(core.create_backup(tmp_path / "healthy.zip").path)
    core.close()
    for suffix in ("", "-wal", "-journal"):
        Path(str(core.database) + suffix).write_bytes(b"damaged original")
    replace_file = os.replace
    def blocked(source, target):
        if Path(target) == core.database:
            raise PermissionError(errno.EACCES, "in use")
        return replace_file(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", blocked)
        assert apply(core.database).status == "deferred"
        first, = (core.database.parent / "backups").glob("damaged-*.sqlite3")
        changed = Path(str(core.database) + changed_suffix)
        previous = changed.stat()
        changed.write_bytes(b"changed original")
        os.utime(changed, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        assert apply(core.database).status == "deferred"
        assert apply(core.database).status == "deferred"
        copies = list((core.database.parent / "backups").glob("damaged-*.sqlite3"))
        assert len(copies) == 2
        assert Path(str(first) + changed_suffix).read_bytes() == b"damaged original"
    result = apply(core.database)
    assert result.status == "applied"
    assert result.safety_backup != first
    assert Path(str(result.safety_backup) + changed_suffix).read_bytes() == b"changed original"

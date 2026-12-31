from contextlib import closing
import sqlite3
import zipfile

import pytest

from legacy_schema import REMOVED_TABLES, replace_with_frozen, snapshot_rows
from my_video_manager.library import LIBRARY_DB_VERSION, migrate_library
from test_translation import finish, setup, source  # noqa: F401
from test_translation_connection import connected  # noqa: F401


@pytest.mark.parametrize('version', [2, 3])
def test_fixed_old_schema_migrates_with_progress_and_pre_upgrade_backup(setup, tmp_path, version):
    core, _, _, _, reopen = setup
    video = core.videos()[0].id
    source(core, video)
    core.process_next_translation()
    replace_with_frozen(core.database, version)
    with closing(sqlite3.connect(core.database)) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if r[0] not in REMOVED_TABLES]
        columns = {table: ','.join('"' + r[1] + '"' for r in db.execute(f'PRAGMA table_info("{table}")')) for table in tables}
        before = {t: snapshot_rows(db, columns[t], t) for t in tables}
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='translation_glossary'").fetchone()
    upgraded = reopen()
    archive, = upgraded.automatic_backups()
    assert upgraded.inspect_backup(archive).db_version == version
    with zipfile.ZipFile(archive) as saved:
        db_name = next(n for n in saved.namelist() if n.endswith('.sqlite3'))
        backup = tmp_path / 'before.sqlite3'
        backup.write_bytes(saved.read(db_name))
    for path, expected in ((backup, version), (core.database, LIBRARY_DB_VERSION)):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == expected
            assert {t: snapshot_rows(db, columns[t], t) for t in tables} == before
            assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    assert upgraded.translation_queue()[0].completed_lines == 2
    assert upgraded.process_next_translation().completed_lines == 4
    assert reopen().automatic_backups() == (archive,)


@pytest.mark.parametrize('version', [2, 3])
def test_v4_ddl_failure_rolls_back_version_and_columns(setup, version):
    core, _, _, _, _ = setup
    replace_with_frozen(core.database, version)
    seen = []
    with closing(sqlite3.connect(core.database)) as db:
        before = db.execute('SELECT type, name, sql FROM sqlite_master ORDER BY name').fetchall()
        def authorizer(action, name, *rest):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_TABLE and name == 'translation_glossary' else sqlite3.SQLITE_OK
        db.set_authorizer(authorizer)
        with pytest.raises(sqlite3.DatabaseError), db:
            migrate_library(db, before_upgrade=lambda db, target: seen.append((db.in_transaction, target)))
        db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
        assert seen == [(False, LIBRARY_DB_VERSION)]
        assert db.execute('PRAGMA user_version').fetchone()[0] == version
        assert db.execute('SELECT type, name, sql FROM sqlite_master ORDER BY name').fetchall() == before


def _with_opencode_go(core, version, *, provider, handed_over):
    """version 라이브러리로 되돌리고, 두 줄까지 번역한 대기 작업에 OpenCode Go 시절의 기록을 남긴다."""
    replace_with_frozen(core.database, version)
    with closing(sqlite3.connect(core.database)) as db, db:
        db.executemany("INSERT OR REPLACE INTO settings VALUES (?, ?)", [
            ('translation.cli', '"opencode_go"'), ('translation.model.opencode_go', '"glm-5.3"'),
            ('translation.effort.opencode_go', '""'), ('translation.fallback', 'true'),
            ('translation.model.claude', '"my-claude"')])
        queue, = db.execute('SELECT id FROM translation_queue').fetchone()
        db.execute('UPDATE translation_job_options SET provider=?', (provider,))
        db.execute("UPDATE translation_target_providers SET provider='opencode_go'")
        if handed_over:
            db.execute("INSERT INTO translation_routes VALUES (?, 'opencode_go')", (queue,))
            db.execute("INSERT INTO translation_fallback_notices VALUES (?, 'OpenCode Go로 이어서 번역')", (queue,))
    key = core.database.parent / 'secrets' / 'opencode-go.dpapi'
    key.parent.mkdir()
    key.write_bytes(b'encrypted')
    return key


@pytest.mark.parametrize('version', [6, 19])
@pytest.mark.parametrize('provider,handed_over,resumed_by', [
    ('opencode_go', False, 'codex'),  # 처음부터 OpenCode Go로 하던 작업
    ('claude', True, 'codex'),  # Claude가 실패해 OpenCode Go가 이어받은 작업
    ('claude', False, 'claude'),  # OpenCode Go와 무관한 작업은 시작한 방식을 지킨다
])
def test_library_that_used_opencode_go_upgrades_and_keeps_translating(connected, version, provider, handed_over,
                                                                      resumed_by):
    core, cli, reopen = connected
    done, waiting = (video.id for video in core.videos())
    source(core, done)
    finish(core)
    transcript = source(core, waiting)
    assert core.process_next_translation().completed_lines == 2
    with closing(sqlite3.connect(core.database)) as db, db:
        db.execute("UPDATE translation_line_providers SET provider='opencode_go'")
    key = _with_opencode_go(core, version, provider=provider, handed_over=handed_over)
    calls = len(cli.calls)

    core = reopen()

    archive, = core.automatic_backups()
    assert core.inspect_backup(archive).db_version == version
    assert core.translation_cli == core.translation_settings()['provider'] == 'codex'
    assert not key.exists()
    with closing(sqlite3.connect(core.database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == LIBRARY_DB_VERSION
        assert db.execute("SELECT key, value FROM settings WHERE key LIKE 'translation.%' ORDER BY key").fetchall() == [
            ('translation.cli', '"codex"'), ('translation.model.claude', '"my-claude"')]
        assert not db.execute("SELECT name FROM sqlite_master WHERE name IN "
                              "('translation_routes', 'translation_fallback_notices')").fetchall()
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    assert set(core.translation_line_providers(done).values()) == {'opencode_go'}
    entry, = core.translation_queue()
    assert (entry.state, entry.completed_lines, entry.error) == ('queued', 2, None)
    finish(core)
    assert len(cli.calls) == calls + 2  # 남은 세 줄만 두 묶음으로 번역한다.
    providers = core.translation_line_providers(waiting)
    assert [providers[line.id] for line in transcript.lines] == ['opencode_go'] * 2 + [resumed_by] * 3


@pytest.mark.parametrize('stored,expected', [('"claude"', '"claude"'), ('"antigravity"', '"antigravity"'),
                                             ('"removed"', '"codex"'), ('broken', '"codex"')])
def test_v20_keeps_a_supported_choice_and_replaces_any_other(connected, stored, expected):
    core, _, reopen = connected
    replace_with_frozen(core.database, 19)
    with closing(sqlite3.connect(core.database)) as db, db:
        db.execute("INSERT INTO settings VALUES ('translation.cli', ?)", (stored,))
    reopen()
    with closing(sqlite3.connect(core.database)) as db:
        assert db.execute("SELECT value FROM settings WHERE key='translation.cli'").fetchone()[0] == expected


def test_legacy_cleanup_never_deletes_files_in_a_linked_folder(connected, make_directory_link, tmp_path):
    core, _, reopen = connected
    other = tmp_path / 'other'
    other.mkdir()
    key = other / 'opencode-go.dpapi'
    key.write_bytes(b'keep')
    make_directory_link(core.database.parent / 'secrets', other)
    core.close()

    reopened = reopen()
    try:
        assert reopened.translation_cli == 'codex'
        assert key.read_bytes() == b'keep'
    finally:
        reopened.close()


def test_key_file_that_cannot_be_deleted_does_not_stop_startup(connected, caplog):
    core, _, reopen = connected
    key = core.database.parent / 'secrets' / 'opencode-go.dpapi'
    key.mkdir(parents=True)  # 폴더는 unlink할 수 없다. 권한 오류와 같은 OSError다.
    assert reopen().translation_cli == 'codex'
    assert '구독 키 파일을 지우지 못했습니다' in caplog.text

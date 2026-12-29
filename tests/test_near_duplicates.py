from contextlib import closing
from datetime import datetime, timezone
import sqlite3

import pytest

from legacy_schema import replace_with_frozen
from test_library import Media as LibraryMedia, open_core, record, records, video_file
from my_video_manager.library import LIBRARY_DB_VERSION, migrate_library

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)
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

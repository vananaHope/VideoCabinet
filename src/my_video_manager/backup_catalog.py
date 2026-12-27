"""백업 화면용 가벼운 조회. 목록 읽기는 압축 해제·해시 검사를 하지 않는다."""
from dataclasses import dataclass
from pathlib import Path
import zipfile

from .backup import (BACKUP_RESTORE_GUIDANCE, automatic_backup_limit, automatic_backups,
                     pending_backup_restore_path, read_backup_manifest)


@dataclass(frozen=True)
class AutomaticBackupEntry:
    path: str
    created_at: str
    size: int
    reason: str
    error: str = ""


@dataclass(frozen=True)
class BackupInventory:
    automatic: tuple[AutomaticBackupEntry, ...]
    folder: str
    pending_path: str
    pending: bool
    db_version: int
    keep: int | None
    guidance: str = BACKUP_RESTORE_GUIDANCE


def backup_inventory(database: Path, *, include_automatic=True) -> BackupInventory:
    from .library import LIBRARY_DB_VERSION
    rows = []
    reasons = {"before_restore": "백업 복원 전", "before_migration": "DB 버전 올리기 전", "manual": "직접 만들기"}
    for path in automatic_backups(database) if include_automatic else ():
        size, created, reason, error = 0, "", "백업 복원 또는 DB 버전 올리기 전(상세 이유 기록 없음)", ""
        try:
            size = path.stat().st_size
            with zipfile.ZipFile(path) as archive:
                manifest = read_backup_manifest(archive)
                created = str(manifest["created_at"])
                reason = reasons.get(manifest.get("reason"), reason)
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, RuntimeError, NotImplementedError):
            error = "백업 정보를 읽을 수 없습니다. 복원 전에 파일 검사가 필요합니다."
        rows.append(AutomaticBackupEntry(str(path), created, size, reason, error))
    pending = pending_backup_restore_path(database)
    folder = Path(database).resolve().parent / "backups"
    return BackupInventory(tuple(rows), str(folder), str(pending), pending.exists(),
                           LIBRARY_DB_VERSION, automatic_backup_limit(folder))

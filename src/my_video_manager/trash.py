from collections.abc import Callable
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import sys

from PySide6.QtCore import QFile


@dataclass(frozen=True)
class RecycleSettings:
    available: bool = True
    deletes_immediately: bool = False
    capacity_bytes: int | None = None


class RecycleBin:
    def __init__(self, settings=None):
        self._settings = settings or read_settings

    def prepare(self, path: Path) -> Callable[[], Path | None]:
        settings = self._settings(path)
        if not settings.available:
            raise OSError("휴지통이 없는 드라이브(네트워크 드라이브 등)라 옮기지 않았습니다.")
        if settings.deletes_immediately:
            raise OSError("이 드라이브의 휴지통이 '파일을 휴지통에 버리지 않기'로 설정돼 있어 옮기지 않았습니다.")
        if settings.capacity_bytes is not None and path.stat().st_size > settings.capacity_bytes:
            raise OSError("이 드라이브의 휴지통 최대 크기보다 큰 파일이라 옮기지 않았습니다.")
        file = QFile(str(path))

        def move():
            if not file.moveToTrash() or os.path.lexists(path):
                raise OSError("휴지통으로 옮기지 못했습니다. 다른 프로그램이 파일을 쓰고 있거나 휴지통이 없는 드라이브인지 확인하세요.")
            destination = Path(file.fileName())
            return destination if destination != path else None
        return move


def read_settings(path: Path) -> RecycleSettings:
    if sys.platform != "win32":
        return RecycleSettings()
    volume = _volume_id(path)
    if volume is None:
        return RecycleSettings(available=False)
    import winreg
    explorer = r"Software\Microsoft\Windows\CurrentVersion"
    policy = rf"{explorer}\Policies\Explorer"
    drive = rf"{explorer}\Explorer\BitBucket\Volume\{volume}"
    capacity = _registry_number(winreg.HKEY_CURRENT_USER, drive, "MaxCapacity")
    return RecycleSettings(
        deletes_immediately=any(_registry_number(*value) for value in (
            (winreg.HKEY_CURRENT_USER, drive, "NukeOnDelete"),
            (winreg.HKEY_CURRENT_USER, policy, "NoRecycleFiles"),
            (winreg.HKEY_LOCAL_MACHINE, policy, "NoRecycleFiles"))),
        capacity_bytes=capacity * 1024 * 1024 if capacity is not None else None)


def _volume_id(path: Path) -> str | None:
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    mount, name = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(64)
    if (not api.GetVolumePathNameW(str(path), mount, len(mount))
            or not api.GetVolumeNameForVolumeMountPointW(mount, name, len(name))):
        return None
    return name.value[name.value.index("{"):].rstrip("\\")


def _registry_number(root, key: str, name: str) -> int | None:
    import winreg
    try:
        with winreg.OpenKey(root, key) as opened:
            value, _ = winreg.QueryValueEx(opened, name)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise OSError(f"휴지통 설정을 읽지 못해 옮기지 않았습니다: {error}") from error
    return value if isinstance(value, int) else None

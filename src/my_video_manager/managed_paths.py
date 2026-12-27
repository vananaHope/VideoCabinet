"""앱이 관리하는 폴더를 확인할 때 링크나 Windows 정션을 따라가지 않는다."""
from pathlib import Path
import stat


def plain_directory(path: Path, *, missing_ok=False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return missing_ok
    return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)

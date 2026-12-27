"""관리 폴더를 확인하고 같은 위치에 쓴 임시 파일로 안전하게 교체한다."""
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile


def plain_directory(path: Path, *, missing_ok=False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return missing_ok
    return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def linked_file(path: Path) -> bool:
    """이 이름에 직접 쓰면 다른 이름으로도 보이는 파일인지 확인한다."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)


def require_plain_directories(*paths: Path) -> None:
    """만들거나 정리할 경로를 상위 폴더부터 검사한다. 아직 없는 폴더는 만들 수 있다."""
    for path in paths:
        if not plain_directory(path, missing_ok=True):
            raise NotADirectoryError(f'링크이거나 일반 폴더가 아닙니다: {path}')


def write_text_atomically(destination: Path, text: str, *, encoding='utf-8', newline='\n') -> None:
    """기존 파일이나 같은 이름의 링크에 직접 쓰지 않는다. 쓰기·동기화가 끝나야 교체한다."""
    staged = NamedTemporaryFile(mode='w', encoding=encoding, newline=newline, delete=False,
                                dir=destination.parent, prefix='.mvm-', suffix='.tmp')
    try:
        with staged:
            staged.write(text)
            staged.flush()
            os.fsync(staged.fileno())
        os.replace(staged.name, destination)
    except BaseException:
        Path(staged.name).unlink(missing_ok=True)
        raise

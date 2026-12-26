"""앱이 관리하는 구독 CLI 사본. `<data_dir>/runtime/cli/`는 이 모듈만 바꾼다.

<cli>/<version>-<sha256[:12]>/{<executable>.exe, ready.json}에 버전마다 한 폴더를 두고,
<cli>/active.json = {"active": 폴더, "previous": 폴더|null}이 어느 것을 쓸지 가리킨다.
설치·업데이트·되돌리기는 <cli>/.install.lock으로 프로세스 사이에서도 한 번에 하나만 한다.
"""

from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from threading import Event
from typing import Callable
from uuid import uuid4

from .cli_releases import CliRelease, CliReleaseHttp, ReleaseHttp, latest_release
from .file_lock import exclusive_file_lock
from .subscription_cli import SUBSCRIPTION_CLIS
from .update_http import UpdateCheckError

_FOLDER = re.compile(r'\d{1,9}\.\d{1,9}\.\d{1,9}-[0-9a-f]{12}')
_PARTIAL = re.compile(r'\d{1,9}\.\d{1,9}\.\d{1,9}\.partial')


class CliInstallError(RuntimeError):
    """원격 본문이나 예외 문구는 담지 않는다. guide_url은 그 CLI의 공식 설치 안내다."""

    MESSAGES = {
        'cancelled': 'CLI 설치를 취소했습니다. 다음에 다시 시도할 수 있습니다.',
        'network': '다운로드가 끊겼습니다. 인터넷 연결을 확인하고 다시 시도하세요. '
                   '계속 실패하면 공식 설치 안내를 따라 직접 설치하세요: {guide_url}',
        'channel_unavailable': '공식 배포 채널에서 CLI를 받을 수 없습니다. 공식 설치 안내를 따라 직접 설치하세요: {guide_url}',
        'hash_mismatch': '내려받은 CLI의 해시가 공개된 값과 다릅니다. 다시 시도하세요.',
        'disk_full': '저장 공간이 부족합니다. 데이터 폴더의 여유 공간을 확보하세요.',
        'storage': 'CLI를 저장할 수 없습니다. 데이터 폴더의 권한을 확인하세요.',
        'no_previous': '되돌릴 이전 버전이 없습니다.',
    }

    def __init__(self, kind: str, guide_url: str):
        self.kind, self.guide_url = kind, guide_url
        super().__init__(self.MESSAGES[kind].format(guide_url=guide_url))


@dataclass(frozen=True)
class ManagedVersion:
    version: str
    directory: Path
    sha256: str
    executable: Path


@dataclass(frozen=True)
class ManagedCli:
    active: ManagedVersion | None
    previous: ManagedVersion | None


Progress = Callable[[int, int], None]


def _storage_kind(error: OSError) -> str:
    return 'disk_full' if error.errno == errno.ENOSPC or getattr(error, 'winerror', None) in (39, 112) else 'storage'


class ManagedClis:
    def __init__(self, data_directory: Path, *, http: ReleaseHttp | None = None):
        self.root = Path(data_directory).resolve() / 'runtime/cli'
        self._http = http if http is not None else CliReleaseHttp()

    def executable(self, cli: str) -> Path | None:
        active = self.installed(cli).active
        return active.executable if active else None

    def installed(self, cli: str) -> ManagedCli:
        """네트워크와 쓰기 없이 기록만 읽는다. 깨진 기록과 준비되지 않은 폴더는 없는 것으로 본다."""
        directory = self.root / cli
        try:
            pointer = json.loads((directory / 'active.json').read_text(encoding='utf-8'))
            names = (pointer['active'], pointer['previous'])
        except (OSError, ValueError, KeyError, TypeError):
            return ManagedCli(None, None)
        return ManagedCli(*(self._ready(cli, name) for name in names))

    def install(self, cli: str, *, cancellation: Event | None = None,
                progress: Progress | None = None) -> ManagedVersion:
        """최신 공식 릴리스를 받아 활성으로 바꾼다. 설치와 업데이트가 같다.

        실패하거나 취소하면 받던 파일만 지우고 활성 기록은 그대로 둔다.
        """
        spec = SUBSCRIPTION_CLIS[cli]
        cancellation = cancellation if cancellation is not None else Event()

        def check_cancelled():
            if cancellation.is_set():
                raise CliInstallError('cancelled', spec.install_guide)

        check_cancelled()
        try:
            release = latest_release(cli, self._http, cancellation)
        except UpdateCheckError as error:
            raise self._http_error(error, cli) from None
        directory = self.root / cli
        try:
            with exclusive_file_lock(directory / '.install.lock', cancellation, check_cancelled):
                self._remove_leftovers(directory)
                name = self._reusable(cli, release)
                if name is None:
                    if shutil.disk_usage(directory).free < release.size:
                        raise CliInstallError('disk_full', spec.install_guide)
                    name = self._download(cli, release, cancellation, check_cancelled, progress)
                # 폴더를 게시한 뒤에는 취소를 보지 않는다. 여기서 멈추면 쓰지 않는 사본이 남는다.
                current = self.installed(cli)
                old = [item.directory.name for item in (current.active, current.previous) if item]
                previous = next((item for item in old if item != name), None)
                self._write_pointer(directory, name, previous)
                self._remove_unused(directory, {name, previous})
        except OSError as error:
            raise CliInstallError(_storage_kind(error), spec.install_guide) from None
        return self._ready(cli, name)

    def rollback(self, cli: str) -> ManagedVersion:
        """네트워크 없이 active와 previous를 맞바꾼다. 다시 부르면 원래대로 돌아간다."""
        spec = SUBSCRIPTION_CLIS[cli]
        directory = self.root / cli
        cancellation = Event()
        try:
            with exclusive_file_lock(directory / '.install.lock', cancellation, lambda: None):
                current = self.installed(cli)
                if current.previous is None:
                    raise CliInstallError('no_previous', spec.install_guide)
                self._write_pointer(directory, current.previous.directory.name,
                                    current.active.directory.name if current.active else None)
        except OSError as error:
            raise CliInstallError(_storage_kind(error), spec.install_guide) from None
        return current.previous

    def _ready(self, cli: str, name) -> ManagedVersion | None:
        # 폴더 이름을 정규식으로 확인해 기록이 runtime/cli 밖을 가리키지 못하게 한다.
        if not isinstance(name, str) or not _FOLDER.fullmatch(name):
            return None
        directory = self.root / cli / name
        try:
            ready = json.loads((directory / 'ready.json').read_text(encoding='utf-8'))
            executable = directory / ready['executable']
            if (ready['executable'] != SUBSCRIPTION_CLIS[cli].executable + '.exe'
                    or name != f"{ready['version']}-{ready['sha256'][:12]}"
                    or not executable.is_file() or executable.stat().st_size != ready['size']):
                return None
            return ManagedVersion(ready['version'], directory, ready['sha256'], executable)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _reusable(self, cli: str, release: CliRelease) -> str | None:
        """공개 해시가 같은 준비된 폴더가 있으면 그 이름. 같은 파일을 다시 받지 않는다."""
        for path in (self.root / cli).iterdir():
            if self._ready(cli, path.name) is None:
                continue
            try:
                ready = json.loads((path / 'ready.json').read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if ready.get('algorithm') == release.algorithm and ready.get('digest') == release.digest:
                return path.name
        return None

    def _download(self, cli, release: CliRelease, cancellation, check_cancelled, progress) -> str:
        executable = SUBSCRIPTION_CLIS[cli].executable + '.exe'
        stage = self.root / cli / f'{release.version}.partial'
        sha256 = hashlib.sha256()
        published = sha256 if release.algorithm == 'sha256' else hashlib.new(release.algorithm)
        received = 0
        write_error = None
        try:
            stage.mkdir()
            with (stage / executable).open('wb') as output:
                def write(chunk):
                    nonlocal received, write_error
                    try:
                        output.write(chunk)
                    except OSError as error:
                        write_error = error
                        raise
                    sha256.update(chunk)
                    if published is not sha256:
                        published.update(chunk)
                    received += len(chunk)
                    if progress:
                        progress(received, release.size)

                if progress:
                    progress(0, release.size)
                try:
                    self._http.download(release.url, size=release.size, write=write, cancellation=cancellation)
                except UpdateCheckError as error:
                    if error.kind == 'storage' and write_error is not None:
                        raise write_error from None
                    raise self._http_error(error, cli) from None
                output.flush()
                os.fsync(output.fileno())
            check_cancelled()
            if published.hexdigest() != release.digest:
                raise CliInstallError('hash_mismatch', SUBSCRIPTION_CLIS[cli].install_guide)
            digest = sha256.hexdigest()
            (stage / 'ready.json').write_text(json.dumps({
                'version': release.version, 'sha256': digest, 'algorithm': release.algorithm,
                'digest': release.digest, 'executable': executable, 'size': received,
            }), encoding='utf-8')
            name = f'{release.version}-{digest[:12]}'
            target = self.root / cli / name
            if target.exists():
                # 준비된 같은 파일이면 위에서 재사용했다. 여기 있는 것은 준비되지 않은 잔여물이다.
                shutil.rmtree(target)
            stage.replace(target)
            return name
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    def _write_pointer(self, directory: Path, active: str, previous: str | None):
        temporary = directory / f'active.json.{uuid4().hex}.tmp'
        try:
            with temporary.open('w', encoding='utf-8') as output:
                json.dump({'active': active, 'previous': previous}, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, directory / 'active.json')
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def _remove_leftovers(self, directory: Path):
        """중단된 이전 실행이 남긴 받던 폴더와 임시 기록. 잠금 안에서만 부른다."""
        for path in directory.iterdir():
            if _PARTIAL.fullmatch(path.name) and _plain_directory(path):
                shutil.rmtree(path)
            elif path.name.startswith('active.json.') and path.name.endswith('.tmp'):
                path.unlink()

    def _remove_unused(self, directory: Path, keep: set):
        # 실행 중인 구버전은 Windows에서 지울 수 없다. 설치는 성공으로 두고 다음 설치에서 다시 정리한다.
        for path in directory.iterdir():
            if _FOLDER.fullmatch(path.name) and path.name not in keep:
                try:
                    if _plain_directory(path):
                        shutil.rmtree(path)
                except OSError:
                    pass

    @staticmethod
    def _http_error(error: UpdateCheckError, cli: str) -> CliInstallError:
        kind = {'cancelled': 'cancelled', 'network': 'network', 'timeout': 'network',
                'invalid_response': 'network', 'storage': 'storage'}.get(error.kind, 'channel_unavailable')
        return CliInstallError(kind, SUBSCRIPTION_CLIS[cli].install_guide)


def _plain_directory(path: Path) -> bool:
    info = path.lstat()
    return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)

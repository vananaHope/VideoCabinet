"""Gemma 로컬 번역에 쓸 llama-server 런타임과 모델 파일을 받고 찾고 지운다. 작업자 스레드에서 호출한다.

런타임은 `<data_dir>/runtime/llama/<backend>-<sha256>/`, 모델은 `<data_dir>/models/gemma/<preset>-<revision>/`에
하나씩 둔다. 고정값이 바뀐 앱은 새 폴더에 받고, 다 받은 뒤 같은 이름의 옛 폴더를 지운다.
"""

from contextlib import contextmanager
from dataclasses import dataclass, replace
import errno
from functools import partial
from pathlib import Path, PurePosixPath
import re
import shutil
from threading import Event

from .app_logging import safe_detail
from .cuda_runtime import (PreparationError, PreparationProgress, Progress, RuntimeDownloadAdapter,
                           group_ready, prepare_group)
from .file_lock import exclusive_file_lock, retry_windows_lock
from .managed_paths import plain_directory
from .runtime_assets import GEMMA_PRESETS, LLAMA_RUNTIMES, DownloadAsset, GemmaPreset, LlamaRuntime

SERVER_EXECUTABLE = 'llama-server.exe'


class GemmaAssetError(RuntimeError):
    MESSAGES = {
        'cancelled': '내려받기를 취소했습니다. 다음에 다시 시도할 수 있습니다.',
        'interrupted': '다 받기 전에 멈췄습니다. 다음에 다시 시도할 수 있습니다.',
        'network': '다운로드가 끊겼습니다. 인터넷 연결을 확인하고 다시 시도하세요.',
        'server': '서버가 일시적으로 응답하지 않습니다. 잠시 뒤 다시 시도하세요.',
        'hash_mismatch': '내려받은 파일이 공개된 파일과 다릅니다. 다시 내려받으세요.',
        'disk_full': '저장 공간이 부족합니다. 데이터 폴더의 여유 공간을 확보하세요.',
        'storage': '파일을 저장하거나 지울 수 없습니다. 데이터 폴더의 권한을 확인하세요.',
        'invalid_archive': '내려받은 압축 파일에서 llama-server를 찾을 수 없습니다.',
        'gguf_missing': '모델 파일이 없습니다. 파일 위치를 확인하세요.',
        'gguf_unreadable': '모델 파일을 읽을 수 없습니다. 파일 권한을 확인하세요.',
        'gguf_invalid': 'GGUF 모델 파일이 아닙니다. .gguf 파일을 고르세요.',
    }

    def __init__(self, kind: str, detail: str | Exception = ''):
        self.kind, self.detail = kind, safe_detail(detail)
        super().__init__(self.MESSAGES[kind])


@dataclass(frozen=True)
class _Bundle:
    """한 폴더로 받는 파일 묶음. name은 폴더 이름의 앞부분이고 pin이 바뀌면 새로 받는다."""
    root: Path
    name: str
    pin: str
    assets: tuple[DownloadAsset, ...]
    executable: str | None = None

    @property
    def directory(self) -> Path:
        return self.root / f'{self.name}-{self.pin}'

    @property
    def ready(self) -> bool:
        return group_ready(self.directory, self.assets, extracted=self.executable is not None,
                           required_file=self.executable)


def _server_file(name: str) -> bool:
    name = PurePosixPath(name).name
    return name == SERVER_EXECUTABLE or name.endswith('.dll') or name.startswith('license')


def check_gguf(path: Path) -> Path:
    """사용자가 고른 모델 파일. 복사하지 않고 그 자리의 파일을 쓴다."""
    path = Path(path)
    try:
        if not path.is_file():
            raise GemmaAssetError('gguf_missing')
        with path.open('rb') as source:
            magic = source.read(4)
    except OSError as error:
        raise GemmaAssetError('gguf_unreadable', error) from error
    if path.suffix.lower() != '.gguf' or magic != b'GGUF':
        raise GemmaAssetError('gguf_invalid')
    return path.resolve()


class GemmaAssets:
    """찾기는 기록만 읽는다. 받기와 지우기는 항목(런타임이나 모델 하나)마다 프로세스 사이에서도 한 번에 하나만 한다.

    실행 중인 llama-server가 쓰는 파일은 Windows에서 지울 수 없다. 지우기 전에 호출자가 서버를 멈춘다.
    """

    def __init__(self, data_directory: Path, *, adapter: RuntimeDownloadAdapter | None = None,
                 runtimes: tuple[LlamaRuntime, ...] = LLAMA_RUNTIMES,
                 presets: tuple[GemmaPreset, ...] = GEMMA_PRESETS):
        data_directory = Path(data_directory).resolve()
        self._adapter = adapter if adapter is not None else RuntimeDownloadAdapter()
        runtime_root, model_root = data_directory / 'runtime/llama', data_directory / 'models/gemma'
        self._runtimes = {item.backend: _Bundle(runtime_root, item.backend, item.assets[0].sha256, item.assets,
                                                SERVER_EXECUTABLE)
                          for item in runtimes}
        self.runtimes, self.presets = runtimes, presets
        self._models = {item.id: _Bundle(model_root, item.id, item.revision, (item.model,)) for item in presets}

    def runtime(self, backend: str) -> Path | None:
        """받아 둔 llama-server 실행 파일."""
        bundle = self._runtimes[backend]
        executable = bundle.directory / SERVER_EXECUTABLE
        return executable if bundle.ready and executable.is_file() else None

    def model(self, preset: str) -> Path | None:
        """받아 둔 모델 파일."""
        bundle = self._models[preset]
        return bundle.directory / bundle.assets[0].name if bundle.ready else None

    def install_runtime(self, backend: str, *, cancellation: Event | None = None,
                        progress: Progress | None = None) -> Path:
        extract = partial(self._adapter.extract, wanted=_server_file)
        self._install(self._runtimes[backend], cancellation, progress, extract)
        executable = self.runtime(backend)
        if executable is None:
            raise GemmaAssetError('invalid_archive')
        return executable

    def install_model(self, preset: str, *, cancellation: Event | None = None,
                      progress: Progress | None = None) -> Path:
        bundle = self._models[preset]
        return self._install(bundle, cancellation, progress) / bundle.assets[0].name

    def remove_runtime(self, backend: str) -> None:
        self._remove(self._runtimes[backend])

    def remove_model(self, preset: str) -> None:
        self._remove(self._models[preset])

    def _install(self, bundle: _Bundle, cancellation, progress, extract=None) -> Path:
        cancellation = cancellation if cancellation is not None else Event()
        with self._exclusive(bundle, cancellation):
            try:
                prepare_group(self._adapter, bundle.directory, bundle.assets, cancellation,
                              _overall(progress, bundle.assets), extract=extract, required_file=bundle.executable)
            finally:
                # 실패했으면 받던 파일을, 성공했으면 옛 고정값의 폴더를 지운다.
                self._remove_folders(bundle, keep=bundle.directory, partial_only=not bundle.ready)
        return bundle.directory

    def _remove(self, bundle: _Bundle) -> None:
        def remove_files():
            # 완료 표시부터 지운다. 큰 파일을 지우지 못해도 반쯤 지운 폴더를 준비된 것으로 읽지 않는다.
            if bundle.directory.exists() and plain_directory(bundle.directory):
                (bundle.directory / 'ready.json').unlink(missing_ok=True)
            self._remove_folders(bundle, strict=True)

        with self._exclusive(bundle, Event()):
            # 화면에서 설치 여부를 읽는 순간에는 Windows가 ready.json 삭제를 거부할 수 있다.
            retry_windows_lock(remove_files)

    @contextmanager
    def _exclusive(self, bundle: _Bundle, cancellation: Event):
        def check_cancelled():
            if cancellation.is_set():
                raise GemmaAssetError(getattr(cancellation, 'reason', 'cancelled'))

        try:
            # 잠금 파일을 만들기 전부터 확인한다. 상위 폴더가 정션이면 그 아래는
            # 일반 디렉터리여도 앱이 관리하지 않는 위치의 파일을 지울 수 있다.
            for parent in (bundle.root.parent, bundle.root):
                if not plain_directory(parent, missing_ok=True):
                    raise GemmaAssetError('storage', f'관리 폴더가 링크이거나 디렉터리가 아닙니다: {parent}')
            with exclusive_file_lock(bundle.root / f'.{bundle.name}.lock', cancellation, check_cancelled):
                yield
        except PreparationError as error:
            raise GemmaAssetError(error.kind, error.detail) from error
        except OSError as error:
            full = error.errno == errno.ENOSPC or getattr(error, 'winerror', None) in (39, 112)
            raise GemmaAssetError('disk_full' if full else 'storage', error) from error

    @staticmethod
    def _remove_folders(bundle: _Bundle, *, keep: Path | None = None, partial_only=False, strict=False) -> None:
        # 모델 폴더에는 revision이, 실행 파일 폴더에는 첫 압축 파일의 SHA-256이 붙는다.
        pin_pattern = r'[0-9a-f]{64}' if bundle.executable else r'[0-9a-f]{40}'
        for path in bundle.root.iterdir():
            if (not path.name.startswith(bundle.name + '-') or path == keep
                    or partial_only and not path.name.endswith('.partial')):
                continue
            pin = path.name.removeprefix(bundle.name + '-').removesuffix('.partial')
            if pin != bundle.pin and not re.fullmatch(pin_pattern, pin):
                continue
            try:
                if plain_directory(path):
                    shutil.rmtree(path)
            except OSError:
                if strict:
                    raise


def _overall(progress: Progress | None, assets: tuple[DownloadAsset, ...]) -> Progress | None:
    """파일마다 새로 세는 진행률에 묶음 전체의 받은 양을 더한다."""
    if progress is None:
        return None
    total, received = sum(asset.size for asset in assets), {}
    sizes = {asset.name: asset.size for asset in assets}

    def report(value: PreparationProgress):
        if value.asset in sizes:
            received[value.asset] = value.completed if value.phase == 'download' else sizes[value.asset]
        progress(replace(value, file_index=len(received), file_count=len(assets),
                         overall_completed=sum(received.values()), overall_total=total))
    return report

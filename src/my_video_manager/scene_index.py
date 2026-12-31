"""장면 검색: 고른 영상의 장면을 이미지 임베딩으로 색인하고, 말로 쓴 검색어와 닮은 장면을 찾는다.

바깥에서는 색인 요청(`request`)·멈추기(`stop`)·상태(`status`)와 뒤에서 찾기(`search`)·그 결과(`search_state`)를 쓴다.
`prepare_query`·`find`는 부른 스레드에서 바로 찾는 길이다(화면 스레드에서는 쓰지 않는다).
모델 내려받기, 재생 중 쉬기, 끊긴 곳부터 이어 색인하기, 벡터 저장은 이 모듈 안에 숨긴다.

모델은 SigLIP 2 ViT-B/16(OpenCLIP)을 Immich가 ONNX로 내보낸 것이다. 고정값은 runtime_assets.py에 있다.
벡터는 라이브러리 DB가 아닌 데이터 폴더의 scene_index.sqlite에 영상 지문(ADR 0002) 기준으로 둔다.
다시 만들 수 있는 색인이라 백업에는 들어가지 않는다.
"""

from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import ctypes
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from math import inf
from pathlib import Path
import shutil
import sqlite3
import stat
import string
import sys
from threading import Condition, Event, Lock, Thread
import time
from typing import NamedTuple, Protocol, TypeVar

from .cuda_runtime import PreparationError, RuntimeDownloadAdapter
from .database import BUSY_TIMEOUT, ThreadConnections, busy_timeout, entry_guard
from .managed_paths import plain_directory, require_plain_directories
from .runtime_assets import SCENE_MODEL_FILES, SCENE_MODEL_ID, DownloadAsset

T = TypeVar('T')

# 장면을 뽑는 간격(초). 이 간격마다 한 장을 색인하고, 그 장이 이 구간을 대표한다.
SCENE_SAMPLE_SECONDS = 2.0
# 모델 입력 크기(px). 영상 비율과 상관없이 정사각형으로 눌러 맞춘다(모델의 학습 방식, preprocess_cfg의 squash).
SCENE_FRAME_SIZE = 224
SCENE_PREPROCESS_VERSION = 1
SCENE_SAVE_BATCH = 16
# 장면 색인 가속: auto는 이미지 모델을 GPU(DirectML)에서 먼저 열고 안 되면 CPU로, cpu는 CPU로만 돌린다(ADR-0011).
SCENE_ACCELERATIONS = ('auto', 'cpu')
SCENE_ACCELERATION_DEFAULT = 'auto'
SCENE_ACCELERATION_KEY = 'scene_index.acceleration'
SCENE_GPU_PROVIDER = 'DmlExecutionProvider'
# GPU가 둘이면(내장 + 외장) 빠른 쪽을 쓴다.
SCENE_GPU_OPTIONS = {'performance_preference': 'high_performance'}
DIRECTML_DLL_NAME = 'DirectML.dll'
DIRECTML_REQUIRED_SYMBOL = 'DMLCreateDevice1'
# ONNX Runtime 스레드 수. ffmpeg 디코딩 2개와 합쳐 4코어 PC에서도 화면이 버벅이지 않게 둔다.
SCENE_THREADS = 2
# 영상 하나에서 보여 줄 장면 수와, 같은 영상에서 고른 장면끼리 떨어져야 하는 최소 간격(초).
SCENE_RESULTS_PER_VIDEO = 3
SCENE_RESULT_SPACING = 20.0
SCENE_RESULT_LIMIT = 30
# 검색어와 장면의 코사인 유사도가 이보다 낮으면 보이지 않는다. 실제 모델로 다시 맞춰야 하는 임시값이다.
SCENE_MIN_SCORE = 0.06
# 장면 결과를 재생할 때 그 장면보다 이만큼 앞에서 시작한다. 장면은 간격마다 한 장이라 실제 시작이 조금 앞일 수 있다.
SCENE_PLAY_LEAD = 2.0
# 검색어 토큰 길이와 채움 토큰(config.json의 text_cfg).
SCENE_CONTEXT_LENGTH = 64
SCENE_PAD_TOKEN = '<pad>'
# 재생 중에는 색인을 쉬고, 이 간격으로 재생이 끝났는지 본다.
SCENE_PAUSE_POLL = 0.5

SCENE_VECTOR_CACHE_LIMIT_BYTES = 256 * 1024 * 1024
# 비슷한 영상 제안이 비교하는 영상 요약. 표현(summarize_scenes)을 바꾸면 버전을 올려 저장된 요약을 다시 만든다.
SCENE_SUMMARY_VERSION = 1
SCENE_SHUTDOWN_WAIT_SECONDS = 3.0
SCENE_LOCK_WAIT_SLICE_SECONDS = 0.1
SCENE_FAILURE_MESSAGE_LENGTH = 200

SCENE_INDEX_FILE = 'scene_index.sqlite'
SCENE_MODEL_DIRECTORY = Path('runtime') / 'scene-model'

logger = logging.getLogger(__name__)


class SceneFrames(Protocol):
    def scene_frames(self, path: Path, *, start: float, interval: float, size: int,
                     cancellation: Event, hardware: bool) -> Iterator[tuple[float, bytes]]: ...


class SceneEncoder(Protocol):
    def prepare_images(self, acceleration: str) -> str: ...
    def encode_images(self, pixels: 'np.ndarray') -> 'np.ndarray': ...  # noqa: F821
    def encode_text(self, text: str) -> 'np.ndarray': ...  # noqa: F821


@dataclass(frozen=True)
class SceneSource:
    """색인할 영상. source(video_id)가 지금 위치의 파일 내용이 이 지문과 같은지 확인하고 만든다.

    check는 그 뒤로 영상이 제외됐거나 파일이 바뀌었으면 예외를 낸다. 내용 지문까지 다시 읽어 확인한다.
    장면 묶음을 저장하기 직전마다, 그리고 끝까지 색인했다고 적기 직전에 부른다. 그래서 저장된 장면은 모두
    저장할 때 내용이 이 지문과 같았던 파일에서 읽은 것이다.
    """
    path: Path
    fingerprint: str
    duration: float
    title: str
    check: Callable[[], None] = lambda: None


class SceneSourceError(RuntimeError):
    """이 영상을 지금 색인할 수 없다(파일 없음, 제외됨, 파일이 바뀜, 읽을 장면 없음). title은 실패를 보일 때 쓴다."""

    def __init__(self, message: str, *, title: str = ''):
        super().__init__(message)
        self.title = title


@dataclass(frozen=True)
class SceneFailure:
    """색인하지 못한 영상. 다시 요청하면 지워지고 다시 시도한다."""
    video_id: int
    title: str
    message: str


@dataclass(frozen=True)
class SceneVideo:
    video_id: int
    fingerprint: str
    title: str = ''
    missing: bool = False


@dataclass(frozen=True)
class SceneMatch:
    video_id: int
    seconds: float
    score: float
    title: str = ''
    missing: bool = False


@dataclass(frozen=True)
class SceneSearchState:
    """뒤에서 찾은 장면 결과와 장면 검색 상태. 읽는 쪽은 DB·디스크를 건드리지 않는다."""
    query: str = ''
    matches: tuple[SceneMatch, ...] = ()
    truncated: bool = False
    searching: bool = False
    opening: bool = False
    error: str = ''
    indexed: int = 0
    model_ready: bool | None = None
    version: int = -1
    rescored_videos: int = 0


@dataclass(frozen=True)
class SceneIndexStatus:
    """색인 진행 상태. phase: idle / checking(시작해 파일을 확인하는 중) / download / waiting(재생 중이라 쉼) / indexing / error."""
    phase: str = 'idle'
    title: str = ''
    fraction: float = 0.0
    queued: int = 0
    message: str = ''
    failures: tuple[SceneFailure, ...] = ()
    device: str = ''  # indexing일 때 이미지 모델이 실제로 도는 장치: gpu / cpu
    gpu_failed: bool = False  # indexing일 때, 자동인데 GPU를 쓸 수 없어 CPU로 도는지

    @property
    def running(self) -> bool:
        return self.phase in ('checking', 'download', 'waiting', 'indexing')


@dataclass(frozen=True)
class SceneCompactionOutcome:
    reclaimed_bytes: int = 0
    warning: str = ''


def _format_compaction_error(error: Exception) -> str:
    text = str(error).lower()
    if 'full' in text or getattr(error, 'errno', None) == 28 or getattr(error, 'winerror', None) == 112:
        reason = '디스크 공간이 부족합니다.'
    elif 'locked' in text or 'busy' in text:
        reason = '다른 작업이 저장소를 사용 중입니다.'
    elif 'not a database' in text or 'malformed' in text or 'corrupt' in text:
        reason = '저장소 파일이 손상되었습니다.'
    else:
        reason = '저장소 파일 압축 중 오류가 발생했습니다.'
    return f'장면 색인 항목은 지웠지만 저장소 파일을 압축하지 못했습니다({reason})'


def _scene_disk_bytes(path: Path) -> int:
    total = 0
    for target in (path, Path(str(path) + '-wal')):
        try:
            total += target.stat().st_size
        except OSError:
            pass
    return total


def canonical_query(text: str) -> str:
    """OpenCLIP의 canonicalize: 밑줄은 띄어쓰기로, 문장부호는 지우고, 소문자로, 띄어쓰기는 한 칸으로."""
    text = text.replace('_', ' ').translate(str.maketrans('', '', string.punctuation)).lower()
    return ' '.join(text.split())


def model_ready(directory: Path, assets: tuple[DownloadAsset, ...] = SCENE_MODEL_FILES) -> bool:
    """완료 표시(ready.json)가 지금 고정값과 같고 파일 크기가 맞으면 준비된 것이다. 읽을 수 없으면 준비되지 않은 것이다."""
    try:
        ready = json.loads((directory / 'ready.json').read_text(encoding='utf-8'))
        if not isinstance(ready, dict) or ready.get('assets') != _manifest(assets):
            return False
        for asset in assets:
            info = (directory / asset.name).stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != asset.size:
                return False
        return True
    except (OSError, ValueError, RecursionError):
        return False


def scene_model_key(assets: tuple[DownloadAsset, ...] = SCENE_MODEL_FILES,
                    preprocess: int = SCENE_PREPROCESS_VERSION) -> str:
    """벡터 공간을 정하는 것 전부(모델 ID, 모델 파일들의 해시, 전처리 버전). 하나라도 바뀌면 이전 벡터는 버린다."""
    files = '\n'.join(f'{asset.name}:{asset.sha256}' for asset in assets)
    return f'{SCENE_MODEL_ID}:{hashlib.sha256(files.encode()).hexdigest()[:16]}:p{preprocess}'


def _manifest(assets: tuple[DownloadAsset, ...]) -> list[dict]:
    return [{'name': asset.name, 'sha256': asset.sha256, 'size': asset.size} for asset in assets]


def prepare_model(directory: Path, cancellation: Event, progress: Callable[[float], None], *,
                  assets: tuple[DownloadAsset, ...] = SCENE_MODEL_FILES, adapter=None) -> None:
    """모델 파일을 내려받아 해시를 확인한 뒤 한꺼번에 제자리로 옮긴다. 실패하면 PreparationError를 낸다.

    중간 파일은 `.partial` 폴더에만 쓰고, 다 받은 뒤 ready.json을 쓰고 폴더째 바꾼다.
    실패하거나 멈추면 `.partial`을 지운다. 다음 시도는 처음부터 받는다.
    """
    if model_ready(directory, assets):
        return
    adapter = adapter or RuntimeDownloadAdapter()
    total = sum(asset.size for asset in assets)
    stage = directory.with_name(directory.name + '.partial')
    created = False
    try:
        require_plain_directories(directory.parent, directory, stage)
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir(parents=True)
        created = True
        adapter.require_space(stage, total)
        done = 0
        for asset in assets:
            def report(item, done=done):
                if item.phase == 'download' and item.total:
                    progress((done + item.completed) / total)
            partial = stage / (asset.name + '.part')
            adapter.download(asset, partial, cancellation, report)
            adapter.verify(asset, partial, cancellation, None)
            partial.replace(stage / asset.name)
            done += asset.size
        (stage / 'ready.json').write_text(json.dumps({'assets': _manifest(assets)}), encoding='utf-8')
        if directory.exists():
            shutil.rmtree(directory)
        stage.replace(directory)
        created = False
    except OSError as error:
        raise PreparationError('storage', error) from error
    finally:
        if created:
            shutil.rmtree(stage, ignore_errors=True)


def discard_damaged_model(directory: Path, assets: tuple[DownloadAsset, ...] = SCENE_MODEL_FILES, *,
                          adapter=None) -> bool:
    """모델을 열지 못했을 때 파일 해시를 다시 확인한다. 하나라도 다르면 완료 표시를 지워 다음 요청이 다시 받게 하고 True를 돌려준다."""
    adapter = adapter or RuntimeDownloadAdapter()
    try:
        for asset in assets:
            adapter.verify(asset, directory / asset.name, Event(), None)
        return False
    except (PreparationError, OSError):
        try:
            if not plain_directory(directory.parent) or not plain_directory(directory):
                return False
            (directory / 'ready.json').unlink(missing_ok=True)
        except OSError:
            return False
        return True


DOWNLOAD_MESSAGES = {
    'network': '모델을 내려받다 끊겼습니다. 인터넷 연결을 확인하고 다시 시도하세요.',
    'server': '모델 서버가 응답하지 않습니다. 잠시 뒤 다시 시도하세요.',
    'hash_mismatch': '내려받은 모델 파일이 맞지 않습니다. 다시 시도하세요.',
    'disk_full': '저장 공간이 부족합니다. 데이터 폴더의 여유 공간을 확보하세요.',
    'storage': '모델 파일을 저장할 수 없습니다. 데이터 폴더의 권한을 확인하세요.',
    'interrupted': '모델을 다 받기 전에 멈췄습니다. 다시 시도하세요.',
}


class SceneModelError(RuntimeError):
    """모델을 열 수 없거나 모델이 맞지 않는 값을 냈다. load가 참이면 파일을 여는 데서 실패한 것이다."""

    def __init__(self, message: str, *, load: bool = False):
        super().__init__(message)
        self.load = load


class SceneGpuError(SceneModelError):
    """GPU에서 연 이미지 모델이 장면을 처리하지 못했다. CPU로 다시 하면 될 수 있다."""


def bundled_directml_dll(onnxruntime_module) -> Path | None:
    ort_file = getattr(onnxruntime_module, '__file__', None)
    if not ort_file:
        return None
    capi = Path(ort_file).resolve().parent / 'capi'
    if not capi.is_dir():
        return None
    target = DIRECTML_DLL_NAME.lower()
    for entry in capi.iterdir():
        if entry.name.lower() == target and entry.is_file():
            return entry
    return None


def _windows_system_directory() -> Path:
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    get_system_directory = kernel32.GetSystemDirectoryW
    get_system_directory.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
    get_system_directory.restype = ctypes.c_uint
    length = get_system_directory(None, 0)
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(length)
    written = get_system_directory(buffer, length)
    if not written or written >= length:
        raise ctypes.WinError(ctypes.get_last_error())
    return Path(buffer.value)


def check_directml_dll(onnxruntime_module=None) -> tuple[bool, str]:
    """DirectML.dll을 불러올 수 있고 DMLCreateDevice1을 내보내는지 GPU 세션 전에 확인한다."""
    if sys.platform != 'win32':
        return False, 'Windows에서만 DirectML을 사용할 수 있습니다.'
    if onnxruntime_module is None:
        import onnxruntime as onnxruntime_module
    try:
        target = bundled_directml_dll(onnxruntime_module)
        if target is None:
            target = _windows_system_directory() / DIRECTML_DLL_NAME
            if not target.is_file():
                return False, f'시스템 폴더에 {DIRECTML_DLL_NAME}이 없습니다: {target}'
        library = ctypes.WinDLL(str(target))
        getattr(library, DIRECTML_REQUIRED_SYMBOL)
    except (OSError, AttributeError) as error:
        cause = error.__cause__
        return False, (str(cause) if cause is not None and str(cause) else str(error))
    return True, ''


class OnnxSceneEncoder:
    """ONNX Runtime으로 이미지와 검색어를 같은 공간의 단위 벡터로 바꾼다. 두 모델은 처음 쓸 때 연다.

    이미지 모델만 장면 색인 가속을 따른다. 검색어 모델은 GPU 메모리를 계속 차지하지 않도록 늘 CPU에서 돈다.
    """

    def __init__(self, directory: Path, *, threads: int = SCENE_THREADS):
        self.directory = directory
        self.threads = threads
        self._visual = self._textual = self._tokenizer = None
        self._acceleration = 'cpu'
        self._visual_lock, self._textual_lock = Lock(), Lock()

    def _session(self, name: str, *, gpu_first: bool = False):
        try:
            import onnxruntime
            if gpu_first and SCENE_GPU_PROVIDER in onnxruntime.get_available_providers():
                ready, reason = check_directml_dll(onnxruntime)
                if not ready:
                    logger.warning('장면 검색 모델(%s)에 쓸 DirectML.dll을 준비하지 못해 CPU로 엽니다: %s', name, reason)
                else:
                    try:
                        return self._open(onnxruntime, name, [(SCENE_GPU_PROVIDER, SCENE_GPU_OPTIONS), 'CPUExecutionProvider'])
                    except Exception as error:  # noqa: BLE001 - GPU가 없거나 드라이버가 거절하면 CPU로 연다.
                        logger.warning('장면 검색 모델(%s)을 GPU에서 열지 못해 CPU로 엽니다: %s', name, error)
            return self._open(onnxruntime, name, ['CPUExecutionProvider'])
        except Exception as error:
            raise SceneModelError(f'장면 검색 모델({name})을 열 수 없습니다: {error}', load=True) from error

    def _open(self, onnxruntime, name: str, providers: list):
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = self.threads
        options.inter_op_num_threads = 1
        if len(providers) > 1:
            options.enable_mem_pattern = False  # DirectML은 메모리 패턴을 지원하지 않는다.
        # enable_fallback을 끄지 않으면 ONNX Runtime이 말없이 CPU로 바꿔, 보이는 장치와 실제 장치가 달라진다.
        return onnxruntime.InferenceSession(str(self.directory / name), options, providers=providers, enable_fallback=0)

    def _visual_session(self):
        if self._visual is None:
            self._visual = self._session('visual.onnx', gpu_first=self._acceleration == 'auto')
        return self._visual

    def prepare_images(self, acceleration: str) -> str:
        """이미지 모델을 이 가속 설정으로 연다. 이미 같은 설정으로 열려 있으면 그대로 쓴다. 실제로 도는 장치(gpu / cpu)를 돌려준다."""
        with self._visual_lock:
            if acceleration != self._acceleration:
                # GPU로 열지 못해 이미 CPU로 연 모델은 cpu로 바꿔도 다시 열지 않는다.
                if self._visual is not None and not (acceleration == 'cpu' and _device(self._visual) == 'cpu'):
                    self._visual = None
                self._acceleration = acceleration
            return _device(self._visual_session())

    def _text_tokenizer(self):
        try:
            from tokenizers import Tokenizer
            tokenizer = Tokenizer.from_file(str(self.directory / 'tokenizer.json'))
            pad_id = tokenizer.token_to_id(SCENE_PAD_TOKEN) or 0
            tokenizer.enable_padding(length=SCENE_CONTEXT_LENGTH, pad_id=pad_id, pad_token=SCENE_PAD_TOKEN)
            tokenizer.enable_truncation(max_length=SCENE_CONTEXT_LENGTH)
            return tokenizer
        except Exception as error:
            raise SceneModelError(f'장면 검색 모델(tokenizer.json)을 열 수 없습니다: {error}', load=True) from error

    def encode_images(self, pixels):
        """pixels: (N, 224, 224, 3) uint8 RGB. 돌려주는 값: (N, D) float32 단위 벡터.

        이미지 모델의 입력은 고정 배치 1(`[1, 3, 224, 224]`)이라 한 장씩 넣는다.
        """
        import numpy as np
        with self._visual_lock:
            session = self._visual_session()
        name = session.get_inputs()[0].name
        declared = session.get_outputs()[0].shape[-1]
        vectors = []
        for image in pixels:
            # mean·std 0.5: [0, 255] → [-1, 1], HWC → CHW.
            batch = (image.astype(np.float32) / 127.5 - 1.0).transpose(2, 0, 1)[np.newaxis]
            try:
                output = np.asarray(session.run(None, {name: np.ascontiguousarray(batch)})[0])
            except Exception as error:
                raise self._image_failure(session, str(error)) from error
            if (output.ndim != 2 or output.shape[0] != 1 or output.shape[1] == 0
                    or (isinstance(declared, int) and output.shape[1] != declared)):
                raise self._image_failure(session, f'장면 검색 모델의 출력이 한 장에 벡터 하나가 아닙니다: {output.shape}')
            if not np.isfinite(output).all():
                # 저장하면 그 영상은 끝난 것으로 남아 다시 색인하지 못하고, 모든 검색어의 결과에 끼어든다.
                raise self._image_failure(session, '장면 벡터에 숫자가 아닌 값이 있습니다.')
            vectors.append(output[0])
        if not vectors:
            return np.zeros((0, declared if isinstance(declared, int) else 0), dtype=np.float32)
        return _normalized(np.stack(vectors))

    def _image_failure(self, session, detail: str) -> SceneModelError:
        """추론이 실패한 세션을 내려 다음에 새로 열게 한다. GPU에서 실패했으면 SceneGpuError로 구분한다."""
        with self._visual_lock:
            if self._visual is session:
                self._visual = None
        if _device(session) == 'gpu':
            return SceneGpuError(f'GPU에서 장면을 처리하지 못했습니다: {detail}')
        return SceneModelError(f'장면 검색 모델이 장면을 처리하지 못했습니다: {detail}')

    def encode_text(self, text: str):
        import numpy as np
        with self._textual_lock:
            if self._textual is None:
                self._tokenizer, self._textual = self._text_tokenizer(), self._session('textual.onnx')
            session, tokenizer = self._textual, self._tokenizer
        model_input = session.get_inputs()[0]
        dtype = np.int64 if 'int64' in model_input.type else np.int32
        ids = np.array([tokenizer.encode(canonical_query(text)).ids], dtype=dtype)
        return _normalized(session.run(None, {model_input.name: ids})[0])[0]

    def release_images(self) -> None:
        """색인이 끝나면 이미지 모델(약 370MB)을 메모리에서 내린다. 검색어 모델은 검색에 계속 쓴다."""
        with self._visual_lock:
            self._visual = None


def _device(session) -> str:
    return 'gpu' if SCENE_GPU_PROVIDER in session.get_providers() else 'cpu'


def _normalized(vectors):
    import numpy as np
    vectors = np.asarray(vectors, dtype=np.float32).reshape(len(vectors), -1)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-12)


def summarize_scenes(matrix):
    """영상의 장면 벡터((N, D))를 평균 낸 단위 벡터 하나((D,) float32)."""
    import numpy as np
    return _normalized([np.asarray(matrix, dtype=np.float32).mean(axis=0)])[0]


class SceneStoreClosed(RuntimeError):
    def __init__(self):
        super().__init__('장면 저장소를 닫았습니다.')


def _again_while_locked(attempt, rest: Callable[[], None] = lambda: None):
    patience = time.monotonic() + BUSY_TIMEOUT
    while True:
        try:
            return attempt()
        except sqlite3.OperationalError as error:
            if 'locked' not in str(error) or time.monotonic() >= patience:
                raise
        rest()


class _SummaryCancelled(Exception):
    pass


# 한 제안 작업의 취소는 같은 저장소에서 진행 중인 색인이나 다른 제안에 영향을 주지 않는다.
_summary_cancelled: ContextVar[Callable[[], bool] | None] = ContextVar('summary_cancelled', default=None)


class _CloseDeadline:
    def __init__(self):
        self._monotonic_time: float | None = None
        self._moved = Condition()

    def bring_forward_to(self, monotonic_time: float) -> None:
        with self._moved:
            if self._monotonic_time is None or monotonic_time < self._monotonic_time:
                self._monotonic_time = monotonic_time
            self._moved.notify_all()

    def remaining(self) -> float:
        return inf if self._monotonic_time is None else self._monotonic_time - time.monotonic()

    def refuse_after(self) -> None:
        if self.remaining() <= 0:
            raise SceneStoreClosed()
        cancelled = _summary_cancelled.get()
        if cancelled is not None and cancelled():
            raise _SummaryCancelled

    def closed_if_it_cut_the_statement(self, error: sqlite3.OperationalError) -> None:
        if 'interrupted' in str(error):
            self.refuse_after()

    def retry_while_locked_until_it_passes(self, step: Callable[[], T]) -> T:
        return _again_while_locked(lambda: self._start_without_waiting_inside_sqlite(step),
                                   self._rest_a_slice_or_until_it_passes)

    def _start_without_waiting_inside_sqlite(self, step: Callable[[], T]) -> T:
        self.refuse_after()
        with busy_timeout(0):
            return step()

    def _rest_a_slice_or_until_it_passes(self) -> None:
        with self._moved:
            self._moved.wait(max(0.0, min(SCENE_LOCK_WAIT_SLICE_SECONDS, self.remaining())))

    def commit(self, db) -> None:
        if db.in_transaction:
            self.retry_while_locked_until_it_passes(db.commit)
        else:
            self.refuse_after()


class SceneStore:
    """장면 벡터 저장소. 영상 지문마다 어디까지 색인했는지와 장면 시각별 float16 벡터를 둔다.

    DB 파일은 처음 읽거나 쓸 때 연다(만들기, WAL, 표, 다른 모델로 만든 옛 벡터 지우기).
    close() 뒤의 모든 호출은 연결을 다시 열지 않고 SceneStoreClosed로 끝난다.
    """

    def __init__(self, path: Path, model: str | None = None, *, cache_bytes: int = SCENE_VECTOR_CACHE_LIMIT_BYTES):
        self.model = model or scene_model_key()
        self._path = path
        self._connections = ThreadConnections(path)
        self._opening, self._opened = Lock(), False
        self._state = Condition()
        self._closed = False
        self._active_reads = 0
        self._active_writes = 0
        self._compacting = False
        self._checkpointing = False
        self._deadline = _CloseDeadline()
        self._cache: OrderedDict[str, tuple] = OrderedDict()
        self._cache_limit, self._cached = cache_bytes, 0
        # 지문마다 바뀐 횟수. 읽는 사이 저장이 끝나 무효화됐으면 읽은 옛 값을 캐시에 넣지 않는다.
        self._changes: dict[str, int] = {}
        self._cache_lock = Lock()

    def _open(self) -> None:
        if self._opened:
            return
        while not self._opening.acquire(timeout=SCENE_LOCK_WAIT_SLICE_SECONDS):
            self._deadline.refuse_after()
        try:
            if self._opened:
                return
            self._deadline.refuse_after()
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._deadline.retry_while_locked_until_it_passes(self._connections.enable_wal)
            with self._transaction(write=True) as db:
                db.execute('CREATE TABLE IF NOT EXISTS scene_videos (fingerprint TEXT PRIMARY KEY, model TEXT NOT NULL, '
                           'sampled_until REAL NOT NULL, done INTEGER NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS scene_vectors (fingerprint TEXT NOT NULL, seconds REAL NOT NULL, '
                           'vector BLOB NOT NULL, PRIMARY KEY (fingerprint, seconds)) WITHOUT ROWID')
                db.execute('CREATE TABLE IF NOT EXISTS scene_summaries (fingerprint TEXT PRIMARY KEY, '
                           'version INTEGER NOT NULL, vector BLOB NOT NULL)')
                stale = [row[0] for row in db.execute('SELECT fingerprint FROM scene_videos WHERE model != ?',
                                                      (self.model,))]
                for fingerprint in stale:
                    self._forget(db, fingerprint)
            self._opened = True
        finally:
            self._opening.release()

    def _refuse_closed(self) -> None:
        with self._state:
            if self._closed:
                raise SceneStoreClosed()

    @contextmanager
    def _transaction(self, *, write: bool):
        with ExitStack() as transaction:
            db = self._deadline.retry_while_locked_until_it_passes(lambda: transaction.enter_context(self._connections()))
            if write:
                self._deadline.retry_while_locked_until_it_passes(lambda: db.execute('BEGIN IMMEDIATE'))
            yield db
            self._deadline.commit(db)

    @contextmanager
    def _db(self, *, write: bool = False):
        with self._state:
            while (self._checkpointing or (write and self._compacting)) and not self._closed:
                self._deadline.refuse_after()
                self._state.wait(min(SCENE_LOCK_WAIT_SLICE_SECONDS, max(0.0, self._deadline.remaining())))
            if self._closed:
                raise SceneStoreClosed()
            if write:
                self._active_writes += 1
            else:
                self._active_reads += 1
        try:
            with entry_guard(self._deadline.refuse_after):
                self._open()
                with self._transaction(write=write) as db:
                    yield db
        except sqlite3.OperationalError as error:
            self._deadline.closed_if_it_cut_the_statement(error)
            raise
        finally:
            with self._state:
                if write:
                    self._active_writes -= 1
                else:
                    self._active_reads -= 1
                self._state.notify_all()

    def _run_autocommit(self, action: Callable[[sqlite3.Connection], T]) -> T:
        with ExitStack() as stack:
            db = self._deadline.retry_while_locked_until_it_passes(lambda: stack.enter_context(self._connections()))
            return self._deadline.retry_while_locked_until_it_passes(lambda: action(db))

    def close_by(self, deadline: float) -> None:
        """닫는 기한을 미리 알린다. deadline은 time.monotonic()의 시각이다. close()가 아직 불리지 않았어도 그 시각부터 close()의 기한 계약이 적용된다."""
        self._deadline.bring_forward_to(deadline)

    def close(self, timeout: float = SCENE_SHUTDOWN_WAIT_SECONDS) -> None:
        """연결을 닫는다. 진행 중인 읽기·쓰기는 기한까지만 기다린다. 기한은 지금부터 timeout초 뒤와 close_by()로 알린 시각 중 이른 쪽이다.

        모든 커밋은 시작하기 직전에 기한과 대조하고, 기한이 지났으면 시작하지 않고 롤백한다. 표 만들기와 다른 모델의
        옛 벡터 지우기도 한 트랜잭션이라 같다.
        기한이 되면 실행 중인 문장을 끊는다. 기한 전에 시작해 이미 저장 장치에 넘긴 COMMIT만 close() 뒤에 끝날 수 있고,
        그 결과는 온전한 묶음 하나다.
        기한까지 끝나지 않은 트랜잭션의 연결은 그 스레드가 트랜잭션을 끝낼 때 닫힌다.
        """
        self._deadline.bring_forward_to(time.monotonic() + timeout)
        with self._state:
            self._closed = True
            self._state.notify_all()
            self._state.wait_for(
                lambda: self._active_reads == 0 and self._active_writes == 0 and not self._compacting,
                max(0.0, self._deadline.remaining()),
            )
        self._deadline.bring_forward_to(time.monotonic())
        self._connections.interrupt()
        self._connections.close(wait=False)

    def _select(self, sql: str, parameters: tuple = ()) -> list:
        with self._db() as db:
            return self._deadline.retry_while_locked_until_it_passes(lambda: db.execute(sql, parameters).fetchall())

    @staticmethod
    def _forget(db, fingerprint: str) -> None:
        db.execute('DELETE FROM scene_vectors WHERE fingerprint = ?', (fingerprint,))
        db.execute('DELETE FROM scene_summaries WHERE fingerprint = ?', (fingerprint,))
        db.execute('DELETE FROM scene_videos WHERE fingerprint = ?', (fingerprint,))

    @staticmethod
    def _summarize(db, fingerprint: str):
        """이 영상의 장면으로 요약을 만들어 저장하고 돌려준다. db는 쓰기 트랜잭션이다."""
        import numpy as np
        rows = db.execute('SELECT vector FROM scene_vectors WHERE fingerprint = ?', (fingerprint,)).fetchall()
        summary = summarize_scenes(np.frombuffer(b''.join(row[0] for row in rows), dtype=np.float16).reshape(len(rows), -1))
        db.execute('INSERT OR REPLACE INTO scene_summaries (fingerprint, version, vector) VALUES (?, ?, ?)',
                   (fingerprint, SCENE_SUMMARY_VERSION, summary.tobytes()))
        return summary

    _HAS_SCENES = 'EXISTS (SELECT 1 FROM scene_vectors WHERE scene_vectors.fingerprint = scene_videos.fingerprint)'

    def progress(self, fingerprint: str) -> tuple[float, bool]:
        """(색인한 곳까지의 시각, 끝났는지). 처음이거나 장면이 하나도 없으면 (0, False)."""
        rows = self._select(f'SELECT sampled_until, done FROM scene_videos WHERE fingerprint = ? AND {self._HAS_SCENES}',
                            (fingerprint,))
        return (rows[0][0], bool(rows[0][1])) if rows else (0.0, False)

    def append(self, fingerprint: str, times: Iterable[float], vectors, sampled_until: float) -> None:
        import numpy as np
        rows = [(fingerprint, float(seconds), np.asarray(vector, dtype=np.float16).tobytes())
                for seconds, vector in zip(times, vectors)]
        with self._db(write=True) as db:
            db.executemany('INSERT OR REPLACE INTO scene_vectors (fingerprint, seconds, vector) VALUES (?, ?, ?)', rows)
            db.execute('DELETE FROM scene_summaries WHERE fingerprint = ?', (fingerprint,))
            db.execute('INSERT INTO scene_videos (fingerprint, model, sampled_until, done) VALUES (?, ?, ?, 0) '
                       'ON CONFLICT(fingerprint) DO UPDATE SET sampled_until = excluded.sampled_until',
                       (fingerprint, self.model, sampled_until))
        self._invalidate(fingerprint)

    def finish(self, fingerprint: str, sampled_until: float) -> bool:
        """끝까지 색인했다고 적고 같은 트랜잭션에서 영상 요약을 저장한다. 장면이 하나도 없으면 적지 않고 False를 돌려준다."""
        with self._db(write=True) as db:
            if db.execute('SELECT 1 FROM scene_vectors WHERE fingerprint = ? LIMIT 1', (fingerprint,)).fetchone() is None:
                return False
            db.execute('UPDATE scene_videos SET done = 1, sampled_until = ? WHERE fingerprint = ?',
                       (sampled_until, fingerprint))
            self._summarize(db, fingerprint)
        self._invalidate(fingerprint)
        return True

    def summaries(self, fingerprints: Iterable[str], *, progress: Callable[[int, int], None] = lambda done, total: None,
                  cancelled: Callable[[], bool] = lambda: False) -> dict:
        """주어진 지문 가운데 색인이 끝난 영상의 요약((D,) float32 단위 벡터).

        요약이 없거나 버전이 다른 영상은 지금 만들어 저장한다. 그럴 영상이 있을 때만 progress(만든 수, 만들 수)를 부른다.
        cancelled()가 참이 되면 그때까지 만든 것은 저장해 두고 멈춘다. 검색용 벡터 캐시는 쓰지 않는다.
        """
        # 첫 열기·잠금 재시도·커밋 직전에도 종료 기한과 함께 취소를 확인한다.
        found = {}
        token = _summary_cancelled.set(cancelled)
        try:
            self._collect_summaries(set(fingerprints), found, progress)
        except _SummaryCancelled:
            pass
        finally:
            _summary_cancelled.reset(token)
        return found

    def _collect_summaries(self, wanted, found, progress):
        import numpy as np
        stale = []
        for fingerprint, version, vector in self._select(
                'SELECT v.fingerprint, s.version, s.vector FROM scene_videos v '
                'LEFT JOIN scene_summaries s ON s.fingerprint = v.fingerprint WHERE v.done = 1'):
            if fingerprint not in wanted:
                continue
            if version == SCENE_SUMMARY_VERSION:
                found[fingerprint] = np.frombuffer(vector, dtype=np.float32)
            else:
                stale.append(fingerprint)
        if stale:
            progress(0, len(stale))
        for done, fingerprint in enumerate(sorted(stale), 1):
            with self._db(write=True) as db:
                # 읽은 뒤 장면을 지웠거나 색인을 다시 시작했으면 만들지 않는다.
                summary = None
                if db.execute('SELECT 1 FROM scene_videos WHERE fingerprint = ? AND done = 1', (fingerprint,)).fetchone():
                    summary = self._summarize(db, fingerprint)
            if summary is not None:
                found[fingerprint] = summary
            progress(done, len(stale))

    def indexed(self) -> set[str]:
        """장면이 하나라도 있는 영상 지문. 색인 도중인 영상도 들어간다."""
        return {row[0] for row in self._select(f'SELECT fingerprint FROM scene_videos WHERE {self._HAS_SCENES}')}

    def fingerprints(self) -> set[str]:
        """저장된 모든 영상 지문. 장면이 아직 없는 영상도 들어간다."""
        return {row[0] for row in self._select('SELECT fingerprint FROM scene_videos')}

    def fingerprint_sizes(self) -> dict[str, int]:
        """저장된 지문별 추정 바이트 크기. 실제 페이지 사용량을 지문별 페이지 가중치로 배분한다."""
        self._refuse_closed()
        if not self._path.exists():
            return {}
        with self._db() as db:
            def read():
                page_size = int(db.execute('PRAGMA page_size').fetchone()[0])
                page_count = int(db.execute('PRAGMA page_count').fetchone()[0])
                freelist = int(db.execute('PRAGMA freelist_count').fetchone()[0])
                rows = db.execute(
                    'SELECT v.fingerprint, '
                    '1 + COALESCE(vec.weight, 0) + COALESCE(s.weight, 0) '
                    'FROM scene_videos v '
                    'LEFT JOIN ('
                    '    SELECT fingerprint, '
                    '           SUM(1 + ((LENGTH(vector) + LENGTH(CAST(fingerprint AS BLOB)) + 32) / ?)) AS weight '
                    '    FROM scene_vectors '
                    '    GROUP BY fingerprint'
                    ') vec ON vec.fingerprint = v.fingerprint '
                    'LEFT JOIN ('
                    '    SELECT fingerprint, '
                    '           1 + ((LENGTH(vector) + LENGTH(CAST(fingerprint AS BLOB)) + 32) / ?) AS weight '
                    '    FROM scene_summaries'
                    ') s ON s.fingerprint = v.fingerprint',
                    (page_size, page_size),
                ).fetchall()
                return page_size, page_count, freelist, rows

            page_size, page_count, freelist, rows = self._deadline.retry_while_locked_until_it_passes(read)
        if not rows:
            return {}
        used_pages = max(0, page_count - freelist)
        used_bytes = used_pages * page_size
        reclaimable_budget = max(0, (used_pages - 4) * page_size) if used_pages > 4 else used_bytes
        disk_bytes = _scene_disk_bytes(self._path)
        if disk_bytes > 0:
            reclaimable_budget = min(reclaimable_budget, disk_bytes)
        weights = {row[0]: max(1, int(row[1])) for row in rows}
        total_weight = sum(weights.values())
        if total_weight <= 0 or reclaimable_budget <= 0:
            return {fp: 0 for fp in weights}
        return {fp: (reclaimable_budget * weight) // total_weight for fp, weight in weights.items()}

    def forget(self, fingerprints: Iterable[str]) -> int:
        """이 지문들의 장면을 지운다. 지운 영상 수를 돌려준다."""
        forgotten = []
        with self._db(write=True) as db:
            for fingerprint in fingerprints:
                if db.execute('SELECT 1 FROM scene_videos WHERE fingerprint = ?', (fingerprint,)).fetchone():
                    self._forget(db, fingerprint)
                    forgotten.append(fingerprint)
        for fingerprint in forgotten:
            self._invalidate(fingerprint)
        return len(forgotten)

    @contextmanager
    def defer_autocheckpoint(self):
        self._refuse_closed()
        if not self._path.exists():
            yield
            return
        previous: int | None = None
        with entry_guard(self._deadline.refuse_after):
            try:
                with ExitStack() as stack:
                    db = self._deadline.retry_while_locked_until_it_passes(
                        lambda: stack.enter_context(self._connections())
                    )
                    row = self._deadline.retry_while_locked_until_it_passes(
                        lambda: db.execute('PRAGMA wal_autocheckpoint').fetchone()
                    )
                    if row is not None:
                        previous = int(row[0])
                    self._deadline.retry_while_locked_until_it_passes(
                        lambda: db.execute('PRAGMA wal_autocheckpoint = 0')
                    )
            except sqlite3.OperationalError as error:
                self._deadline.closed_if_it_cut_the_statement(error)
                raise
        try:
            yield
        finally:
            if previous is not None:
                with self._state:
                    closed = self._closed
                if not closed:
                    try:
                        with entry_guard(self._deadline.refuse_after):
                            with ExitStack() as stack:
                                db = self._deadline.retry_while_locked_until_it_passes(
                                    lambda: stack.enter_context(self._connections())
                                )
                                self._deadline.retry_while_locked_until_it_passes(
                                    lambda: db.execute(f'PRAGMA wal_autocheckpoint = {previous}')
                                )
                    except SceneStoreClosed:
                        pass
                    except (sqlite3.Error, OSError) as error:
                        logger.warning('장면 색인 WAL 자동 체크포인트 복원 실패: %s', error)

    def compact(self, *, before_bytes: int | None = None) -> SceneCompactionOutcome:
        self._refuse_closed()
        if not self._path.exists():
            return SceneCompactionOutcome()
        with self._state:
            while (self._compacting or self._active_writes > 0) and not self._closed:
                self._deadline.refuse_after()
                self._state.wait(min(SCENE_LOCK_WAIT_SLICE_SECONDS, max(0.0, self._deadline.remaining())))
            if self._closed:
                raise SceneStoreClosed()
            self._deadline.refuse_after()
            self._compacting = True
            self._active_writes += 1
        try:
            start_bytes = _scene_disk_bytes(self._path) if before_bytes is None else before_bytes
            compaction_warning = ''
            with entry_guard(self._deadline.refuse_after):
                try:
                    self._open()
                except sqlite3.OperationalError as error:
                    self._deadline.closed_if_it_cut_the_statement(error)
                    raise
                try:
                    self._run_autocommit(lambda db: db.execute('VACUUM'))
                except sqlite3.OperationalError as error:
                    self._deadline.closed_if_it_cut_the_statement(error)
                    compaction_warning = _format_compaction_error(error)
                except (sqlite3.Error, OSError) as error:
                    compaction_warning = _format_compaction_error(error)
                if not compaction_warning:
                    wait_until = time.monotonic() + min(1.0, max(0.0, self._deadline.remaining()))
                    with self._state:
                        self._checkpointing = True
                        try:
                            while self._active_reads > 0 and not self._closed:
                                left = min(wait_until - time.monotonic(), self._deadline.remaining())
                                if left <= 0:
                                    break
                                self._state.wait(min(SCENE_LOCK_WAIT_SLICE_SECONDS, left))
                        except BaseException:
                            self._checkpointing = False
                            self._state.notify_all()
                            raise
                    try:
                        with self._state:
                            if self._closed:
                                raise SceneStoreClosed()
                        self._deadline.refuse_after()
                        try:
                            row = self._run_autocommit(
                                lambda db: db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                            )
                            if row is not None and row[0] != 0:
                                compaction_warning = (
                                    '장면 색인 항목은 지웠지만 다른 읽기 작업 때문에 저장소 파일 크기를 즉시 줄이지 못했습니다. '
                                    '잠시 뒤 다시 확인하세요.'
                                )
                        except sqlite3.OperationalError as error:
                            self._deadline.closed_if_it_cut_the_statement(error)
                            compaction_warning = _format_compaction_error(error)
                        except (sqlite3.Error, OSError) as error:
                            compaction_warning = _format_compaction_error(error)
                    finally:
                        with self._state:
                            self._checkpointing = False
                            self._state.notify_all()
            after_bytes = _scene_disk_bytes(self._path)
            return SceneCompactionOutcome(max(0, start_bytes - after_bytes), compaction_warning)
        finally:
            with self._state:
                self._checkpointing = False
                self._compacting = False
                self._active_writes -= 1
                self._state.notify_all()

    def prune(self, known: Iterable[str]) -> int:
        """known(라이브러리의 모든 영상 지문)에 없는 지문의 장면을 지운다. 지운 영상 수를 돌려준다."""
        return self.forget(self.fingerprints() - set(known))

    @property
    def cached_bytes(self) -> int:
        """지금 메모리에 둔 장면 벡터의 크기. cache_bytes를 넘지 않는다."""
        return self._cached

    def change(self, fingerprint: str) -> int:
        """이 영상의 장면이 바뀔 때마다 오르는 수. 같으면 지난번에 읽은 벡터와 같다."""
        with self._cache_lock:
            return self._changes.get(fingerprint, 0)

    def vectors(self, fingerprint: str):
        """(시각 배열, (N, D) float16 행렬). 장면이 없으면 None. 상한 안에서 바뀌기 전까지 메모리에 둔다."""
        import numpy as np
        self._refuse_closed()
        with self._cache_lock:
            cached = self._cache.get(fingerprint)
            if cached is not None:
                self._cache.move_to_end(fingerprint)
                return cached
            change = self._changes.get(fingerprint, 0)
        rows = self._select('SELECT seconds, vector FROM scene_vectors WHERE fingerprint = ? ORDER BY seconds',
                            (fingerprint,))
        if not rows:
            return None
        times = np.array([row[0] for row in rows], dtype=np.float64)
        matrix = np.frombuffer(b''.join(row[1] for row in rows), dtype=np.float16).reshape(len(rows), -1)
        value, size = (times, matrix), times.nbytes + matrix.nbytes
        with self._cache_lock:
            if (self._changes.get(fingerprint, 0) == change and size <= self._cache_limit
                    and fingerprint not in self._cache):
                self._cache[fingerprint] = value
                self._cached += size
                while self._cached > self._cache_limit:
                    _, (old_times, old_matrix) = self._cache.popitem(last=False)
                    self._cached -= old_times.nbytes + old_matrix.nbytes
        return value

    def _invalidate(self, fingerprint: str) -> None:
        with self._cache_lock:
            cached = self._cache.pop(fingerprint, None)
            if cached is not None:
                self._cached -= cached[0].nbytes + cached[1].nbytes
            self._changes[fingerprint] = self._changes.get(fingerprint, 0) + 1


def best_scenes(times, scores, *, count: int = SCENE_RESULTS_PER_VIDEO, spacing: float = SCENE_RESULT_SPACING,
                minimum: float = SCENE_MIN_SCORE) -> list[tuple[float, float]]:
    """점수가 높은 장면부터 고르되, 이미 고른 장면과 spacing초 안에 있는 장면은 건너뛴다. (시각, 점수) 목록."""
    import numpy as np
    picked: list[tuple[float, float]] = []
    for index in np.argsort(-scores, kind='stable'):
        score = float(scores[index])
        if score < minimum or len(picked) == count:
            break
        seconds = float(times[index])
        if all(abs(seconds - other) >= spacing for other, _ in picked):
            picked.append((seconds, score))
    return picked


class _VideoPicks(NamedTuple):
    scene_change_count: int
    picks: list[tuple[float, float]]


class _Scored(NamedTuple):
    matches: tuple[SceneMatch, ...]
    truncated: bool
    rescored_videos: int


class _Run:
    def __init__(self, video_id: int):
        self.video_id = video_id
        self.title = ''
        self.cancellation = Event()


class SceneIndex:
    """고른 영상을 하나씩 색인하는 뒤 작업자와 장면 찾기.

    source(video_id)는 지금 위치의 파일 내용이 영상의 지문과 같은지 확인해 경로·지문·길이·제목을 돌려주고,
    파일이 없거나 바뀌었거나 제외된 영상이면 예외를 낸다. 시작할 때와 쉬었다 이을 때마다 부른다.
    playing()이 참인 동안은 색인을 쉬었다가 재생이 끝나면 끊긴 곳부터 잇는다.
    known()은 라이브러리의 모든 영상 지문(파일 없음·제외 포함)이다. 색인 작업이 끝나면 거기 없는 지문의 장면을 지운다.
    library()는 장면을 찾을 영상 목록이다. search()가 뒤 작업자에서 부른다.
    acceleration()은 장면 색인 가속(SCENE_ACCELERATIONS)이다. 영상을 읽기 시작하거나 쉬었다 이을 때마다 부르므로,
    읽는 중에 바꾼 값은 다음 영상이나 다음에 이어 읽을 때부터 쓴다. auto에서 GPU를 열지 못하거나 읽는 중에 GPU가 실패하면
    그 장면부터 CPU로 잇고, 앱을 끌 때까지 GPU를 다시 쓰지 않는다. 벡터는 장치와 상관없이 같은 모델 키로 저장한다.
    """

    def __init__(self, data_directory: Path, media: SceneFrames, source: Callable[[int], SceneSource],
                 playing: Callable[[], bool], *, encoder: SceneEncoder | None = None,
                 prepare: Callable[[Path, Event, Callable[[float], None]], None] = prepare_model,
                 ready: Callable[[Path], bool] = model_ready,
                 damaged: Callable[[Path], bool] = discard_damaged_model,
                 known: Callable[[], Iterable[str]] | None = None,
                 library: Callable[[], Iterable[SceneVideo]] | None = None,
                 acceleration: Callable[[], str] = lambda: SCENE_ACCELERATION_DEFAULT):
        self.model_directory = data_directory / SCENE_MODEL_DIRECTORY
        self._store_path = data_directory / SCENE_INDEX_FILE
        self._store = SceneStore(self._store_path)
        self._media, self._source, self._playing = media, source, playing
        self._encoder = encoder
        self._acceleration = acceleration
        # 자동에서 GPU를 한 번 쓰지 못했으면 앱을 끌 때까지 CPU로 둔다. 영상마다 같은 실패를 되풀이하지 않는다. 색인 작업자만 읽고 쓴다.
        self._gpu_failed = False
        self._prepare, self._ready, self._damaged, self._known = prepare, ready, damaged, known
        self._lock = Condition()
        self._queue: deque[int] = deque()
        self._current: _Run | None = None
        self._worker: Thread | None = None
        # 작업자가 줄을 맡고 있는지. 이미지 모델을 내린 뒤 줄이 빈 것을 본 그 잠금 안에서 내려놓는다.
        # 모델을 내리는 동안 온 요청은 그 작업자가 이어받고, 그 뒤 정리(prune) 중에 온 요청은 새 작업자를 띄운다.
        self._working = False
        self._cleaning = False
        self._pruning = 0
        self._status = SceneIndexStatus()
        self._failures: dict[int, SceneFailure] = {}
        self._version = 0  # 새 장면이 저장될 때마다 오른다. 화면이 결과를 다시 찾을지 정한다.
        self._finished_count = 0
        self._query_ready = False
        self._closed = False
        self._library = library
        self._search = Condition()
        self._wanted: str | None = None
        self._inflight: str | None = None
        self._search_state = SceneSearchState()
        self._model_ready_when_answered: bool | None = None
        self._model_ready_announcements = 0
        self._searcher: Thread | None = None
        self._score_lock = Lock()
        self._scored_query: str | None = None
        self._scored_text = None
        self._scored: dict[str, _VideoPicks] = {}

    # --- 상태 ---

    @property
    def model_ready(self) -> bool:
        return self._ready(self.model_directory)

    @property
    def version(self) -> int:
        return self._version

    @property
    def finished_count(self) -> int:
        return self._finished_count

    def status(self) -> SceneIndexStatus:
        with self._lock:
            return replace(self._status, queued=len(self._queue), failures=tuple(self._failures.values()))

    def is_busy(self) -> bool:
        with self._lock:
            return bool(self._working or self._status.running or self._queue or self._pruning > 0)

    def store(self) -> SceneStore:
        self._refuse_closed()
        return self._store

    def _refuse_closed(self) -> None:
        if self._closed:
            raise SceneStoreClosed()

    def _read_library_unless_closed(self, read, *args):
        def attempt():
            with entry_guard(self._refuse_closed), busy_timeout(SCENE_LOCK_WAIT_SLICE_SECONDS):
                self._refuse_closed()
                return read(*args)
        return _again_while_locked(attempt)

    def indexed(self) -> set[str]:
        """장면이 있는 영상 지문. 저장소를 아직 만든 적이 없으면 빈 집합이다."""
        if not self._store_path.exists():
            return set()
        return self.store().indexed()

    def summaries(self, fingerprints: Iterable[str], *, progress: Callable[[int, int], None] = lambda done, total: None,
                  cancelled: Callable[[], bool] = lambda: False) -> dict:
        """SceneStore.summaries. 저장소를 아직 만든 적이 없으면 만들지 않고 빈 사전이다."""
        if not self._store_path.exists():
            return {}
        return self.store().summaries(fingerprints, progress=progress, cancelled=cancelled)

    def storage_disk_bytes(self) -> int:
        return _scene_disk_bytes(self._store_path) if self._store_path.exists() else 0

    def storage_fingerprints(self) -> set[str]:
        if not self._store_path.exists():
            return set()
        return self.store().fingerprints()

    def storage_fingerprint_sizes(self) -> dict[str, int]:
        """저장된 지문별 추정 바이트 크기. 저장소를 아직 만든 적이 없으면 만들지 않고 빈 사전이다."""
        if not self._store_path.exists():
            return {}
        return self.store().fingerprint_sizes()

    def forget_fingerprints(self, fingerprints: Iterable[str]) -> int:
        if not self._store_path.exists():
            return 0
        targets = set(fingerprints)
        if not targets:
            return 0
        cleaned = self.store().forget(targets)
        if cleaned > 0:
            self._version += 1
            with self._score_lock:
                for fingerprint in targets:
                    self._scored.pop(fingerprint, None)
        return cleaned

    @contextmanager
    def defer_storage_autocheckpoint(self):
        if not self._store_path.exists():
            yield
            return
        with self.store().defer_autocheckpoint():
            yield

    def compact_storage(self, *, before_bytes: int | None = None) -> SceneCompactionOutcome:
        if not self._store_path.exists():
            return SceneCompactionOutcome()
        return self.store().compact(before_bytes=before_bytes)

    @contextmanager
    def exclusive_cleanup(self):
        with self._lock:
            while self._pruning > 0 and not self._closed:
                self._lock.wait(0.05)
            if self._closed:
                raise SceneStoreClosed()
            if self._working or self._status.running or self._queue:
                raise ValueError('장면 색인이 진행 중입니다. 색인이 끝난 뒤 정리하세요.')
            if self._cleaning:
                raise ValueError('저장 공간 정리가 이미 진행 중입니다.')
            self._cleaning = True
        try:
            yield
        finally:
            with self._lock:
                self._cleaning = False
                self._lock.notify_all()

    def prune(self) -> int:
        """known()에 없는 지문의 장면을 지운다. 지운 영상 수를 돌려준다.

        지울 후보(지금 저장된 지문)를 먼저 정한 뒤 라이브러리를 읽는다. 그 사이 등록되어 색인된 영상은 후보가 아니라 남는다.
        """
        return self._prune(counted=False)

    def _prune(self, *, counted: bool) -> int:
        if not counted:
            with self._lock:
                if self._cleaning or self._closed:
                    return 0
                self._pruning += 1
        try:
            if self._known is None or not self._store_path.exists():
                return 0
            store = self.store()
            candidates = store.fingerprints()
            pruned = store.forget(candidates - set(self._read_library_unless_closed(self._known)))
            if pruned:
                self._version += 1
            return pruned
        finally:
            if not counted:
                with self._lock:
                    self._pruning -= 1
                    self._lock.notify_all()

    # --- 색인 ---

    def request(self, video_ids: Iterable[int]) -> None:
        """영상을 색인 줄 끝에 넣는다. 이미 줄에 있거나 색인 중인 영상은 건너뛴다. 모델이 없으면 먼저 내려받는다.

        지난번에 실패한 영상은 실패 기록을 지우고 다시 시도한다.
        """
        with self._lock:
            if self._closed:
                return
            if self._cleaning:
                raise ValueError('저장 공간 정리가 진행 중입니다. 정리가 끝난 뒤 다시 시도하세요.')
            # 멈춘(취소 중인) 영상을 다시 고르면 줄에 넣어 지금 실행이 끝난 뒤 이어서 한다.
            running = self._current and not self._current.cancellation.is_set()
            current = self._current.video_id if running else None
            for video_id in video_ids:
                self._failures.pop(video_id, None)
                if video_id != current and video_id not in self._queue:
                    self._queue.append(video_id)
            if self._status.phase == 'error':
                self._status = SceneIndexStatus()
            if self._queue and not self._status.running:
                self._status = SceneIndexStatus('checking')
            if self._queue and not self._working:
                self._working = True
                self._worker = Thread(target=self._work, name='scene-index', daemon=True)
                self._worker.start()

    def stop(self) -> None:
        """줄을 비우고 지금 색인을 멈춘다. 이미 저장한 장면은 남아 다음에 고르면 이어서 색인한다."""
        with self._lock:
            self._queue.clear()
            if self._current:
                self._current.cancellation.set()

    def shutdown(self, timeout: float = SCENE_SHUTDOWN_WAIT_SECONDS) -> None:
        """색인을 멈추고 저장소를 닫는다. 그 뒤의 요청은 무시한다.

        기한(지금부터 timeout초 뒤)을 먼저 저장소에 알린다(SceneStore.close_by). 멈출 수 없는 단계에 걸린 작업자는
        기한까지만 기다린다. 늦게 깨어난 작업자는 저장소를 다시 열지 못하고
        source·check·known·library도 더 부르지 않는다. 그 콜백 안에 있던 작업자는 DB 연결을 새로 잡지 못한다.
        """
        deadline = time.monotonic() + timeout
        self._store.close_by(deadline)
        with self._lock:
            self._closed = True
            worker = self._worker
            self._lock.notify_all()
        with self._search:
            searcher, self._wanted = self._searcher, None
            self._search_state = replace(self._search_state, searching=False, opening=False)
            self._search.notify_all()
        self.stop()
        for thread in (worker, searcher):
            if thread is not None:
                thread.join(max(0.0, deadline - time.monotonic()))
                if thread.is_alive():
                    logger.warning('장면 작업자(%s)가 %.0f초 안에 끝나지 않아 그대로 두고 닫습니다.', thread.name, timeout)
        self._store.close(max(0.0, deadline - time.monotonic()))

    def _set(self, **changes) -> None:
        with self._lock:
            self._status = replace(self._status, **changes)

    def _work(self) -> None:
        released = images_released = prune_started = False
        try:
            while True:
                with self._lock:
                    idle = not self._queue or self._closed
                    if idle and images_released:
                        self._current, self._working = None, False
                        self._status = SceneIndexStatus() if self._status.phase != 'error' else self._status
                        if not self._closed and self._known is not None and not self._cleaning:
                            self._pruning += 1
                            prune_started = True
                        self._lock.notify_all()
                        released = True
                        return
                    if idle:
                        # 모델을 내리는 동안 방금 끝난 영상을 다시 요청하면 색인 중으로 보고 버리지 않게 한다.
                        self._current = None
                    else:
                        run = self._current = _Run(self._queue.popleft())
                        self._status = SceneIndexStatus('checking')
                if idle:
                    # 다음 작업자가 시작할 수 있기 전에 내린다. 뒤에 내리면 그 작업자가 연 이미지 모델을 내려 버린다.
                    self._release_images()
                    images_released = True
                    continue
                images_released = False
                try:
                    if self._ensure_model(run):
                        self._index(run)
                except Exception as error:  # noqa: BLE001 - 한 영상의 실패로 줄 전체를 멈추지 않는다.
                    if self._closed:
                        continue
                    message = ' '.join(str(error).split())[:SCENE_FAILURE_MESSAGE_LENGTH] or type(error).__name__
                    if isinstance(error, SceneModelError) and error.load and self._discard_damaged_model():
                        message = '장면 검색 모델 파일이 손상되었습니다. 다시 색인을 요청하면 모델을 다시 받습니다.'
                    with self._lock:
                        self._current = None
                        stopped = run.cancellation.is_set()
                        if not stopped:
                            title = getattr(error, 'title', '') or run.title
                            self._failures[run.video_id] = SceneFailure(run.video_id, title, message)
                    if not stopped:
                        logger.warning('장면 색인 실패 (영상 %s): %s', run.video_id, error)
        finally:
            if not released:
                self._release_images()
                with self._lock:
                    self._current, self._working = None, False
                    self._lock.notify_all()
            elif prune_started:
                try:
                    self._prune(counted=True)
                except SceneStoreClosed:
                    pass
                except Exception as error:
                    logger.warning('장면 색인 정리 실패: %s', error)
                finally:
                    with self._lock:
                        self._pruning -= 1
                        self._lock.notify_all()

    def _release_images(self) -> None:
        release = getattr(self._encoder, 'release_images', None)
        if release:
            try:
                release()
            except Exception as error:  # noqa: BLE001 - 내리지 못해도 다음 요청은 받아야 한다.
                logger.warning('장면 검색 이미지 모델을 내리지 못했습니다: %s', error)

    def _discard_damaged_model(self) -> bool:
        try:
            damaged = self._damaged(self.model_directory)
        except Exception as error:
            logger.warning('장면 검색 모델 확인 실패: %s', error)
            return False
        if damaged:
            self._publish_model_ready(False)
        return damaged

    def _publish_model_ready(self, ready: bool) -> None:
        with self._search:
            self._model_ready_announcements += 1
            self._search_state = replace(self._search_state, model_ready=ready)

    def _keeping_model_ready_announced_since(self, announcements: int, state: SceneSearchState) -> SceneSearchState:
        if self._model_ready_announcements == announcements:
            return state
        return replace(state, model_ready=self._search_state.model_ready)

    def _ensure_model(self, run: _Run) -> bool:
        try:
            if self.model_ready:
                return True
            self._set(phase='download', title='', fraction=0.0, message='')
            self._prepare(self.model_directory, run.cancellation, lambda fraction: self._set(fraction=fraction))
            self._publish_model_ready(True)
            return True
        except Exception as error:
            kind = error.kind if isinstance(error, PreparationError) else ''
            message = DOWNLOAD_MESSAGES.get(kind) or f'장면 검색 모델을 준비하지 못했습니다: {error}'
            with self._lock:
                self._current = None
                failed_after_stop = run.cancellation.is_set()
                if failed_after_stop:
                    self._keep_requests_made_after_stop()
                else:
                    self._drop_requests_waiting_for_model(kind, message)
            if not failed_after_stop and kind != 'cancelled':
                logger.warning('장면 검색 모델 준비 실패: %s (%s)', kind or type(error).__name__,
                               getattr(error, 'detail', error))
            return False

    def _keep_requests_made_after_stop(self) -> None:
        self._status = SceneIndexStatus('checking') if self._queue else SceneIndexStatus()

    def _drop_requests_waiting_for_model(self, kind: str, message: str) -> None:
        self._queue.clear()
        self._status = SceneIndexStatus() if kind == 'cancelled' else SceneIndexStatus('error', message=message)

    def encoder(self) -> SceneEncoder:
        with self._lock:
            if self._encoder is None:
                self._encoder = OnnxSceneEncoder(self.model_directory)
            return self._encoder

    def _index(self, run: _Run) -> None:
        if run.cancellation.is_set():
            return
        source = self._read_library_unless_closed(self._source, run.video_id)
        run.title = source.title
        store = self.store()
        start, done = store.progress(source.fingerprint)
        if done:
            return
        source_needs_recheck = False
        while not run.cancellation.is_set():
            if self._playing():
                # 재생 중에는 쉬었다가, 재생이 끝나면 저장해 둔 곳부터 다시 읽는다.
                self._set(phase='waiting', title=source.title)
                while self._playing() and not run.cancellation.wait(SCENE_PAUSE_POLL):
                    pass
                source_needs_recheck = True
                continue
            if source_needs_recheck:
                # 설정이 바뀌었으면 모델을 새로 여느라 몇 초 걸린다. 그동안 재생 때문에 쉰다고 보이지 않게 한다.
                self._set(phase='checking')
                source = self._read_library_unless_closed(self._source, run.video_id)
                start, done = store.progress(source.fingerprint)
                if done:
                    return
                source_needs_recheck = False
            acceleration = self._read_library_unless_closed(self._acceleration)
            device, gpu_failed = self._prepare_images(acceleration)
            expected = max(1, int(source.duration // SCENE_SAMPLE_SECONDS) + 1) if source.duration > 0 else 0
            self._set(phase='indexing', title=source.title, message='', device=device, gpu_failed=gpu_failed,
                      fraction=min(1.0, start / SCENE_SAMPLE_SECONDS / expected) if expected else 0.0)
            interrupted = self._read(run, source, start, store, expected, device=device,
                                     hardware_decoding=acceleration == 'auto')
            if interrupted is None:
                return  # 멈춤
            if interrupted is False:
                if run.cancellation.is_set():
                    return
                self._read_library_unless_closed(source.check)
                if not store.finish(source.fingerprint, max(start, source.duration)):
                    raise SceneSourceError('장면을 한 장도 읽지 못했습니다. 영상을 재생할 수 있는지 확인하세요.')
                self._version += 1
                self._finished_count += 1
                return
            source_needs_recheck = True

    def _prepare_images(self, acceleration: str) -> tuple[str, bool]:
        """(이미지 모델이 도는 장치, 자동인데 GPU를 쓸 수 없는지)."""
        device = self.encoder().prepare_images('cpu' if self._gpu_failed else acceleration)
        gpu_failed = acceleration == 'auto' and device == 'cpu'
        self._gpu_failed = self._gpu_failed or gpu_failed
        return device, gpu_failed

    @staticmethod
    def _validate_image_vector(vector, expected_dim: int | None, *, on_gpu: bool = False):
        import numpy as np
        array = np.asarray(vector)
        if (array.ndim != 2 or len(array) != 1 or array.shape[1] == 0
                or not np.isfinite(array).all()
                or (expected_dim is not None and array.shape[1] != expected_dim)):
            error_type = SceneGpuError if on_gpu else SceneModelError
            raise error_type(f'장면 한 장의 벡터가 하나가 아니거나 크기가 다릅니다: {array.shape}')
        return array[0]

    def _encode_images(self, pixels, *, on_gpu: bool = False, expected_dim: int | None = None,
                       interrupted: Callable[[], bool] = lambda: False):
        try:
            raw = self.encoder().encode_images(pixels)
            return self._validate_image_vector(raw, expected_dim, on_gpu=on_gpu)
        except SceneGpuError as error:
            logger.warning('앱을 끌 때까지 장면을 CPU로 색인합니다: %s', error)
        # except를 벗어난 뒤에 연다. 안에서 열면 예외가 붙잡은 GPU 세션이 CPU 모델과 함께 메모리에 남는다.
        self._gpu_failed = True
        if self._closed or interrupted():
            return None
        self._set(device='cpu', gpu_failed=True)
        self.encoder().prepare_images('cpu')
        if self._closed or interrupted():
            return None
        return self._validate_image_vector(self.encoder().encode_images(pixels), expected_dim, on_gpu=False)

    def _read(self, run: _Run, source: SceneSource, start: float, store: SceneStore,
              expected: int, *, device: str, hardware_decoding: bool) -> float | bool | None:
        """끝까지 읽으면 False, 재생이 시작되어 끊으면 이어 읽을 시각, 멈추면 None."""
        import numpy as np

        reading = Event()

        def cancelled():
            if run.cancellation.is_set() or self._playing():
                reading.set()
            return reading.is_set()

        # ffmpeg가 다음 장면을 못 내보내고 막혀 있어도 멈춤·재생 시작을 바로 읽기에 전한다.
        done = Event()

        def watch():
            while not done.wait(SCENE_PAUSE_POLL) and not reading.is_set():
                cancelled()

        watcher = Thread(target=watch, name='scene-read-watch', daemon=True)
        watcher.start()

        frame_bytes = SCENE_FRAME_SIZE * SCENE_FRAME_SIZE * 3
        times: list[float] = []
        vectors: list = []
        sampled = start

        def encode(image: bytes):
            pixels = np.frombuffer(image, dtype=np.uint8).reshape(1, SCENE_FRAME_SIZE, SCENE_FRAME_SIZE, 3)
            expected_dim = len(vectors[0]) if vectors else None
            return self._encode_images(pixels, on_gpu=device == 'gpu' and not self._gpu_failed,
                                       expected_dim=expected_dim, interrupted=cancelled)

        def flush():
            nonlocal sampled
            if not times or run.cancellation.is_set():
                return
            self._read_library_unless_closed(source.check)
            sampled = times[-1] + SCENE_SAMPLE_SECONDS
            store.append(source.fingerprint, times, np.stack(vectors), sampled)
            self._version += 1
            if expected:
                self._set(fraction=min(1.0, sampled / SCENE_SAMPLE_SECONDS / expected))
            times.clear()
            vectors.clear()

        frames_iter = self._media.scene_frames(source.path, start=start, interval=SCENE_SAMPLE_SECONDS,
                                               size=SCENE_FRAME_SIZE, cancellation=reading, hardware=hardware_decoding)
        try:
            for seconds, image in frames_iter:
                if cancelled():
                    break
                if len(image) != frame_bytes:
                    raise RuntimeError('장면 프레임 크기가 맞지 않습니다.')
                vector = encode(image)
                if vector is None:
                    break
                vectors.append(vector)
                times.append(seconds)
                if len(times) == SCENE_SAVE_BATCH:
                    flush()
            else:
                if not cancelled():
                    flush()
                    return False
        finally:
            close = getattr(frames_iter, 'close', None)
            if close:
                close()
            done.set()
            watcher.join()
        if run.cancellation.is_set():
            return None
        flush()  # 재생이 시작되어 끊어도 이미 읽은 장면은 저장한다.
        return sampled

    # --- 찾기 ---

    @property
    def query_ready(self) -> bool:
        return self._query_ready

    def prepare_query(self) -> None:
        """검색어 모델을 미리 연다(처음 몇 초 걸림). 모델을 받지 않았으면 RuntimeError를 낸다."""
        self._open_query_model_unless(lambda: False)

    def _open_query_model_unless(self, superseded: Callable[[], bool]) -> bool:
        if self._query_ready:
            return True
        if not self.model_ready:
            raise RuntimeError("장면 검색 모델이 없습니다. 영상 메뉴의 '장면 색인 만들기'로 다시 받으세요.")
        if superseded():
            return False
        try:
            self.encoder().encode_text('')
        except SceneModelError as error:
            if error.load and self._discard_damaged_model():
                raise SceneModelError("장면 검색 모델 파일이 손상되었습니다. 영상 메뉴의 '장면 색인 만들기'로 다시 받으세요.",
                                      load=True) from error
            raise
        self._query_ready = True
        return True

    def find(self, query: str, videos: Iterable[tuple[int, str]]) -> tuple[SceneMatch, ...]:
        """videos: (영상 ID, 지문). 모델이 없거나 색인된 영상이 없거나 검색어가 비면 빈 결과다. 부른 스레드에서 찾는다."""
        if not query.strip() or not self.model_ready:
            return ()
        indexed = self.indexed()
        candidates = [SceneVideo(video_id, fingerprint) for video_id, fingerprint in videos if fingerprint in indexed]
        if not candidates:
            return ()
        return self._score(query, candidates).matches

    def _score(self, query: str, candidates: list[SceneVideo],
               superseded: Callable[[], bool] = lambda: False) -> _Scored | None:
        import numpy as np
        with self._score_lock:
            if superseded():
                return None
            if self._scored_query != query:
                text = self.encoder().encode_text(query).astype(np.float32)
                self._scored_query, self._scored_text, self._scored = query, text, {}
            text, store = self._scored_text, self.store()
            matches: list[SceneMatch] = []
            scored: dict[str, _VideoPicks] = {}
            rescored_videos = 0
            for video in candidates:
                if superseded():
                    self._scored.update(scored)
                    return None
                change = store.change(video.fingerprint)
                picked = self._scored.get(video.fingerprint)
                if picked is None or picked.scene_change_count != change:
                    stored = store.vectors(video.fingerprint)
                    picks = best_scenes(stored[0], stored[1].astype(np.float32) @ text) if stored is not None else []
                    picked = _VideoPicks(change, picks)
                    rescored_videos += 1
                scored[video.fingerprint] = picked
                matches += [SceneMatch(video.video_id, seconds, score, video.title, video.missing)
                            for seconds, score in picked.picks]
            self._scored = scored
            matches.sort(key=lambda match: -match.score)
            return _Scored(tuple(matches[:SCENE_RESULT_LIMIT]), len(matches) > SCENE_RESULT_LIMIT, rescored_videos)

    def search_state(self) -> SceneSearchState:
        with self._search:
            return self._search_state

    def search(self, query: str, *, refresh: bool = False) -> None:
        """query의 장면 결과와 장면 검색 상태(색인한 영상 수, 모델 준비 여부)를 뒤 작업자에서 새로 만들게 하고 바로 돌아온다.

        결과는 search_state()로 읽는다. 같은 검색어를 이미 찾는 중이거나, 그 결과가 지금 색인 버전과 지금 알려진 모델 준비
        상태로 만든 것이면 아무것도 하지 않으므로 주기적으로 불러도 된다.
        refresh면 이 호출 뒤에 라이브러리를 읽어 다시 찾는다. 끝난 답이 있어도, 같은 검색어를 찾는 중이어도 그렇다(찾는
        중인 것은 라이브러리를 이미 읽었을 수 있다). 아직 시작하지 않은 같은 검색어의 찾기에만 합친다.
        """
        with self._search:
            if self._closed:
                return
            state = self._search_state
            queued_and_will_read_the_library_later = self._wanted == query
            running = self._wanted is None and self._inflight == query
            answered_with_the_model_readiness_known_now = state.model_ready == self._model_ready_when_answered
            idle_with_the_current_answer = (self._wanted is None and self._inflight is None
                                            and state.query == query and state.version == self._version
                                            and answered_with_the_model_readiness_known_now)
            if queued_and_will_read_the_library_later or (not refresh and (running or idle_with_the_current_answer)):
                return
            self._wanted = query
            self._search_state = replace(state, searching=True)
            if self._searcher is None or not self._searcher.is_alive():
                self._searcher = Thread(target=self._search_work, name='scene-search', daemon=True)
                self._searcher.start()
            self._search.notify_all()

    def _superseded(self) -> bool:
        return self._wanted is not None or self._closed

    def _search_work(self) -> None:
        while True:
            with self._search:
                while self._wanted is None and not self._closed:
                    self._search.wait()
                if self._closed:
                    return
                query, self._wanted = self._wanted, None
                self._inflight = query
                version = self._version
                announcements = self._model_ready_announcements
            try:
                state = self._answer(query, version)
            except SceneStoreClosed:
                state = None
            except Exception as error:
                logger.warning('장면 찾기 실패: %s', error)
                state = SceneSearchState(query, error=f'장면을 찾지 못했습니다: {error}', version=version)
            with self._search:
                self._inflight = None
                if self._closed:
                    return
                if state is not None and self._wanted is None:
                    self._model_ready_when_answered = state.model_ready
                    self._search_state = self._keeping_model_ready_announced_since(announcements, state)
                else:
                    self._search_state = replace(self._search_state, opening=False)

    def _answer(self, query: str, version: int) -> SceneSearchState | None:
        ready = None
        try:
            ready = bool(self.model_ready)
            videos = list(self._read_library_unless_closed(self._library)) if self._library is not None else []
            known = self.indexed()
            candidates = [video for video in videos if video.fingerprint in known]
        except SceneStoreClosed:
            raise
        except Exception as error:
            logger.warning('장면 색인 읽기 실패: %s', error)
            return SceneSearchState(query, error=f'장면 색인을 읽지 못했습니다: {error}', model_ready=ready,
                                    version=version)
        found = SceneSearchState(query, indexed=len(candidates), model_ready=ready, version=version)
        if not query.strip() or not ready or not candidates:
            return found
        if self._superseded():
            return None
        try:
            if not self._query_ready:
                with self._search:
                    if self._superseded():
                        return None
                    self._search_state = replace(self._search_state, opening=True)
                if not self._open_query_model_unless(self._superseded):
                    return None
        except Exception as error:
            logger.warning('장면 검색어 모델 준비 실패: %s', error)
            ready_unless_the_failed_open_discarded_the_model = bool(self.model_ready)
            return replace(found, error=f'장면 검색을 준비하지 못했습니다: {error}',
                           model_ready=ready_unless_the_failed_open_discarded_the_model)
        try:
            scored = self._score(query, candidates, self._superseded)
        except SceneStoreClosed:
            raise
        except Exception as error:
            logger.warning('장면 찾기 실패: %s', error)
            return replace(found, error=f'장면을 찾지 못했습니다: {error}')
        if scored is None:
            return None
        matches, truncated, rescored_videos = scored
        return replace(found, matches=matches, truncated=truncated, rescored_videos=rescored_videos)

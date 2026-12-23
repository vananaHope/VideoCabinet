"""장면 검색: 고른 영상의 장면을 이미지 임베딩으로 색인하고, 말로 쓴 검색어와 닮은 장면을 찾는다.

바깥에서는 색인 요청(`request`)·멈추기(`stop`)·상태(`status`)·검색어 준비(`prepare_query`)·찾기(`find`)만 쓴다.
모델 내려받기, 재생 중 쉬기, 끊긴 곳부터 이어 색인하기, 벡터 저장은 이 모듈 안에 숨긴다.

모델은 SigLIP 2 ViT-B/16(OpenCLIP)을 Immich가 ONNX로 내보낸 것이다. 고정값은 runtime_assets.py에 있다.
벡터는 라이브러리 DB가 아닌 데이터 폴더의 scene_index.sqlite에 영상 지문(ADR 0002) 기준으로 둔다.
다시 만들 수 있는 색인이라 백업에는 들어가지 않는다.
"""

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
import json
import logging
from pathlib import Path
import shutil
import stat
import string
from threading import Event, Lock, Thread
from typing import Protocol

from .cuda_runtime import PreparationError, RuntimeDownloadAdapter
from .database import ThreadConnections
from .runtime_assets import SCENE_MODEL_FILES, SCENE_MODEL_ID, DownloadAsset

# 장면을 뽑는 간격(초). 이 간격마다 한 장을 색인하고, 그 장이 이 구간을 대표한다.
SCENE_SAMPLE_SECONDS = 2.0
# 모델 입력 크기(px). 영상 비율과 상관없이 정사각형으로 눌러 맞춘다(모델의 학습 방식, preprocess_cfg의 squash).
SCENE_FRAME_SIZE = 224
# 한 번에 저장하는 장 수. 모델에는 한 장씩 넣고(고정 배치 1) 이만큼 모이면 저장하므로 중간에 멈춰도 이 단위로 이어서 색인한다.
SCENE_BATCH = 16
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

SCENE_INDEX_FILE = 'scene_index.sqlite'
SCENE_MODEL_DIRECTORY = Path('runtime') / 'scene-model'

logger = logging.getLogger(__name__)


class SceneFrames(Protocol):
    def scene_frames(self, path: Path, *, start: float, interval: float, size: int,
                     cancellation: Event) -> Iterator[tuple[float, bytes]]: ...


class SceneEncoder(Protocol):
    def encode_images(self, pixels: 'np.ndarray') -> 'np.ndarray': ...  # noqa: F821
    def encode_text(self, text: str) -> 'np.ndarray': ...  # noqa: F821


@dataclass(frozen=True)
class SceneSource:
    path: Path
    fingerprint: str
    duration: float
    title: str


@dataclass(frozen=True)
class SceneMatch:
    video_id: int
    seconds: float
    score: float


@dataclass(frozen=True)
class SceneIndexStatus:
    """색인 진행 상태. phase: idle / checking(시작해 파일을 확인하는 중) / download / waiting(재생 중이라 쉼) / indexing / error."""
    phase: str = 'idle'
    title: str = ''
    fraction: float = 0.0
    queued: int = 0
    message: str = ''

    @property
    def running(self) -> bool:
        return self.phase in ('checking', 'download', 'waiting', 'indexing')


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
    except (OSError, ValueError):
        return False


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
    try:
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir(parents=True)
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
    except OSError as error:
        raise PreparationError('storage', error) from error
    finally:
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


class OnnxSceneEncoder:
    """ONNX Runtime CPU로 이미지와 검색어를 같은 공간의 단위 벡터로 바꾼다. 두 모델은 처음 쓸 때 연다."""

    def __init__(self, directory: Path, *, threads: int = SCENE_THREADS):
        self.directory = directory
        self.threads = threads
        self._visual = self._textual = self._tokenizer = None
        self._lock = Lock()

    def _session(self, name: str):
        try:
            import onnxruntime
            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = self.threads
            options.inter_op_num_threads = 1
            return onnxruntime.InferenceSession(str(self.directory / name), options,
                                                providers=['CPUExecutionProvider'])
        except Exception as error:
            raise SceneModelError(f'장면 검색 모델({name})을 열 수 없습니다: {error}', load=True) from error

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
        with self._lock:
            if self._visual is None:
                self._visual = self._session('visual.onnx')
            session = self._visual
        name = session.get_inputs()[0].name
        declared = session.get_outputs()[0].shape[-1]
        vectors = []
        for image in pixels:
            # mean·std 0.5: [0, 255] → [-1, 1], HWC → CHW.
            batch = (image.astype(np.float32) / 127.5 - 1.0).transpose(2, 0, 1)[np.newaxis]
            output = np.asarray(session.run(None, {name: np.ascontiguousarray(batch)})[0])
            if (output.ndim != 2 or output.shape[0] != 1 or output.shape[1] == 0
                    or (isinstance(declared, int) and output.shape[1] != declared)):
                raise SceneModelError(f'장면 검색 모델의 출력이 한 장에 벡터 하나가 아닙니다: {output.shape}')
            vectors.append(output[0])
        if not vectors:
            return np.zeros((0, declared if isinstance(declared, int) else 0), dtype=np.float32)
        return _normalized(np.stack(vectors))

    def encode_text(self, text: str):
        import numpy as np
        with self._lock:
            if self._textual is None:
                self._tokenizer, self._textual = self._text_tokenizer(), self._session('textual.onnx')
            session, tokenizer = self._textual, self._tokenizer
        model_input = session.get_inputs()[0]
        dtype = np.int64 if 'int64' in model_input.type else np.int32
        ids = np.array([tokenizer.encode(canonical_query(text)).ids], dtype=dtype)
        return _normalized(session.run(None, {model_input.name: ids})[0])[0]

    def release_images(self) -> None:
        """색인이 끝나면 이미지 모델(약 370MB)을 메모리에서 내린다. 검색어 모델은 검색에 계속 쓴다."""
        with self._lock:
            self._visual = None


def _normalized(vectors):
    import numpy as np
    vectors = np.asarray(vectors, dtype=np.float32).reshape(len(vectors), -1)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-12)


class SceneStore:
    """장면 벡터 저장소. 영상 지문마다 어디까지 색인했는지와 장면 시각별 float16 벡터를 둔다."""

    def __init__(self, path: Path, model: str = SCENE_MODEL_ID):
        self.model = model
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connections = ThreadConnections(path)
        self._connections.enable_wal()
        self._cache: dict[str, tuple] = {}
        # 지문마다 바뀐 횟수. 읽는 사이 저장이 끝나 무효화됐으면 읽은 옛 값을 캐시에 넣지 않는다.
        self._changes: dict[str, int] = {}
        self._cache_lock = Lock()
        with self._connections() as db:
            db.execute('CREATE TABLE IF NOT EXISTS scene_videos (fingerprint TEXT PRIMARY KEY, model TEXT NOT NULL, '
                       'sampled_until REAL NOT NULL, done INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS scene_vectors (fingerprint TEXT NOT NULL, seconds REAL NOT NULL, '
                       'vector BLOB NOT NULL, PRIMARY KEY (fingerprint, seconds)) WITHOUT ROWID')
            # 모델이 바뀌면 이전 벡터는 같은 공간이 아니므로 버린다.
            stale = [row[0] for row in db.execute('SELECT fingerprint FROM scene_videos WHERE model != ?', (model,))]
            for fingerprint in stale:
                self._forget(db, fingerprint)

    def close(self) -> None:
        self._connections.close()

    @staticmethod
    def _forget(db, fingerprint: str) -> None:
        db.execute('DELETE FROM scene_vectors WHERE fingerprint = ?', (fingerprint,))
        db.execute('DELETE FROM scene_videos WHERE fingerprint = ?', (fingerprint,))

    def progress(self, fingerprint: str) -> tuple[float, bool]:
        """(색인한 곳까지의 시각, 끝났는지). 처음이면 (0, False)."""
        with self._connections() as db:
            row = db.execute('SELECT sampled_until, done FROM scene_videos WHERE fingerprint = ?',
                             (fingerprint,)).fetchone()
        return (row[0], bool(row[1])) if row else (0.0, False)

    def append(self, fingerprint: str, times: Iterable[float], vectors, sampled_until: float) -> None:
        import numpy as np
        rows = [(fingerprint, float(seconds), np.asarray(vector, dtype=np.float16).tobytes())
                for seconds, vector in zip(times, vectors)]
        with self._connections() as db:
            db.executemany('INSERT OR REPLACE INTO scene_vectors (fingerprint, seconds, vector) VALUES (?, ?, ?)', rows)
            db.execute('INSERT INTO scene_videos (fingerprint, model, sampled_until, done) VALUES (?, ?, ?, 0) '
                       'ON CONFLICT(fingerprint) DO UPDATE SET sampled_until = excluded.sampled_until',
                       (fingerprint, self.model, sampled_until))
        self._invalidate(fingerprint)

    def finish(self, fingerprint: str, sampled_until: float) -> None:
        with self._connections() as db:
            db.execute('INSERT INTO scene_videos (fingerprint, model, sampled_until, done) VALUES (?, ?, ?, 1) '
                       'ON CONFLICT(fingerprint) DO UPDATE SET done = 1, sampled_until = excluded.sampled_until',
                       (fingerprint, self.model, sampled_until))
        self._invalidate(fingerprint)

    def indexed(self) -> set[str]:
        """장면이 하나라도 있는 영상 지문. 색인 도중인 영상도 들어간다."""
        with self._connections() as db:
            return {row[0] for row in db.execute('SELECT DISTINCT fingerprint FROM scene_vectors')}

    def vectors(self, fingerprint: str):
        """(시각 배열, (N, D) float16 행렬). 장면이 없으면 None. 바뀌기 전까지 메모리에 둔다."""
        import numpy as np
        with self._cache_lock:
            if fingerprint in self._cache:
                return self._cache[fingerprint]
            change = self._changes.get(fingerprint, 0)
        with self._connections() as db:
            rows = db.execute('SELECT seconds, vector FROM scene_vectors WHERE fingerprint = ? ORDER BY seconds',
                              (fingerprint,)).fetchall()
        value = None
        if rows:
            times = np.array([row[0] for row in rows], dtype=np.float64)
            matrix = np.frombuffer(b''.join(row[1] for row in rows), dtype=np.float16).reshape(len(rows), -1)
            value = (times, matrix)
        with self._cache_lock:
            if self._changes.get(fingerprint, 0) == change:
                self._cache[fingerprint] = value
        return value

    def _invalidate(self, fingerprint: str) -> None:
        with self._cache_lock:
            self._cache.pop(fingerprint, None)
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


class _Run:
    def __init__(self, video_id: int):
        self.video_id = video_id
        self.cancellation = Event()


class SceneIndex:
    """고른 영상을 하나씩 색인하는 뒤 작업자와 장면 찾기.

    source(video_id)는 영상의 경로·지문·길이·제목을 돌려주고, 파일이 없으면 예외를 낸다.
    playing()이 참인 동안은 색인을 쉬었다가 재생이 끝나면 끊긴 곳부터 잇는다.
    """

    def __init__(self, data_directory: Path, media: SceneFrames, source: Callable[[int], SceneSource],
                 playing: Callable[[], bool], *, encoder: SceneEncoder | None = None,
                 prepare: Callable[[Path, Event, Callable[[float], None]], None] = prepare_model,
                 ready: Callable[[Path], bool] = model_ready,
                 damaged: Callable[[Path], bool] = discard_damaged_model):
        self.model_directory = data_directory / SCENE_MODEL_DIRECTORY
        self._store_path = data_directory / SCENE_INDEX_FILE
        self._store: SceneStore | None = None
        self._media, self._source, self._playing = media, source, playing
        self._encoder = encoder
        self._prepare, self._ready, self._damaged = prepare, ready, damaged
        self._lock = Lock()
        self._queue: deque[int] = deque()
        self._current: _Run | None = None
        self._worker: Thread | None = None
        # 작업자가 줄을 맡고 있는지. 작업자는 줄이 빈 것을 본 그 잠금 안에서 내려놓으므로,
        # 끝나 가는 작업자(이미지 모델 내리는 중)가 있어도 새 요청은 새 작업자를 띄운다.
        self._working = False
        self._status = SceneIndexStatus()
        self._version = 0  # 새 장면이 저장될 때마다 오른다. 화면이 결과를 다시 찾을지 정한다.
        self._query_ready = False
        self._closed = False

    # --- 상태 ---

    @property
    def model_ready(self) -> bool:
        return self._ready(self.model_directory)

    @property
    def version(self) -> int:
        return self._version

    def status(self) -> SceneIndexStatus:
        with self._lock:
            return replace(self._status, queued=len(self._queue))

    def store(self) -> SceneStore:
        with self._lock:
            if self._store is None:
                self._store = SceneStore(self._store_path)
            return self._store

    def indexed(self) -> set[str]:
        """장면이 있는 영상 지문. 저장소를 아직 만든 적이 없으면 빈 집합이다."""
        if self._store is None and not self._store_path.exists():
            return set()
        return self.store().indexed()

    # --- 색인 ---

    def request(self, video_ids: Iterable[int]) -> None:
        """영상을 색인 줄 끝에 넣는다. 이미 줄에 있거나 색인 중인 영상은 건너뛴다. 모델이 없으면 먼저 내려받는다."""
        with self._lock:
            if self._closed:
                return
            # 멈춘(취소 중인) 영상을 다시 고르면 줄에 넣어 지금 실행이 끝난 뒤 이어서 한다.
            running = self._current and not self._current.cancellation.is_set()
            current = self._current.video_id if running else None
            for video_id in video_ids:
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

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            worker = self._worker
        self.stop()
        if worker is not None:
            worker.join()
        if self._store is not None:
            self._store.close()

    def _set(self, **changes) -> None:
        with self._lock:
            self._status = replace(self._status, **changes)

    def _work(self) -> None:
        released = False
        try:
            while True:
                with self._lock:
                    if not self._queue or self._closed:
                        self._current, self._working = None, False
                        self._status = SceneIndexStatus() if self._status.phase != 'error' else self._status
                        released = True
                        return
                    run = self._current = _Run(self._queue.popleft())
                    self._status = SceneIndexStatus('checking')
                try:
                    if self._ensure_model(run):
                        self._index(run)
                except Exception as error:  # noqa: BLE001 - 한 영상의 실패로 줄 전체를 멈추지 않는다.
                    logger.warning('장면 색인 실패 (영상 %s): %s', run.video_id, error)
                    if isinstance(error, SceneModelError) and error.load:
                        self._discard_damaged_model()
        finally:
            if not released:
                with self._lock:
                    self._current, self._working = None, False
            release = getattr(self._encoder, 'release_images', None)
            if release:
                release()

    def _discard_damaged_model(self) -> bool:
        try:
            return self._damaged(self.model_directory)
        except Exception as error:  # noqa: BLE001
            logger.warning('장면 검색 모델 확인 실패: %s', error)
            return False

    def _ensure_model(self, run: _Run) -> bool:
        try:
            if self.model_ready:
                return True
            self._set(phase='download', title='', fraction=0.0, message='')
            self._prepare(self.model_directory, run.cancellation, lambda fraction: self._set(fraction=fraction))
            return True
        except Exception as error:  # noqa: BLE001 - 모델이 없으면 줄의 어느 영상도 색인할 수 없다.
            kind = error.kind if isinstance(error, PreparationError) else ''
            message = DOWNLOAD_MESSAGES.get(kind) or f'장면 검색 모델을 준비하지 못했습니다: {error}'
            with self._lock:
                self._current = None
                # 멈춘 실행의 실패다. stop()이 그때의 줄을 이미 비웠으므로 지금 줄에 있는 것은 그 뒤에 들어온 요청이다.
                stopped = run.cancellation.is_set()
                if stopped:
                    self._status = SceneIndexStatus('checking') if self._queue else SceneIndexStatus()
                else:
                    self._queue.clear()
                    self._status = (SceneIndexStatus() if kind == 'cancelled' else
                                    SceneIndexStatus('error', message=message))
            if not stopped and kind != 'cancelled':
                logger.warning('장면 검색 모델 준비 실패: %s (%s)', kind or type(error).__name__,
                               getattr(error, 'detail', error))
            return False

    def encoder(self) -> SceneEncoder:
        with self._lock:
            if self._encoder is None:
                self._encoder = OnnxSceneEncoder(self.model_directory)
            return self._encoder

    def _index(self, run: _Run) -> None:
        source = self._source(run.video_id)
        store = self.store()
        start, done = store.progress(source.fingerprint)
        if done:
            return
        expected = max(1, int(source.duration // SCENE_SAMPLE_SECONDS) + 1) if source.duration > 0 else 0
        while not run.cancellation.is_set():
            # 재생 중에는 쉬었다가, 재생이 끝나면 저장해 둔 곳부터 다시 읽는다.
            while self._playing() and not run.cancellation.wait(SCENE_PAUSE_POLL):
                self._set(phase='waiting', title=source.title)
            if run.cancellation.is_set():
                return
            self._set(phase='indexing', title=source.title, message='',
                      fraction=min(1.0, start / SCENE_SAMPLE_SECONDS / expected) if expected else 0.0)
            reading = Event()
            interrupted = self._read(run, reading, source, start, store, expected)
            if interrupted is None:
                return  # 멈춤
            if interrupted is False:
                store.finish(source.fingerprint, start if expected == 0 else max(start, source.duration))
                self._version += 1
                return
            start = interrupted  # 재생이 시작되어 끊긴 곳

    def _read(self, run: _Run, reading: Event, source: SceneSource, start: float, store: SceneStore,
              expected: int) -> float | bool | None:
        """끝까지 읽으면 False, 재생이 시작되어 끊으면 이어 읽을 시각, 멈추면 None."""
        import numpy as np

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
            vector = np.asarray(self.encoder().encode_images(pixels))
            if vector.ndim != 2 or len(vector) != 1 or (vectors and vector.shape[1] != len(vectors[0])):
                raise SceneModelError(f'장면 한 장의 벡터가 하나가 아니거나 크기가 다릅니다: {vector.shape}')
            return vector[0]

        def flush():
            nonlocal sampled
            if not times:
                return
            sampled = times[-1] + SCENE_SAMPLE_SECONDS
            store.append(source.fingerprint, times, np.stack(vectors), sampled)
            self._version += 1
            if expected:
                self._set(fraction=min(1.0, sampled / SCENE_SAMPLE_SECONDS / expected))
            times.clear()
            vectors.clear()

        frames_iter = self._media.scene_frames(source.path, start=start, interval=SCENE_SAMPLE_SECONDS,
                                               size=SCENE_FRAME_SIZE, cancellation=reading)
        try:
            for seconds, image in frames_iter:
                if cancelled():
                    break
                if len(image) != frame_bytes:
                    raise RuntimeError('장면 프레임 크기가 맞지 않습니다.')
                vectors.append(encode(image))
                times.append(seconds)
                if len(times) == SCENE_BATCH:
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
        if self._query_ready:
            return
        if not self.model_ready:
            raise RuntimeError("장면 검색 모델이 없습니다. 영상 메뉴의 '장면 색인 만들기'로 다시 받으세요.")
        try:
            self.encoder().encode_text('')
        except SceneModelError as error:
            if error.load and self._discard_damaged_model():
                raise SceneModelError("장면 검색 모델 파일이 손상되었습니다. 영상 메뉴의 '장면 색인 만들기'로 다시 받으세요.",
                                      load=True) from error
            raise
        self._query_ready = True

    def find(self, query: str, videos: Iterable[tuple[int, str]]) -> tuple[SceneMatch, ...]:
        """videos: (영상 ID, 지문). 모델이 없거나 색인된 영상이 없거나 검색어가 비면 빈 결과다."""
        import numpy as np
        if not query.strip() or not self.model_ready:
            return ()
        candidates = [(video_id, fingerprint) for video_id, fingerprint in videos]
        indexed = self.indexed()
        candidates = [(video_id, fingerprint) for video_id, fingerprint in candidates if fingerprint in indexed]
        if not candidates:
            return ()
        text = self.encoder().encode_text(query).astype(np.float32)
        store = self.store()
        matches = []
        for video_id, fingerprint in candidates:
            stored = store.vectors(fingerprint)
            if stored is None:
                continue
            times, matrix = stored
            scores = matrix.astype(np.float32) @ text
            matches += [SceneMatch(video_id, seconds, score) for seconds, score in best_scenes(times, scores)]
        matches.sort(key=lambda match: -match.score)
        return tuple(matches[:SCENE_RESULT_LIMIT])

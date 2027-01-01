"""진행 막대 미리보기: 재생 중인 영상 하나의 미리보기 장면을 뒤에서 만들고 시각으로 찾는다.

바깥에서는 준비 시작(`prepare`)·멈추기(`stop`)·장면 찾기(`frame`)만 쓴다. 영상 고르기·경로와 지문 확인·
취소는 이 모듈 안에 숨긴다. 실패(파일 없음·지문 불일치·ffmpeg 실패·드라이브 분리)는 조용히 멈추고 로그만 남긴다.
"""

from bisect import bisect_left
from contextlib import ExitStack, contextmanager
import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import re
import stat
from threading import Event, Lock, Thread
import time
from typing import Protocol
from uuid import uuid4
import zipfile
import zlib

from .library import _fingerprint
from .managed_paths import linked_file, plain_directory, require_plain_directories
from .pinned_directory import PinnedDirectory

# 영상 길이와 상관없이 최대 장수와 장면 사이 최소 간격. 짧은 영상은 촘촘하고, 긴 영상도 준비 시간이 묶인다.
PREVIEW_FRAME_LIMIT = 100
PREVIEW_MIN_INTERVAL = 1.0
# 장면 그림의 긴 변 길이(px). 가로 영상은 폭이 이 값이고, 세로 영상은 높이가 이 값이다.
PREVIEW_SIZE = 160

# 저장분 형식. 장면 시각 규칙·크기·저장 방식이 바뀌면 올려 이전 저장분을 버리고 다시 만든다.
PREVIEW_CACHE_FORMAT = 1
PREVIEW_CACHE_SUFFIX = '.preview.zip'
# 저장분 폴더 전체 크기 상한(바이트). 넘으면 가장 오래 쓰지 않은 영상의 저장분부터 지운다.
PREVIEW_CACHE_LIMIT = 500 * 1024 * 1024
# 준비 도중 이만큼 새 장면이 쌓이면 저장해, 중간에 멈춰도 다음에 이어서 채운다.
PREVIEW_SAVE_EVERY = 20
# 다른 프로세스(백신·색인기)나 저장분 읽기가 대상 파일을 잠깐 잡아 바꿔치기가 접근 거부로 실패하면, 이 간격으로
# 이 횟수까지 다시 시도한다(총 1초 안팎). 넘기면 그 저장만 포기한다.
PREVIEW_SAVE_ATTEMPTS = 20
PREVIEW_SAVE_RETRY_DELAY = 0.05

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreviewFrame:
    """미리보기 장면 하나. image는 JPEG 바이트다."""
    seconds: float
    image: bytes


@dataclass(frozen=True)
class PreviewCleanupOutcome:
    cleaned: int = 0
    skipped: int = 0
    failed: int = 0
    reclaimed_bytes: int = 0


def preview_hash_for(fingerprint: str) -> str:
    return fingerprint.split(':')[-1].lower()


class PreviewMedia(Protocol):
    def capture_frames(self, path: Path, times: Iterable[float], *, size: int,
                       cancellation: Event) -> Iterator[tuple[float, bytes]]: ...


def preview_times(duration: float) -> tuple[float, ...]:
    """영상 길이를 칸으로 나눈 각 칸 가운데 시각. 길이를 모르면(0 이하) 장면이 없다."""
    if not duration or not math.isfinite(duration) or duration <= 0:
        return ()
    count = max(1, min(PREVIEW_FRAME_LIMIT, int(duration // PREVIEW_MIN_INTERVAL)))
    step = duration / count
    return tuple((index + 0.5) * step for index in range(count))


def coarse_first(times: tuple[float, ...]) -> list[float]:
    """처음·끝·가운데 → 그 사이 순서. 준비 도중에도 막대 전체에서 대충의 장면이 나온다."""
    if len(times) <= 2:
        return list(times)
    order, spans = [0, len(times) - 1], [(0, len(times) - 1)]
    while spans:
        next_spans = []
        for low, high in spans:
            if high - low < 2:
                continue
            middle = (low + high) // 2
            order.append(middle)
            next_spans += [(low, middle), (middle, high)]
        spans = next_spans
    return [times[index] for index in order]


class PreviewCache:
    """영상 지문(ADR 0002) 기준 미리보기 장면 저장분. 썸네일과 다른 폴더에 영상마다 zip 하나로 원자 교체한다.

    manifest.json에 형식·크기·장면 시각 전체와 준비된 장면 목록을 둔다. 형식이나 시각 규칙이 맞지 않거나 깨진 저장분은
    없는 것으로 보고 다시 만든다. 다시 만들 수 있는 캐시라 DB와 백업에는 들어가지 않는다.
    """

    def __init__(self, directory: Path):
        self.directory = directory
        self._locks: dict[Path, Lock] = {}  # 저장분마다 "최신인지 확인 → 바꿔치기"를 한 번에 하나만 한다.
        self._locks_lock = Lock()

    def path(self, fingerprint: str) -> Path:
        return self.directory / (preview_hash_for(fingerprint) + PREVIEW_CACHE_SUFFIX)

    def scan_entries(self) -> tuple[dict[str, int], set[str], bool]:
        """정리할 수 있는 저장분 크기(해시별), 링크된 저장분 해시, 폴더 연결 여부를 돌려준다."""
        try:
            self.directory.lstat()
        except FileNotFoundError:
            return {}, set(), False
        if not plain_directory(self.directory):
            return {}, set(), True
        cleanable: dict[str, int] = {}
        linked_hashes: set[str] = set()
        try:
            paths = list(self.directory.iterdir())
        except FileNotFoundError:
            return {}, set(), False
        for path in paths:
            if not path.name.endswith(PREVIEW_CACHE_SUFFIX):
                continue
            preview_hash = path.name.removesuffix(PREVIEW_CACHE_SUFFIX)
            if not re.fullmatch(r'[0-9a-f]{64}', preview_hash):
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
                linked_hashes.add(preview_hash)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                cleanable[preview_hash] = info.st_size
        return cleanable, linked_hashes, False

    def _manifest(self, times: tuple[float, ...]) -> dict:
        return {'format': PREVIEW_CACHE_FORMAT, 'size': PREVIEW_SIZE, 'times': list(times)}

    @staticmethod
    def _read(archive: zipfile.ZipFile, name: str, limit: int) -> bytes:
        entry = archive.getinfo(name)
        if not 0 < entry.file_size <= limit:
            raise ValueError(f'미리보기 저장분 크기가 잘못됨: {name}')
        return archive.read(entry)

    def load(self, fingerprint: str, times: tuple[float, ...]) -> dict[float, bytes]:
        path = self.path(fingerprint)
        # 읽어도 수정 시각을 바꾸거나 손상된 파일을 지우므로 연결된 저장소는 건드리지 않는다.
        try:
            if not plain_directory(self.directory) or linked_file(path):
                return {}
        except OSError:
            return {}
        try:
            with zipfile.ZipFile(path) as archive:
                # 최대 100개 시각·장면 번호와 긴 변 160px짜리 JPEG에 여유를 둔 읽기 한도.
                manifest = json.loads(self._read(archive, 'manifest.json', 16 * 1024))
                if not isinstance(manifest, dict) or any(
                        manifest.get(key) != value for key, value in self._manifest(times).items()):
                    raise ValueError('형식이 다른 저장분')
                ready = manifest['ready']
                if (not isinstance(ready, list) or len(ready) > len(times)
                        or any(type(i) is not int or not 0 <= i < len(times) for i in ready)
                        or len(set(ready)) != len(ready)):
                    raise ValueError('미리보기 장면 번호가 잘못됨')
                images = {times[i]: self._read(archive, f'{i}.jpg', 1024 * 1024) for i in ready}
            try:
                os.utime(path)  # 수정 시각을 "최근에 씀"으로 쓴다.
            except OSError:
                pass  # 갱신하지 못해도 읽은 장면은 그대로 쓴다. 정리 순서만 조금 앞당겨질 뿐이다.
            return images
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, EOFError, zlib.error, zipfile.BadZipFile) as error:
            logger.info('미리보기 저장분을 버리고 다시 만듦 (%s): %s', path.name, error)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass  # 지우지 못해도 새로 만든 저장분이 덮어쓴다.
            return {}

    def _lock(self, target: Path) -> Lock:
        with self._locks_lock:
            return self._locks.setdefault(target, Lock())

    def save(self, fingerprint: str, times: tuple[float, ...], images: dict[float, bytes], *,
             keep: Callable[[], Iterable[str] | None] = tuple, latest: Callable[[], bool] = lambda: True) -> bool:
        """저장한 뒤 상한을 넘으면 정리한다. keep()은 지금 재생 중이라 지우면 안 되는 지문들이다.

        keep()이 None이면 지울 수 없는 영상이 아직 정해지지 않은 것이라 정리를 다음 저장으로 미룬다.
        latest()가 거짓이면 같은 영상의 더 새 준비가 생긴 것이라, 그 저장분을 덮지 않고 이 저장을 건너뛰어 False를 낸다.
        """
        require_plain_directories(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.path(fingerprint)
        temporary = target.with_name(uuid4().hex + '.tmp')
        ready = [index for index, seconds in enumerate(times) if seconds in images]
        try:
            with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_STORED) as archive:
                archive.writestr('manifest.json', json.dumps({**self._manifest(times), 'ready': ready}))
                for index in ready:
                    archive.writestr(f'{index}.jpg', images[times[index]])
            if not _replace(temporary, target, self._lock(target), latest):
                return False
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # 지우지 못한 임시 파일이 원래 저장 오류(시도 횟수 포함)를 덮지 않게 한다.
        kept = keep()
        if kept is not None:
            self.prune(keep={target, *(self.path(fingerprint) for fingerprint in kept)})
        return True

    def prune(self, *, keep: set[Path]) -> None:
        """캐시가 상한을 넘으면 가장 오래 쓰지 않은 저장분부터 지운다. keep(재생 중인 영상)은 남긴다."""
        if not plain_directory(self.directory):
            return
        entries = []
        for path in self.directory.glob('*' + PREVIEW_CACHE_SUFFIX):
            if not re.fullmatch('[0-9a-f]{64}', path.name.removesuffix(PREVIEW_CACHE_SUFFIX)):
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                entries.append((info.st_mtime_ns, path.name, info.st_size, path))
        total = sum(entry[2] for entry in entries)
        for _, _, size, path in sorted(entries):
            if total <= PREVIEW_CACHE_LIMIT:
                return
            if path in keep:
                continue
            try:
                path.unlink(missing_ok=True)
                total -= size
            except OSError:
                pass  # 다른 곳에서 열린 저장분은 다음 정리에 맡긴다.


def _replace(temporary: Path, target: Path, lock: Lock, latest: Callable[[], bool]) -> bool:
    """임시 파일을 대상으로 바꿔치기한다. 접근 거부만 짧게 다시 시도하고, 그 밖의 OSError(디스크 부족 등)는 바로 낸다.

    시도마다 대상의 락 안에서 latest()를 다시 확인해, 기다리는 사이 같은 영상의 더 새 준비가 생겼으면 바꾸지 않고
    False를 낸다. 기다림은 락 밖에서 하므로 새 준비의 저장을 막지 않는다. 부르는 스레드(장면 준비 스레드)에서
    기다리고, 포기하면 시도 횟수를 담은 PermissionError를 낸다.
    """
    for attempt in range(1, PREVIEW_SAVE_ATTEMPTS + 1):
        with lock:
            if not latest():
                return False
            try:
                temporary.replace(target)
                return True
            except PermissionError as error:
                if attempt == PREVIEW_SAVE_ATTEMPTS:
                    raise PermissionError(f'{attempt}번 시도 뒤 포기: {error}') from error
        time.sleep(PREVIEW_SAVE_RETRY_DELAY)
    return False


class _Preparation:
    def __init__(self, video_id: int):
        self.video_id = video_id
        self.cancellation = Event()
        self.fingerprint: str | None = None  # 지문을 확인한 뒤 채운다.
        self.generation = 0  # 같은 지문을 준비하기 시작한 차례. 더 새 차례가 생기면 이 준비는 저장분을 덮지 않는다.
        self.times: list[float] = []  # 준비된 장면 시각(정렬)
        self.images: dict[float, bytes] = {}


class SeekPreviews:
    """PlaybackHub 리스너. 재생이 시작되면 그 영상의 장면을 뒤에서 만든다. 같은 영상이면 이어서 쓴다."""

    def __init__(self, media, source: Callable[[int], tuple[Path, str, float]], directory: Path):
        # source(video_id) -> (재생할 경로, 지문, 길이). 경로가 없으면 ValueError를 낸다.
        self._media = media
        self._source = source
        self._cache = PreviewCache(directory)
        self._lock = Lock()
        self._workers: list[Thread] = []
        self._current: _Preparation | None = None
        self._generation_by_preview_hash: dict[str, int] = {}
        self._listeners: list[Callable[[int], None]] = []
        self._cleanup_pin: PinnedDirectory | None = None
        self._cleanup_pin_state: str = ''

    def subscribe(self, listener: Callable[[int], None]) -> None:
        """새 장면이 준비될 때마다 영상 ID로 부른다. 준비 스레드에서 부르므로 화면은 자기 스레드로 넘겨야 한다."""
        self._listeners.append(listener)

    # PlaybackHub 리스너
    def playback_started(self, session, position: float) -> None:
        self.prepare(session.video_id)

    def playback_position(self, session, position: float, seeked: bool) -> None:
        pass

    def playback_ended(self, session, position: float) -> None:
        # 영상 전환(끝 → 시작)에서 같은 영상이면 이어 쓰도록 여기서는 멈추지 않는다. 재생 종료는 stop을 부른다.
        pass

    def prepare(self, video_id: int) -> None:
        """이 영상의 준비를 시작한다. 다른 영상의 준비는 취소한다. 같은 영상이면 그대로 둔다."""
        capture = getattr(self._media, 'capture_frames', None)
        with self._lock:
            current = self._current
            if current is not None and current.video_id == video_id:
                return
            if current is not None:
                current.cancellation.set()
            self._current = preparation = _Preparation(video_id)
            if capture is not None:
                worker = Thread(target=self._run, args=(preparation, capture), name='seek-preview', daemon=True)
                self._workers = [thread for thread in self._workers if thread.is_alive()]
                self._workers.append(worker)
                worker.start()

    def shutdown(self) -> None:
        self.stop()
        with self._lock:
            workers, self._workers = self._workers, []
        for worker in workers:
            worker.join()

    def stop(self) -> None:
        """준비를 멈추고 장면을 버린다."""
        with self._lock:
            current, self._current = self._current, None
        if current is not None:
            current.cancellation.set()

    def frame(self, video_id: int, seconds: float) -> PreviewFrame | None:
        """이 영상에서 이 시각에 가장 가까운 준비된 장면. 메모리의 현재 영상 목록에서만 찾는다."""
        with self._lock:
            current = self._current
            if current is None or current.video_id != video_id or not current.times:
                return None
            times = current.times
            index = bisect_left(times, seconds)
            nearby = times[max(0, index - 1):index + 1]
            nearest = min(nearby, key=lambda t: abs(t - seconds))
            return PreviewFrame(nearest, current.images[nearest])

    def _playing(self) -> tuple[str, ...] | None:
        """재생 중인 영상의 지문. 그 영상이 아직 파일 지문을 확인하는 중이면 None(정리를 미룬다)."""
        current = self._current
        if current is None:
            return ()
        return (current.fingerprint,) if current.fingerprint else None

    def _add(self, preparation: _Preparation, images: dict[float, bytes]) -> bool:
        """준비된 장면을 메모리 목록에 넣고 알린다. 이미 바뀐·취소된 준비면 False."""
        with self._lock:
            if self._current is not preparation or preparation.cancellation.is_set():
                return False
            for seconds, image in images.items():
                if seconds not in preparation.images:
                    preparation.times.insert(bisect_left(preparation.times, seconds), seconds)
                preparation.images[seconds] = image
        for listener in self._listeners:
            try:
                listener(preparation.video_id)
            except Exception:  # 알림을 받는 쪽의 실패가 준비를 멈추지 않게 한다.
                logger.exception('미리보기 장면 알림 실패')
        return True

    def scan_entries(self) -> tuple[dict[str, int], set[str], bool]:
        return self._cache.scan_entries()

    def storage_sizes(self) -> dict[str, int]:
        cleanable, _, _ = self._cache.scan_entries()
        return cleanable

    @contextmanager
    def cleanup_session(self):
        pinned: PinnedDirectory | None = None
        state = 'open'
        try:
            pinned = PinnedDirectory(self._cache.directory)
        except FileNotFoundError:
            state = 'missing'
        except NotADirectoryError:
            state = 'linked'
        except OSError:
            state = 'failed'
        previous = (self._cleanup_pin, self._cleanup_pin_state)
        self._cleanup_pin, self._cleanup_pin_state = pinned, state
        try:
            yield state
        finally:
            self._cleanup_pin, self._cleanup_pin_state = previous
            if pinned is not None:
                pinned.close()

    def _is_playing_preview_locked(self, preview_hash: str) -> bool:
        if self._current is None:
            return False
        if self._current.fingerprint is None:
            return True
        return preview_hash_for(self._current.fingerprint) == preview_hash

    def clean_preview_hashes(self, preview_hashes: Iterable[str]) -> PreviewCleanupOutcome:
        candidates = sorted({h.lower() for h in preview_hashes})
        if not candidates:
            return PreviewCleanupOutcome()
        with ExitStack() as stack:
            if self._cleanup_pin_state:
                pin_state = self._cleanup_pin_state
                pinned_dir = self._cleanup_pin
            else:
                pin_state = stack.enter_context(self.cleanup_session())
                pinned_dir = self._cleanup_pin
            if pin_state == 'missing':
                return PreviewCleanupOutcome()
            if pin_state == 'linked':
                return PreviewCleanupOutcome(skipped=len(candidates))
            if pin_state == 'failed' or pinned_dir is None:
                return PreviewCleanupOutcome(failed=len(candidates))
            cleaned = skipped = failed = reclaimed_bytes = 0
            for preview_hash in candidates:
                file_name = preview_hash + PREVIEW_CACHE_SUFFIX
                target = self._cache.directory / file_name
                with self._cache._lock(target):
                    with self._lock:
                        if self._is_playing_preview_locked(preview_hash):
                            skipped += 1
                            continue
                    try:
                        with pinned_dir.open_file(file_name) as target_file:
                            if not target_file.is_plain_regular_file:
                                skipped += 1
                                continue
                            with self._lock:
                                if self._is_playing_preview_locked(preview_hash):
                                    skipped += 1
                                    continue
                                self._generation_by_preview_hash[preview_hash] = (
                                    self._generation_by_preview_hash.get(preview_hash, 0) + 1
                                )
                            file_size = target_file.size
                            target_file.delete()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        failed += 1
                    else:
                        cleaned += 1
                        reclaimed_bytes += file_size
            return PreviewCleanupOutcome(cleaned, skipped, failed, reclaimed_bytes)

    def _latest(self, preparation: _Preparation) -> bool:
        with self._lock:
            if preparation.fingerprint is None:
                return False
            return self._generation_by_preview_hash.get(preview_hash_for(preparation.fingerprint)) == preparation.generation

    def _save(self, preparation: _Preparation, times: tuple[float, ...], images: dict[float, bytes]) -> bool:
        """저장 실패(디스크 부족·권한)는 캐시만 포기하고 메모리의 장면 준비는 계속한다. 저장했으면 True.

        같은 영상을 다시 열어 더 새 준비가 생겼으면 그 준비의 저장분을 덮지 않도록 이 저장을 건너뛴다.
        """
        try:
            saved = self._cache.save(preparation.fingerprint, times, images, keep=self._playing,
                                     latest=lambda: self._latest(preparation))
            if not saved:
                logger.info('미리보기 저장을 건너뜀: 같은 영상의 더 새 준비가 있음 (영상 %s)', preparation.video_id)
            return saved
        except OSError as error:
            logger.info('미리보기 저장분을 쓰지 못함: %s', error)
            return False

    def _run(self, preparation: _Preparation, capture) -> None:
        cancellation = preparation.cancellation
        try:
            path, fingerprint, duration = self._source(preparation.video_id)
            if cancellation.is_set():
                return
            if _fingerprint(path) != fingerprint:
                logger.info('미리보기 장면을 만들지 않음: 지문이 다른 파일 (영상 %s)', preparation.video_id)
                return
            preview_hash = preview_hash_for(fingerprint)
            with self._lock:
                # 지문을 확인하는 사이 멈추거나 바뀐 준비는 차례를 올리지 않는다. 올리면 그 사이 같은 영상으로
                # 다시 시작한 새 준비의 저장이 모두 낡은 것으로 건너뛰어진다.
                if cancellation.is_set() or self._current is not preparation:
                    return
                preparation.generation = self._generation_by_preview_hash.get(preview_hash, 0) + 1
                self._generation_by_preview_hash[preview_hash] = preparation.generation
                preparation.fingerprint = fingerprint
            times = preview_times(duration)
            images = self._cache.load(fingerprint, times)
            if images and not self._add(preparation, images):
                return
            missing = [seconds for seconds in coarse_first(times) if seconds not in images]
            if not missing:
                return
            # attempted: 마지막으로 저장을 시도한(또는 읽어 온) 장면 수. 장면은 늘기만 하므로 수가 같으면 같은 묶음이다.
            # 저장이 실패해도 같은 묶음을 곧바로 다시 쓰지 않고, 빠진 장면은 다음 저장이나 마지막 저장에 함께 들어간다.
            attempted = len(images)
            try:
                for seconds, image in capture(path, missing, size=PREVIEW_SIZE, cancellation=cancellation):
                    if cancellation.is_set() or not self._add(preparation, {seconds: image}):
                        return
                    images[seconds] = image
                    # 모두 모인 묶음은 아래 마지막 저장이 한 번만 쓴다.
                    if len(images) - attempted >= PREVIEW_SAVE_EVERY and len(images) < len(times):
                        self._save(preparation, times, images)
                        attempted = len(images)
            finally:
                # 마치거나 취소·실패로 멈춰도 만든 만큼 남겨 다음에 이어서 채운다.
                if len(images) != attempted:
                    self._save(preparation, times, images)
        except (OSError, ValueError, RuntimeError) as error:
            if not cancellation.is_set():
                logger.info('미리보기 장면 준비를 멈춤 (영상 %s): %s', preparation.video_id, error)

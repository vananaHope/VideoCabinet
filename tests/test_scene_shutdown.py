"""장면 색인의 종료: 멈출 수 없는 단계에 걸려 있어도 기한 안에 끝나고, 늦게 깨어난 작업자가 닫힌 DB를 다시 열지 않는다."""
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread, enumerate as threads
import time

import pytest

from my_video_manager.scene_index import SceneIndex, SceneSource, SceneStore
from test_scene_index import FakeEncoder, FakeMedia, wait_until

# 종료가 기한(몇 초) 안에 끝났는지 볼 때의 여유. 이 안에 끝나지 않으면 끝없이 기다리는 것이다.
BOUND = 10


class Hang:
    """멈춤 신호를 듣지 않는 바깥 호출(네트워크 드라이브의 파일 확인, 모델 로드, 추론) 흉내."""

    def __init__(self):
        self.entered, self.release = Event(), Event()

    def __call__(self, *args, **kwargs):
        self.entered.set()
        self.release.wait(60)


def shutdown_within_bound(index):
    closing = Thread(target=index.shutdown, daemon=True)
    started = time.monotonic()
    closing.start()
    closing.join(BOUND)
    return not closing.is_alive(), time.monotonic() - started


def workers_ended(earlier):
    """earlier(테스트를 시작할 때 이미 있던 스레드) 말고는 장면 작업자가 남지 않았는지.

    같은 프로세스에서 먼저 돈 테스트가 닫지 않은 코어의 작업자는 이 테스트의 것이 아니다.
    """
    return wait_until(lambda: not any(thread.name.startswith('scene-') and thread not in earlier for thread in threads()),
                      seconds=10)


def stuck_index(tmp_path, stage, hang):
    """stage에서 hang에 걸리는 색인. (index, 깨어난 뒤 불린 바깥 호출 기록)"""
    calls = []
    media = FakeMedia({'a.mp4': [1] * 20})
    encoder = FakeEncoder()
    kwargs = {'ready': lambda directory: True}

    def source(video_id):
        calls.append('source')
        if stage == 'source':
            hang()
        return SceneSource(Path('a.mp4'), 'v1:a', 40.0, 'a', lambda: calls.append('check'))

    if stage == 'ready':
        kwargs['ready'] = lambda directory: hang() or True
    if stage == 'prepare':
        kwargs.update(ready=lambda directory: False, prepare=hang)
    if stage == 'frames':
        frames = media.scene_frames

        def stuck_frames(path, **options):
            for count, item in enumerate(frames(path, **options)):
                if count == 17:
                    hang()
                yield item

        media.scene_frames = stuck_frames
    if stage == 'encode':
        encode = encoder.encode_images
        encoder.encode_images = lambda pixels: (hang() if len(encoder.batches) == 17 else None) or encode(pixels)
    index = SceneIndex(tmp_path, media, source, lambda: False, encoder=encoder, known=lambda: calls.append('known') or [],
                       **kwargs)
    return index, calls


@pytest.mark.parametrize('stage', ['source', 'ready', 'prepare', 'frames', 'encode'])
def test_shutdown_ends_within_the_deadline_while_the_worker_is_stuck_and_the_late_worker_touches_nothing(tmp_path, stage):
    hang, earlier = Hang(), set(threads())
    index, calls = stuck_index(tmp_path, stage, hang)
    index.request([1])
    try:
        assert hang.entered.wait(5)
        ended, seconds = shutdown_within_bound(index)
        assert ended, f'{stage}: 종료가 {BOUND}초 안에 끝나지 않았다'

        database, moved = tmp_path / 'scene_index.sqlite', tmp_path / 'moved.sqlite'
        if database.exists():
            os.replace(database, moved)  # 닫혀 있어야 옮길 수 있다(Windows).
        before = list(calls)
    finally:
        hang.release.set()
    assert workers_ended(earlier)
    # 늦게 깨어난 작업자는 저장소를 다시 열지 않고, 라이브러리 쪽(source·check·known)도 더 부르지 않는다.
    assert not database.exists() and calls == before
    if moved.exists():
        store = SceneStore(moved)
        stored = store.vectors('v1:a')
        store.close()
        assert stored is not None and stored[0].tolist() == [2.0 * i for i in range(16)]  # 닫기 전에 저장한 것만 있다.


def test_requests_after_shutdown_are_ignored_and_the_store_stays_closed(tmp_path):
    media = FakeMedia({'a.mp4': [1, 1]})
    index = SceneIndex(tmp_path, media, lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 4.0, 'a'), lambda: False,
                       encoder=FakeEncoder(), ready=lambda directory: True)
    index.request([1])
    assert wait_until(lambda: not index.status().running)
    store = index.store()
    index.shutdown()
    index.request([1])
    assert not index.status().running and media.seen == [('a.mp4', 0.0), ('a.mp4', 2.0)]
    for use in (lambda: store.progress('v1:a'), lambda: store.vectors('v1:a'), store.indexed,
                lambda: store.append('v1:a', [4.0], [[1.0]], 6.0), lambda: store.finish('v1:a', 6.0),
                lambda: store.prune([]), index.store, index.indexed):
        with pytest.raises(RuntimeError, match='닫'):
            use()
    os.replace(tmp_path / 'scene_index.sqlite', tmp_path / 'moved.sqlite')
    index.shutdown()  # 두 번 불러도 된다.


CHILD = r'''
import json, os, sys, threading, time
from pathlib import Path
from threading import Event

sys.path.insert(0, sys.argv[1])
data, mode = Path(sys.argv[2]), sys.argv[3]
entered, never = Event(), Event()

def hang(*args, **kwargs):
    entered.set()
    never.wait()

from test_scene_index import FakeEncoder, FakeMedia
result = {}
if mode == 'index':
    from my_video_manager.scene_index import SceneIndex, SceneSource
    encoder = FakeEncoder()
    encoder.encode_images = hang
    index = SceneIndex(data, FakeMedia({'a.mp4': [1] * 4}), lambda video_id: SceneSource(Path('a.mp4'), 'v1:a', 8.0, 'a'),
                       lambda: False, encoder=encoder, ready=lambda directory: True)
    index.request([1])
    assert entered.wait(10)
    started = time.monotonic()
    index.shutdown()
    result['shutdown'] = time.monotonic() - started
else:
    from my_video_manager.core import AppCore
    from test_library import NOW, Media, video_file

    class SceneMedia(Media, FakeMedia):
        def __init__(self):
            Media.__init__(self)
            FakeMedia.__init__(self, {'a.mkv': [1] * 4})
            self.duration = 60

    encoder = FakeEncoder()
    core = AppCore(media=SceneMedia(), clock=lambda: NOW, database=data / 'library.sqlite3', scene_encoder=encoder)
    path = video_file(data / 'videos', 'a.mkv', b'a.mkv')
    core.add_file(path)
    video, = core.videos()
    if mode == 'core-file':
        # 네트워크 드라이브처럼 파일 확인이 돌아오지 않는다.
        stat = Path.stat
        Path.stat = lambda self, **kwargs: hang() if self.name == 'a.mkv' else stat(self, **kwargs)
    else:
        encoder.encode_images = hang
    core.request_scene_index([video.id])
    assert entered.wait(10)
    started = time.monotonic()
    core.close()
    result['shutdown'] = time.monotonic() - started
    # 닫혔으면 다음 실행(백업 복원 등)이 DB 파일을 옮길 수 있다.
    os.replace(data / 'library.sqlite3', data / 'library.moved')
if (data / 'scene_index.sqlite').exists():
    os.replace(data / 'scene_index.sqlite', data / 'scene_index.moved')
result['stuck'] = sorted(thread.name for thread in threading.enumerate() if thread.name.startswith('scene-'))
print(json.dumps(result), flush=True)
'''


@pytest.mark.parametrize('mode', ['index', 'core-file', 'core-encode'])
def test_process_exits_within_the_deadline_while_the_scene_worker_is_stuck(tmp_path, mode):
    """멈출 수 없는 작업에 걸린 채로 닫아도 프로세스가 끝난다(앱 종료, 인스턴스 잠금 해제, 재실행을 막지 않는다)."""
    script = tmp_path / 'child.py'
    script.write_text(CHILD, encoding='utf-8')
    started = time.monotonic()
    try:
        done = subprocess.run([sys.executable, str(script), str(Path(__file__).parent), str(tmp_path / 'data'), mode],
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=40)
    except subprocess.TimeoutExpired as error:
        pytest.fail(f'프로세스가 40초 안에 끝나지 않았다: {error.stdout!r} {error.stderr!r}')
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result['shutdown'] < BOUND and result['stuck'] == ['scene-index']  # 걸린 작업자를 둔 채 끝났다.
    assert time.monotonic() - started < 40
    assert not (tmp_path / 'data' / 'scene_index.sqlite').exists() and not (tmp_path / 'data' / 'library.sqlite3').exists()

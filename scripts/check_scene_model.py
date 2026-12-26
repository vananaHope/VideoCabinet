"""실제 장면 검색 모델로 합성 영상을 색인하고 한국어·영어 검색어로 찾아 본다. 창을 띄우지 않는다.

    python scripts/check_scene_model.py --model-directory <폴더>
    python scripts/check_scene_model.py --model-directory <폴더> --compare-gpu [영상 ...]

--compare-gpu는 합성 영상과 준 영상의 장면을 GPU(DirectML)와 CPU에서 각각 벡터로 바꿔, 장면마다 코사인 유사도가
GPU_CPU_MIN_COSINE 이상이고 검색어마다 실제 검색 경로(SceneStore float16 저장·점수 하한·20초 간격·영상당 3개·통합 상한)로
찾은 상위 장면 순위가 같은지 본다. GPU로 돌지 않으면 실패한다. GPU가 있는 Windows PC에서 쓴다.

모델 폴더에 받아 둔 모델이 있으면 그대로 쓰고, 폴더가 없거나 비어 있으면 내려받아 해시를 확인한다.
받아 둔 모델이 아닌 다른 것이 든 폴더는 쓰지 않고 실패한다. 모델 폴더는 지우지 않는다. 원래 있던 빈 폴더도 그대로 쓴다.
내려받을 때는 모델 폴더 옆에 이 스크립트가 새로 만든 폴더 안에서 받고, 다 받아 확인한 파일만 모델 폴더 안으로 옮긴다.
완료 표시(ready.json)는 마지막에 옮긴다. 옮기다 실패하면 이번에 옮긴 파일만 하나씩 거두고, 거두지 못한 것은 경로를 경고로 알린다.
이 스크립트가 만들지 않은 폴더와 파일은 지우지 않는다.
영상과 장면 DB는 임시 폴더에 만들고 끝나면 지운다. 결과는 표준 출력에 JSON 한 줄로 내고, 통과하면 0으로 끝난다.
통과 여부는 공개 검색 결과(search_state().matches)의 1위가 기대한 구간인지로 정한다.
SCENE_MIN_SCORE는 바꾸지 않는다. 저장한 벡터로 직접 잰 가장 높은 점수가 그 값 위인지 아래인지만 적는다.
"""
import argparse
from contextlib import contextmanager
import json
import logging
import math
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from threading import Lock
from typing import NamedTuple

from my_video_manager.adapters import FFmpegMediaReader
from my_video_manager.cuda_runtime import PreparationError
from my_video_manager.scene_index import (SCENE_FRAME_SIZE, SCENE_MIN_SCORE, SCENE_RESULT_LIMIT, SCENE_RESULT_SPACING,
                                          SCENE_RESULTS_PER_VIDEO, SCENE_SAMPLE_SECONDS, SCENE_SAVE_BATCH, OnnxSceneEncoder,
                                          SceneIndex, SceneModelError, SceneSource, SceneVideo, model_ready, prepare_model)

class SyntheticVideo(NamedTuple):
    name: str
    lavfi_inputs: tuple[str, ...]


class Query(NamedTuple):
    language: str
    text: str
    best_video: str
    best_from_seconds: float
    best_to_seconds: float


VIDEOS = (
    SyntheticVideo('colors.mp4', ('color=c=red:s=320x240:r=5:d=20', 'color=c=blue:s=320x240:r=5:d=20')),
    SyntheticVideo('pattern.mp4', ('testsrc2=size=320x240:rate=5:duration=36',)),
)
QUERIES = (
    Query('ko', '빨간색 화면', 'colors.mp4', 0.0, 18.0),
    Query('en', 'a solid red screen', 'colors.mp4', 0.0, 18.0),
    Query('ko', '파란색 화면', 'colors.mp4', 20.0, 38.0),
    Query('en', 'a solid blue screen', 'colors.mp4', 20.0, 38.0),
)
INDEX_TIMEOUT = 1800
# GPU와 CPU 벡터가 같은 공간에 있다고 볼 기준(#540).
GPU_CPU_MIN_COSINE = 0.995
# 동점 허용치: float16 저장 오차(768d 10만 쌍 최대 3.1e-5, 실제 모델 CPU 2.2e-5) +
# 이 PC 실제 GPU/CPU 장치 오차(83장면×10검색어 저장 전 최대 4.6e-7, float16 저장 뒤 최대 5.5e-6) +
# 다른 GPU·드라이버 차이를 위한 여유를 합쳐 0.0002로 둔다.
GPU_CPU_SCORE_TIE = 0.0002
SEARCH_TIMEOUT = 300


def make_video(ffmpeg, path, inputs):
    command = [ffmpeg, '-v', 'error', '-y']
    for source in inputs:
        command += ['-f', 'lavfi', '-i', source]
    if len(inputs) > 1:
        streams = ''.join(f'[{number}:v]' for number in range(len(inputs)))
        command += ['-filter_complex', f'{streams}concat=n={len(inputs)}:v=1[v]', '-map', '[v]']
    subprocess.run(command + ['-pix_fmt', 'yuv420p', str(path)], check=True, capture_output=True)


def model_input(directory, name):
    import onnxruntime
    session = onnxruntime.InferenceSession(str(directory / name), providers=['CPUExecutionProvider'])
    declared, output = session.get_inputs()[0], session.get_outputs()[0]
    return {'name': declared.name, 'type': declared.type, 'shape': list(declared.shape), 'output_shape': list(output.shape)}


def wait(predicate, seconds):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def download_model(model_directory, cancellation, progress, *, prepare=prepare_model):
    try:
        model_directory.parent.mkdir(parents=True, exist_ok=True)
        own = Path(tempfile.mkdtemp(prefix=f'{model_directory.name}.check-', dir=model_directory.parent))
    except OSError as error:
        raise PreparationError('storage', error) from error
    moved, created = [], False
    try:
        prepare(own / 'model', cancellation, progress)
        created = not model_directory.exists()
        model_directory.mkdir(exist_ok=True)
        names = sorted(path.name for path in (own / 'model').iterdir())
        for name in [name for name in names if name != 'ready.json'] + ['ready.json']:
            target = model_directory / name
            if target.exists():
                raise FileExistsError(f'모델 폴더에 이미 있습니다: {target}')
            (own / 'model' / name).rename(target)
            moved.append(target)
    except BaseException as error:
        left = []
        for target in reversed(moved):
            try:
                target.unlink(missing_ok=True)
            except OSError:
                left.append(target)
        if created:
            try:
                model_directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError:
                left.append(model_directory)
        if left:
            logging.getLogger(__name__).warning('모델을 옮기다 실패했는데 거두지 못하고 남은 것이 있습니다: %s',
                                                ', '.join(map(str, left)))
        if isinstance(error, OSError):
            raise PreparationError('storage', error) from error
        raise
    finally:
        shutil.rmtree(own, ignore_errors=True)


def search_problem(query, matches):
    """공개 검색 결과로 본 문제. 결과가 없거나 1위가 기대한 영상·구간이 아니면 그 까닭을, 맞으면 None을 돌려준다."""
    if not matches:
        return f'{query.text}: 찾은 장면이 없습니다 (기대 {query.best_video} {query.best_from_seconds}~{query.best_to_seconds}초).'
    top = matches[0]
    if top.title != query.best_video or not query.best_from_seconds <= top.seconds <= query.best_to_seconds:
        return (f'{query.text}: 검색 결과 1위가 {top.title} {top.seconds}초입니다 '
                f'(기대 {query.best_video} {query.best_from_seconds}~{query.best_to_seconds}초).')
    return None


class _QueryEncoder:
    def __init__(self, vectors):
        self._vectors = vectors

    def encode_text(self, text):
        return self._vectors[text]


def rank_problem(cpu_scores, gpu_matches, *, names=None, count=SCENE_RESULT_LIMIT,
                 per_video=SCENE_RESULTS_PER_VIDEO, spacing=SCENE_RESULT_SPACING,
                 minimum=SCENE_MIN_SCORE, tie=GPU_CPU_SCORE_TIE):
    """GPU의 실제 검색 결과(gpu_matches)가 CPU의 저장 점수로도 허용치 이내의 유효한 순위인지 본다.

    cpu_scores: {video_id: (times, scores)} (CPU SceneStore의 float16 벡터로 계산한 점수).
    앞선 동점 선택이 20초 간격·영상당 제한으로 후보를 줄인 상태에서도, 각 순위가 남은 유효 후보 중 최고 점수와 tie 이내여야 한다.
    다르면 그 까닭을, 맞으면 None을 돌려준다.
    """
    import numpy as np

    def label(video_id, seconds):
        name = (names or {}).get(video_id) or f'영상 {video_id}'
        return f'{name} {seconds:g}초'

    if len(gpu_matches) > count:
        return f'GPU 검색 결과가 상한 {count}개를 넘습니다 ({len(gpu_matches)}개).'

    by_time, sorted_entries = {}, {}
    for video_id, (times, scores) in cpu_scores.items():
        times_arr = np.asarray(times, dtype=np.float64)
        scores_arr = np.asarray(scores, dtype=np.float32)
        by_time[video_id] = {float(seconds): float(score) for seconds, score in zip(times_arr, scores_arr)}
        order = np.argsort(-scores_arr, kind='stable')
        sorted_entries[video_id] = [(float(times_arr[i]), float(scores_arr[i])) for i in order]

    picked: dict[int, list[float]] = {}

    def best_eligible():
        best = None
        for video_id, entries in sorted_entries.items():
            chosen = picked.get(video_id, ())
            if len(chosen) >= per_video:
                continue
            for seconds, score in entries:
                if not math.isfinite(score):
                    continue
                if all(abs(seconds - other) >= spacing for other in chosen):
                    if best is None or score > best[0]:
                        best = (score, video_id, seconds)
                    break
        return best

    for rank, match in enumerate(gpu_matches, 1):
        video_id, seconds = match.video_id, float(match.seconds)
        video_scores = by_time.get(video_id)
        actual = None if video_scores is None else video_scores.get(seconds)
        if actual is None:
            return f'{rank}위({label(video_id, seconds)})가 CPU 저장소에 없습니다.'
        if not math.isfinite(match.score):
            return f'{rank}위({label(video_id, seconds)})의 GPU 점수가 숫자가 아닙니다.'
        if not math.isfinite(actual):
            return f'{rank}위({label(video_id, seconds)})의 CPU 점수가 숫자가 아닙니다.'
        chosen = picked.get(video_id, ())
        if len(chosen) >= per_video or any(abs(seconds - other) < spacing for other in chosen):
            return f'{rank}위({label(video_id, seconds)})가 검색 규칙(간격 {spacing:g}초·영상당 {per_video}개)에 어긋납니다.'
        if actual < minimum - tie:
            return f'{rank}위 GPU가 고른 {label(video_id, seconds)}의 CPU 점수가 {actual:.4f}로 하한({minimum})보다 낮습니다.'
        best = best_eligible()
        if best is not None and best[0] - actual > tie:
            return (f'{rank}위가 CPU 기준 최고 유효 후보 {label(best[1], best[2])}({best[0]:.4f}) 대신 '
                    f'GPU가 {label(video_id, seconds)}(CPU 점수 {actual:.4f})를 골랐습니다.')
        picked.setdefault(video_id, []).append(seconds)

    if len(gpu_matches) < count:
        remaining = best_eligible()
        if remaining is not None and remaining[0] > minimum + tie:
            return (f'{len(gpu_matches) + 1}위 후보 {label(remaining[1], remaining[2])}(CPU 점수 {remaining[0]:.4f})가 '
                    f'GPU 검색 결과에서 빠졌습니다.')
    return None


class _RecordingEncoder:
    def __init__(self, inner):
        self._inner = inner
        self._lock = Lock()
        self._current = ''
        self._devices: list[str] = []

    @property
    def devices(self) -> list[str]:
        with self._lock:
            return list(self._devices)

    @property
    def device(self) -> str:
        return '->'.join(self.devices)

    def prepare_images(self, acceleration):
        device = self._inner.prepare_images(acceleration)
        with self._lock:
            self._current = device
        return device

    def encode_images(self, pixels):
        vectors = self._inner.encode_images(pixels)
        if len(vectors) > 0:
            with self._lock:
                if self._current and (not self._devices or self._devices[-1] != self._current):
                    self._devices.append(self._current)
        return vectors

    def encode_text(self, text):
        return self._inner.encode_text(text)

    def release_images(self):
        release = getattr(self._inner, 'release_images', None)
        if release:
            release()


def gpu_decodes(media, path):
    """첫 프레임을 D3D11VA로 풀 수 있는지. 프레임이 GPU 메모리에 있어야만 되는 명령이라 ffmpeg가 말없이 CPU로 바꾸면 실패한다."""
    return any(subprocess.run(
        [media.ffmpeg, '-v', 'error', '-nostdin', '-hwaccel', 'd3d11va', '-hwaccel_output_format', 'd3d11', '-i', str(path),
         '-map', '0:V:0', '-frames:v', '1', '-vf', f'hwdownload,format={pixel_format}', '-f', 'null', '-'],
        capture_output=True).returncode == 0 for pixel_format in ('nv12', 'p010le'))


@contextmanager
def decoding_fallbacks():
    """그 사이 GPU 디코딩이 실패해 CPU로 바꾼 까닭을 모은다."""
    reasons, handler = [], logging.Handler()
    handler.emit = lambda record: reasons.append(record.getMessage())
    adapters = logging.getLogger('my_video_manager.adapters')
    adapters.addHandler(handler)
    try:
        yield reasons
    finally:
        adapters.removeHandler(handler)


def compare_gpu(model_directory, media, paths, *, encoder=None):
    """(결과, 문제 목록). 영상마다 색인과 같은 간격으로 장면을 읽어 두 장치의 벡터와 실제 검색 결과를 견준다.

    gpu 쪽은 `자동`과 같이 GPU로 디코딩하고 GPU로 인코딩한다. cpu 쪽은 둘 다 CPU다.
    """
    import numpy as np
    from threading import Event

    encoder = encoder or OnnxSceneEncoder
    gpu, cpu = encoder(model_directory), encoder(model_directory)
    try:
        try:
            if gpu.prepare_images('auto') != 'gpu':
                return {}, ['GPU(DirectML)로 이미지 모델을 열지 못해 GPU와 CPU를 견주지 못했습니다.']
            cpu.prepare_images('cpu')
            texts = {query.text: cpu.encode_text(query.text).astype(np.float32) for query in QUERIES}
        except SceneModelError as error:
            return {}, [f'GPU/CPU 비교 모델을 준비하지 못했습니다: {error}']
        result = {'min_cosine_required': GPU_CPU_MIN_COSINE, 'score_tie': GPU_CPU_SCORE_TIE, 'videos': [], 'queries': []}
        problems = []
        text_encoder = _QueryEncoder(texts)
        with tempfile.TemporaryDirectory(prefix='mvm-scene-compare-') as temp_dir:
            root = Path(temp_dir)
            indices = {
                name: SceneIndex(root / name, media, lambda video_id: None, lambda: False,
                                 encoder=text_encoder, ready=lambda directory: True)
                for name in ('cpu', 'gpu')
            }
            try:
                video_pairs, names, aborted = [], {}, False
                for video_id, path in enumerate(paths, 1):
                    samples, decode_seconds, seconds_spent, vectors, pixels, fallbacks = {}, {}, {}, {}, {}, []
                    # GPU를 먼저 읽는다. 나중에 읽는 쪽은 파일 캐시 덕을 보므로 GPU가 빠르다는 결과가 부풀지 않는다.
                    for name in ('gpu', 'cpu'):
                        started = time.perf_counter()
                        with decoding_fallbacks() as reasons:
                            samples[name] = list(media.scene_frames(path, start=0.0, interval=SCENE_SAMPLE_SECONDS,
                                                                    size=SCENE_FRAME_SIZE, cancellation=Event(),
                                                                    hardware=name == 'gpu'))
                        fallbacks += reasons
                        decode_seconds[name] = round(time.perf_counter() - started, 2)
                    if not samples['cpu']:
                        problems.append(f'{path.name}: 장면을 읽지 못했습니다.')
                        continue
                    times = [float(seconds) for seconds, _ in samples['cpu']]
                    if times != [float(seconds) for seconds, _ in samples['gpu']]:
                        problems.append(f"{path.name}: GPU로 읽은 장면 {len(samples['gpu'])}개와 CPU로 읽은 장면 "
                                        f"{len(times)}개의 시각이 다릅니다.")
                        continue
                    for name, device in (('gpu', gpu), ('cpu', cpu)):
                        pixels[name] = np.frombuffer(b''.join(image for _, image in samples[name]), dtype=np.uint8).reshape(
                            -1, SCENE_FRAME_SIZE, SCENE_FRAME_SIZE, 3)
                        started = time.perf_counter()
                        try:
                            vectors[name] = device.encode_images(pixels[name])
                        except SceneModelError as error:
                            problems.append(f'{path.name}: {name.upper()} 비교 추론 실패: {error}')
                            aborted = True
                            break
                        seconds_spent[name] = round(time.perf_counter() - started, 2)
                    if aborted:
                        break
                    cosine = float(np.sum(vectors['gpu'] * vectors['cpu'], axis=1).min())
                    # 장면마다 화소 차이(0~255)의 평균을 내고 그중 가장 큰 값. 코사인이 낮을 때 디코딩 탓인지 가른다.
                    pixel_difference = max(float(np.abs(one.astype(np.int16) - other).mean())
                                           for one, other in zip(pixels['gpu'], pixels['cpu']))
                    result['videos'].append({'name': path.name, 'scenes': len(times), 'min_cosine': round(cosine, 6),
                                             'gpu_decoding': not fallbacks and gpu_decodes(media, path),
                                             'decode_fallback': ' '.join(fallbacks), 'decode_seconds': decode_seconds,
                                             'max_pixel_difference': round(pixel_difference, 2),
                                             'encode_seconds': seconds_spent})
                    if not cosine >= GPU_CPU_MIN_COSINE:
                        problems.append(
                            f'{path.name}: GPU와 CPU 벡터의 코사인 유사도가 {cosine:.4f}입니다 (기준 {GPU_CPU_MIN_COSINE}).')
                    fingerprint = f'compare:{video_id}:{path.name}'
                    sampled_until = times[-1] + SCENE_SAMPLE_SECONDS
                    for name in ('cpu', 'gpu'):
                        store = indices[name].store()
                        store.append(fingerprint, times, vectors[name], sampled_until)
                        store.finish(fingerprint, sampled_until)
                    video_pairs.append((video_id, fingerprint))
                    names[video_id] = path.name

                if result['videos'] and not any(video['gpu_decoding'] for video in result['videos']):
                    problems.append('GPU(D3D11VA)로 디코딩한 영상이 하나도 없습니다.')
                if video_pairs and not aborted:
                    for query in QUERIES:
                        vector = texts[query.text]
                        cpu_matches = indices['cpu'].find(query.text, video_pairs)
                        gpu_matches = indices['gpu'].find(query.text, video_pairs)
                        same_ranking = (
                            [(match.video_id, match.seconds) for match in cpu_matches]
                            == [(match.video_id, match.seconds) for match in gpu_matches]
                        )
                        result['queries'].append({
                            'query': query.text,
                            'cpu_matches': len(cpu_matches),
                            'gpu_matches': len(gpu_matches),
                            'same_ranking': same_ranking,
                        })
                        cpu_scores = {}
                        for video_id, fingerprint in video_pairs:
                            stored = indices['cpu'].store().vectors(fingerprint)
                            if stored is not None:
                                cpu_scores[video_id] = (stored[0], stored[1].astype(np.float32) @ vector)
                        if self_check := rank_problem(cpu_scores, cpu_matches, names=names):
                            problems.append(f'{query.text}: 검사 규칙이 제품의 검색과 어긋남 ({self_check})')
                        if problem := rank_problem(cpu_scores, gpu_matches, names=names):
                            problems.append(f'{query.text}: {problem}')
            finally:
                for index in indices.values():
                    index.shutdown()
        return result, problems
    finally:
        for device in (gpu, cpu):
            release = getattr(device, 'release_images', None)
            if release:
                release()


def check(model_directory, data, compare=None):
    import numpy as np

    problems = []
    started = time.perf_counter()
    result = {'model_directory': str(model_directory), 'downloaded': not model_ready(model_directory),
              'min_score': SCENE_MIN_SCORE}
    media = FFmpegMediaReader()
    videos = {}
    for number, (name, inputs) in enumerate(VIDEOS, 1):
        path = data / 'videos' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        make_video(media.ffmpeg, path, inputs)
        videos[number] = SceneSource(path, f'check:{name}', media.read(path).duration, name)
    encoder = _RecordingEncoder(OnnxSceneEncoder(model_directory))
    index = SceneIndex(data, media, videos.__getitem__, lambda: False, encoder=encoder,
                       ready=lambda directory: model_ready(model_directory),
                       prepare=lambda directory, cancellation, progress: download_model(model_directory, cancellation, progress),
                       damaged=lambda directory: False,
                       library=lambda: [SceneVideo(number, source.fingerprint, source.title) for number, source in videos.items()])
    try:
        index.request(list(videos))
        timed_out = not wait(lambda: not index.status().running, INDEX_TIMEOUT)
        if timed_out:
            problems.append(f'색인이 {INDEX_TIMEOUT}초 안에 끝나지 않았습니다.')
        status = index.status()
        if status.phase == 'error':
            problems.append(status.message)
        problems += [f'{failure.title}: {failure.message}' for failure in status.failures]
        result['index_seconds'] = round(time.perf_counter() - started, 2)
        if not model_ready(model_directory):
            result['problems'], result['ok'] = problems or ['장면 검색 모델을 준비하지 못했습니다.'], False
            return result
        result['visual_input'] = model_input(model_directory, 'visual.onnx')
        result['textual_input'] = model_input(model_directory, 'textual.onnx')

        stored, result['videos'] = {}, []
        for source in videos.values():
            expected = int(-(-source.duration // SCENE_SAMPLE_SECONDS))
            vectors = None if problems else index.store().vectors(source.fingerprint)
            scenes = 0 if vectors is None else len(vectors[0])
            if vectors is not None:
                stored[source.title] = vectors
                result['vector_dimension'] = int(vectors[1].shape[1])
            if scenes != expected or scenes <= SCENE_SAVE_BATCH:
                problems.append(f'{source.title}: 저장된 장면 {scenes}개 (기대 {expected}개, 한 묶음 {SCENE_SAVE_BATCH}개보다 많아야 함)')
            result['videos'].append({'name': source.title, 'duration': round(source.duration, 2), 'scenes': scenes,
                                     'expected_scenes': expected})

        result['queries'] = []
        for query in QUERIES:
            asked = time.perf_counter()
            index.search(query.text)
            if not wait(lambda: index.search_state().query == query.text and not index.search_state().searching,
                        SEARCH_TIMEOUT):
                problems.append(f'{query.text}: 찾기가 {SEARCH_TIMEOUT}초 안에 끝나지 않았습니다.')
                continue
            state = index.search_state()
            entry = {'language': query.language, 'query': query.text, 'seconds': round(time.perf_counter() - asked, 2),
                     'matches': [{'video': match.title, 'seconds': match.seconds, 'score': round(match.score, 4)}
                                 for match in state.matches]}
            if state.error:
                problems.append(f'{query.text}: {state.error}')
            elif problem := search_problem(query, state.matches):
                problems.append(problem)
            text = encoder.encode_text(query.text).astype(np.float32)
            best = max(((float(score), name, float(seconds)) for name, (times, vectors) in stored.items()
                        for seconds, score in zip(times, vectors.astype(np.float32) @ text)), default=None)
            if best is not None:
                score, name, seconds = best
                entry['highest_stored_score'] = {'video': name, 'seconds': seconds, 'score': round(score, 4),
                                                 'above_min_score': score >= SCENE_MIN_SCORE}
            result['queries'].append(entry)
        devices = encoder.devices
        result['devices'] = devices
        result['device'] = encoder.device
        if compare is not None:
            if timed_out:
                result['gpu_cpu'] = {
                    'skipped': True,
                    'reason': f'색인이 {INDEX_TIMEOUT}초 안에 끝나지 않아 GPU/CPU 비교를 건너뛰었습니다.',
                }
            elif devices != ['gpu']:
                used = result['device'] or '없음'
                reason = f'색인이 GPU로 끝까지 돌지 않았습니다 (사용한 장치: {used}).'
                problems.append(reason)
                result['gpu_cpu'] = {'skipped': True, 'reason': reason}
            else:
                encoder.release_images()
                result['gpu_cpu'], found = compare_gpu(model_directory, media, [*(source.path for source in videos.values()), *compare])
                problems += found
    finally:
        index.shutdown()
        encoder.release_images()
    result['seconds'] = round(time.perf_counter() - started, 2)
    result['problems'] = problems
    result['ok'] = not problems
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--model-directory', type=Path, required=True,
                        help='장면 검색 모델 폴더. 받아 둔 모델이 없으면 여기에 내려받는다. 지우지 않는다.')
    parser.add_argument('--compare-gpu', type=Path, nargs='*', metavar='영상',
                        help='GPU(DirectML)와 CPU의 벡터를 견준다. 영상을 주면 합성 영상에 더해 함께 견준다.')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    sys.stdout.reconfigure(encoding='utf-8')
    model_directory = args.model_directory.resolve()
    if model_directory.exists() and not model_ready(model_directory) and any(model_directory.iterdir()):
        print(json.dumps({'ok': False, 'model_directory': str(model_directory), 'problems': [
            '모델 폴더에 받아 둔 모델이 아닌 다른 것이 있습니다. 남의 파일과 섞지 않으려고 쓰지 않습니다. '
            '비어 있거나 없는 폴더를 주세요.']}, ensure_ascii=False))
        return 1
    data = Path(tempfile.mkdtemp(prefix='mvm-scene-check-'))
    try:
        result = check(model_directory, data, args.compare_gpu)
    finally:
        shutil.rmtree(data, ignore_errors=True)
    result['data_directory_removed'] = not data.exists()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['ok'] and result['data_directory_removed'] else 1


if __name__ == '__main__':
    sys.exit(main())

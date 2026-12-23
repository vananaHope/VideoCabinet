"""실제 장면 검색 모델로 합성 영상을 색인하고 한국어·영어 검색어로 찾아 본다. 창을 띄우지 않는다.

    python scripts/check_scene_model.py --model-directory <폴더>
    python scripts/check_scene_model.py --model-directory <폴더> --compare-gpu [영상 ...]

--compare-gpu는 합성 영상과 준 영상의 장면을 GPU(DirectML)와 CPU에서 각각 벡터로 바꿔, 장면마다 코사인 유사도가
GPU_CPU_MIN_COSINE 이상이고 검색어마다 상위 장면 순위가 같은지 본다. GPU로 돌지 않으면 실패한다. GPU가 있는 Windows PC에서 쓴다.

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
import json
import logging
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

from my_video_manager.adapters import FFmpegMediaReader
from my_video_manager.cuda_runtime import PreparationError
from my_video_manager.scene_index import (SCENE_ACCELERATION_DEFAULT, SCENE_FRAME_SIZE, SCENE_MIN_SCORE, SCENE_RESULT_LIMIT,
                                          SCENE_SAMPLE_SECONDS, SCENE_SAVE_BATCH, OnnxSceneEncoder, SceneIndex, SceneSource,
                                          SceneVideo, model_ready, prepare_model)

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
# GPU와 CPU 벡터가 같은 공간에 있다고 볼 기준(#540). 이보다 점수 차이가 작은 장면끼리는 순위가 바뀌어도 같은 것으로 본다.
GPU_CPU_MIN_COSINE = 0.995
GPU_CPU_SCORE_TIE = 0.005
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


def rank_problem(cpu_scores, gpu_scores, count):
    """GPU 점수로 고른 상위 count개가 CPU 점수로도 같은 순위인지 본다. 다르면 그 까닭을, 같으면 None을 돌려준다."""
    import numpy as np
    by_cpu = np.argsort(-cpu_scores, kind='stable')[:count]
    by_gpu = np.argsort(-gpu_scores, kind='stable')[:count]
    for rank, (expected, actual) in enumerate(zip(by_cpu, by_gpu), 1):
        if abs(float(cpu_scores[expected]) - float(cpu_scores[actual])) > GPU_CPU_SCORE_TIE:
            return f'{rank}위가 CPU는 {expected}번째, GPU는 {actual}번째 장면입니다.'
    return None


def compare_gpu(model_directory, media, paths, *, encoder=OnnxSceneEncoder):
    """(결과, 문제 목록). 영상마다 색인과 같은 간격으로 장면을 읽어 두 장치의 벡터를 견준다."""
    import numpy as np
    from threading import Event

    gpu, cpu = encoder(model_directory), encoder(model_directory)
    if gpu.prepare_images('auto') != 'gpu':
        return {}, ['GPU(DirectML)로 이미지 모델을 열지 못해 GPU와 CPU를 견주지 못했습니다.']
    cpu.prepare_images('cpu')
    texts = {query.text: cpu.encode_text(query.text) for query in QUERIES}
    result, problems = {'min_cosine_required': GPU_CPU_MIN_COSINE, 'videos': []}, []
    for path in paths:
        frames = [image for _, image in media.scene_frames(path, start=0.0, interval=SCENE_SAMPLE_SECONDS,
                                                           size=SCENE_FRAME_SIZE, cancellation=Event())]
        if not frames:
            problems.append(f'{path.name}: 장면을 읽지 못했습니다.')
            continue
        pixels = np.frombuffer(b''.join(frames), dtype=np.uint8).reshape(-1, SCENE_FRAME_SIZE, SCENE_FRAME_SIZE, 3)
        seconds, vectors = {}, {}
        for name, device in (('gpu', gpu), ('cpu', cpu)):
            started = time.perf_counter()
            vectors[name] = device.encode_images(pixels)
            seconds[name] = round(time.perf_counter() - started, 2)
        cosine = float(np.sum(vectors['gpu'] * vectors['cpu'], axis=1).min())
        result['videos'].append({'name': path.name, 'scenes': len(frames), 'min_cosine': round(cosine, 6),
                                 'encode_seconds': seconds})
        if not cosine >= GPU_CPU_MIN_COSINE:
            problems.append(f'{path.name}: GPU와 CPU 벡터의 코사인 유사도가 {cosine:.4f}입니다 (기준 {GPU_CPU_MIN_COSINE}).')
        for text, vector in texts.items():
            if problem := rank_problem(vectors['cpu'] @ vector, vectors['gpu'] @ vector, SCENE_RESULT_LIMIT):
                problems.append(f'{path.name}, {text}: {problem}')
    return result, problems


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
    encoder = OnnxSceneEncoder(model_directory)
    index = SceneIndex(data, media, videos.__getitem__, lambda: False, encoder=encoder,
                       ready=lambda directory: model_ready(model_directory),
                       prepare=lambda directory, cancellation, progress: download_model(model_directory, cancellation, progress),
                       damaged=lambda directory: False,
                       library=lambda: [SceneVideo(number, source.fingerprint, source.title) for number, source in videos.items()])
    try:
        index.request(list(videos))
        if not wait(lambda: not index.status().running, INDEX_TIMEOUT):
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
        result['device'] = encoder.prepare_images(SCENE_ACCELERATION_DEFAULT)
        if compare is not None:
            result['gpu_cpu'], found = compare_gpu(model_directory, media, [*(source.path for source in videos.values()), *compare])
            problems += found
    finally:
        index.shutdown()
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

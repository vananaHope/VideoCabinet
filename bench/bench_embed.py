"""임시: 위키미디어 공용의 영상을 태그처럼 묶어 실제 SigLIP2 장면 벡터를 만든다. 병합 전에 지운다."""
import base64, json, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path
import numpy as np
import onnxruntime

TAG, QUERIES = sys.argv[1], sys.argv[2].split('|')
WANT, API = 8, 'https://commons.wikimedia.org/w/api.php?'
UA = {'User-Agent': 'scene-benchmark/1.0'}

def get(url):
    for attempt in range(6):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120).read()
        except Exception as error:
            print('retry', url[:90], error, flush=True); time.sleep(5 * (attempt + 1))
    raise RuntimeError(url)

def videos():
    seen = set()
    for query in QUERIES:
        found = json.loads(get(API + urllib.parse.urlencode(dict(action='query', format='json', generator='search', gsrnamespace=6,
            gsrsearch='filetype:video ' + query, gsrlimit=40, prop='videoinfo', viprop='url|size|derivatives'))))
        for page in sorted(found.get('query', {}).get('pages', {}).values(), key=lambda p: p['index']):
            info = page['videoinfo'][0]
            if page['title'] in seen or not 20 <= info.get('duration', 0) <= 2400:
                continue
            small = [d for d in info.get('derivatives', []) if 200 <= d.get('height', 0) <= 500 and 'webm' in d.get('type', '')]
            if small:
                seen.add(page['title'])
                yield page['title'], info['duration'], min(small, key=lambda d: d['height'])['src']

options = onnxruntime.SessionOptions(); options.intra_op_num_threads = 4
session = onnxruntime.InferenceSession('visual.onnx', options, providers=['CPUExecutionProvider'])
name = session.get_inputs()[0].name
out, titles = {}, []
for title, duration, url in videos():
    if len(titles) == WANT: break
    try:
        Path('v.webm').write_bytes(get(url))
        raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', 'v.webm', '-t', '500', '-vf', 'fps=1/2,scale=224:224:flags=bicubic',
                              '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], capture_output=True).stdout
        frames = np.frombuffer(raw[:len(raw) // 150528 * 150528], np.uint8).reshape(-1, 224, 224, 3)
        if len(frames) < 8: continue
        vectors = np.concatenate([session.run(None, {name: np.ascontiguousarray((f.astype(np.float32) / 127.5 - 1).transpose(2, 0, 1)[None])})[0] for f in frames])
        vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
        out[f'{TAG}/{len(titles)}'] = vectors.astype(np.float16)
        titles.append([title, duration]); print(TAG, len(titles) - 1, title, round(duration), len(frames), flush=True)
    except Exception as error:
        print('skip', title, error, flush=True)
np.savez_compressed(f'emb-{TAG}.npz', titles=json.dumps(titles), **{k.replace('/', '__'): v for k, v in out.items()})

# 아티팩트를 받을 수 없는 환경에서도 읽게, 전체 평균과 16구간 평균을 로그로 낸다.
for key, v in out.items():
    v = v.astype(np.float32)
    rows = np.stack([v.mean(0)] + [part.mean(0) for part in np.array_split(v, min(16, len(v)))])
    print('EMB', key, len(rows), base64.b64encode(rows.astype(np.float16).tobytes()).decode(), flush=True)

"""`drive_app.py`가 켠 앱에서 Gemma 로컬의 배포처, 장치 확인, llama-server를 대신한다. 실제 서버에는 닿지 않는다.

받는 모델과 실행 파일은 몇 MB짜리 가짜다. 상태는 `<데이터 폴더>/../gemma/`의 파일로 조종한다.

    offline          있으면 배포처에 연결되지 않는다
    mode             다음에 켜는 서버의 동작(tests/fake_llama_server.py 참고). 처음에는 ready다
    pick             있으면 파일 고르기 창 대신 이 파일에 적힌 경로를 고른 것으로 한다
    requests.jsonl   서버가 받은 번역 요청
"""
import hashlib
import io
from pathlib import Path
import sys
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
CHUNK, CHUNK_SECONDS = 256 * 1024, 0.2
# llama-server.exe 자리에 놓이는 스크립트. 앱이 넘긴 실제 옵션에서 포트를 읽는다.
PROGRAM = '''#!{python}
import runpy, sys
port = sys.argv[sys.argv.index('--port') + 1]
sys.argv = ['fake', port, open({folder!r} + '/mode').read().strip(), {folder!r} + '/requests.jsonl']
runpy.run_path({server!r}, run_name='__main__')
'''


def install(folder: Path):
    """앱을 켜기 전에 부른다."""
    from my_video_manager import core, gemma_translation, web_dialogs_host
    from my_video_manager.cuda_runtime import PreparationError, RuntimeDownloadAdapter, _report
    from my_video_manager.gemma_assets import GemmaAssets
    from my_video_manager.runtime_assets import GEMMA_PRESETS, LLAMA_RUNTIMES, DownloadAsset, GemmaPreset, LlamaRuntime

    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'mode').write_text('ready')
    program = PROGRAM.format(python=sys.executable, folder=str(folder), server=str(ROOT / 'tests/fake_llama_server.py'))
    bodies = {}

    def asset(name, body):
        bodies[name] = body
        return DownloadAsset(name, f'https://fake.example/{name}', hashlib.sha256(body).hexdigest(), len(body))

    def archive(backend):
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w') as target:
            target.writestr('llama-server.exe', program)
            target.writestr(f'ggml-{backend}.dll', bytes(2_000_000))
        return output.getvalue()

    class Adapter(RuntimeDownloadAdapter):
        def download(self, item, target, cancellation, progress):
            if (folder / 'offline').exists():
                raise PreparationError('network', item.name)
            body = bodies[item.name]
            with target.open('wb') as output:
                for start in range(0, len(body), CHUNK):
                    output.write(body[start:start + CHUNK])
                    _report(progress, cancellation, 'download', item.name, min(start + CHUNK, len(body)), len(body))
                    time.sleep(CHUNK_SECONDS)

        def extract(self, item, source, target, cancellation, progress, **options):
            super().extract(item, source, target, cancellation, progress, **options)
            for executable in target.rglob('*.exe'):  # Windows와 달리 Linux에서는 실행 권한이 있어야 돈다.
                executable.chmod(0o755)

    runtimes = tuple(LlamaRuntime(item.backend, (asset(f'{item.backend}.zip', archive(item.backend)),))
                     for item in LLAMA_RUNTIMES)
    presets = tuple(GemmaPreset(item.id, item.label, asset(item.model.name, b'GGUF' + bytes(6_000_000 + 2_000_000 * index)),
                                item.revision, item.vram_gb, item.ram_gb) for index, item in enumerate(GEMMA_PRESETS))
    core.GemmaAssets = lambda directory: GemmaAssets(directory, adapter=Adapter(), runtimes=runtimes, presets=presets)
    choose_file = web_dialogs_host.QFileDialog.getOpenFileName

    def picked(*arguments, **options):
        pick = folder / 'pick'
        return (pick.read_text().strip(), '') if pick.exists() else choose_file(*arguments, **options)
    web_dialogs_host.QFileDialog.getOpenFileName = picked
    # 장치는 이 PC와 상관없이 CUDA로 보이게 한다.
    original = gemma_translation.GemmaTranslation.__init__

    def initialize(self, *arguments, **options):
        original(self, *arguments, **{**options, 'detect': lambda choice, cancellation=None: 'cuda'})
    gemma_translation.GemmaTranslation.__init__ = initialize

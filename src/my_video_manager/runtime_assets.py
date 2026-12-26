"""공식 배포 파일 고정값. 버전 변경 시 URL, SHA-256, 크기를 함께 갱신한다.

CUDA: https://pypi.org/pypi/<package>/<version>/json (Windows x64)
Whisper: https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo/tree/0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf
CUDA는 2026-10-15, Whisper는 2026-10-28 확인.
장면 검색: https://huggingface.co/immich-app/ViT-B-16-SigLIP2__webli/tree/5f3fc29104ebcf51e9d893af57604badd51a3ea6
(OpenCLIP timm/ViT-B-16-SigLIP2의 ONNX 내보내기, 2026-12-14 확인. 세 파일 모두 게시된 LFS SHA-256.)
model.bin은 게시된 LFS SHA-256, 나머지는 실제 파일 SHA-256.
"""

from dataclasses import dataclass


def preparation_download_label():
    return f'약 {sum(asset.size for asset in CUDA_WHEELS + WHISPER_FILES) / 1_000_000_000:.1f} GB'


@dataclass(frozen=True)
class DownloadAsset:
    name: str
    url: str
    sha256: str
    size: int


CUDA_WHEELS = (
    DownloadAsset('nvidia_cublas_cu12-12.8.4.1-py3-none-win_amd64.whl',
                  'https://files.pythonhosted.org/packages/70/61/7d7b3c70186fb651d0fbd35b01dbfc8e755f69fd58f817f3d0f642df20c3/nvidia_cublas_cu12-12.8.4.1-py3-none-win_amd64.whl',
                  '47e9b82132fa8d2b4944e708049229601448aaad7e6f296f630f2d1a32de35af', 567544208),
    DownloadAsset('nvidia_cudnn_cu12-9.8.0.87-py3-none-win_amd64.whl',
                  'https://files.pythonhosted.org/packages/39/6a/5e9910b2b2c9dcddee9aaef372b3db0f08b9f7eaf1d462f859461a79caf9/nvidia_cudnn_cu12-9.8.0.87-py3-none-win_amd64.whl',
                  'b4b5cfddc32aa4180f9d390ee99e9a9f55a89e7087329b41aba4319327e22466', 684630375),
)

WHISPER_MODEL = "large-v3-turbo"
WHISPER_REPOSITORY = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
WHISPER_REVISION = "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"
WHISPER_FILES = (
    DownloadAsset('config.json',
                  f'https://huggingface.co/{WHISPER_REPOSITORY}/resolve/{WHISPER_REVISION}/config.json',
                  'b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e', 2263),
    DownloadAsset('model.bin',
                  f'https://huggingface.co/{WHISPER_REPOSITORY}/resolve/{WHISPER_REVISION}/model.bin',
                  'e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da', 1617884929),
    DownloadAsset('preprocessor_config.json',
                  f'https://huggingface.co/{WHISPER_REPOSITORY}/resolve/{WHISPER_REVISION}/preprocessor_config.json',
                  '7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711', 340),
    DownloadAsset('tokenizer.json',
                  f'https://huggingface.co/{WHISPER_REPOSITORY}/resolve/{WHISPER_REVISION}/tokenizer.json',
                  '297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd', 2710337),
    DownloadAsset('vocabulary.json',
                  f'https://huggingface.co/{WHISPER_REPOSITORY}/resolve/{WHISPER_REVISION}/vocabulary.json',
                  'c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1', 1068114),
)

# 장면 검색 모델. 이름을 바꾸면 이전 장면 벡터를 버리고 다시 색인한다(scene_index.SceneStore).
SCENE_MODEL_ID = "siglip2-vit-b16-224"
SCENE_MODEL_REPOSITORY = "immich-app/ViT-B-16-SigLIP2__webli"
SCENE_MODEL_REVISION = "5f3fc29104ebcf51e9d893af57604badd51a3ea6"
SCENE_MODEL_FILES = (
    DownloadAsset('visual.onnx',
                  f'https://huggingface.co/{SCENE_MODEL_REPOSITORY}/resolve/{SCENE_MODEL_REVISION}/visual/model.onnx',
                  'fee10c729875dd203d94f396ac3d664e301d39c977ef6d92e7f467a2a716f0b0', 371674292),
    DownloadAsset('textual.onnx',
                  f'https://huggingface.co/{SCENE_MODEL_REPOSITORY}/resolve/{SCENE_MODEL_REVISION}/textual/model.onnx',
                  'fc9991b415d7d0fac7ed540e875fd08a647c8a1abba99f12542531b004c4b68f', 1129435819),
    DownloadAsset('tokenizer.json',
                  f'https://huggingface.co/{SCENE_MODEL_REPOSITORY}/resolve/{SCENE_MODEL_REVISION}/textual/tokenizer.json',
                  '220c63d496e0c14e63eb656c91e0215e926202e4c74b1f089e09f1920d779b04', 34362885),
)


def scene_model_download_label():
    return f'약 {sum(asset.size for asset in SCENE_MODEL_FILES) / 1_000_000_000:.1f} GB'


@dataclass(frozen=True)
class LlamaRuntime:
    """한 장치용 llama-server. 첫 파일에 실행 파일이 있고 나머지는 함께 푸는 라이브러리다."""
    backend: str
    assets: tuple[DownloadAsset, ...]


@dataclass(frozen=True)
class GemmaPreset:
    id: str
    label: str
    model: DownloadAsset
    revision: str
    vram_gb: int  # GPU에 모두 올릴 때 권장하는 그래픽 메모리
    ram_gb: int  # CPU로 돌릴 때 권장하는 시스템 메모리


# llama.cpp(MIT) 공식 Windows x64 배포본. CUDA는 드라이버 요구가 낮은 12.4 빌드를 쓴다.
LLAMA_RELEASE = 'b13718'
_LLAMA_URL = f'https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_RELEASE}'


def _llama_asset(name: str, sha256: str, size: int) -> DownloadAsset:
    return DownloadAsset(name, f'{_LLAMA_URL}/{name}', sha256, size)


LLAMA_RUNTIMES: tuple[LlamaRuntime, ...] = (
    LlamaRuntime('cuda', (
        _llama_asset(f'llama-{LLAMA_RELEASE}-bin-win-cuda-12.4-x64.zip',
                     'bef620e2868ccc8826c800d74545df261291cd049a501afc9ce07708d61ca49e', 392403381),
        _llama_asset('cudart-llama-bin-win-cuda-12.4-x64.zip',
                     '8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6', 391443627))),
    LlamaRuntime('vulkan', (
        _llama_asset(f'llama-{LLAMA_RELEASE}-bin-win-vulkan-x64.zip',
                     '5d23e70dfc05201518b05ec7d5b3f475c8a068febf9faf86e79d6d717597f5af', 31191918),)),
    LlamaRuntime('cpu', (
        _llama_asset(f'llama-{LLAMA_RELEASE}-bin-win-cpu-x64.zip',
                     'ca89c205048e38ec40f2408b8b9d1b5092db20c12e1ad4c71596c2c6f96a5c78', 27791604),)),
)


def _gemma_preset(id: str, label: str, repository: str, revision: str, name: str, sha256: str, size: int, *,
                  vram_gb: int, ram_gb: int) -> GemmaPreset:
    url = f'https://huggingface.co/google/{repository}/resolve/{revision}/{name}'
    return GemmaPreset(id, label, DownloadAsset(name, url, sha256, size), revision, vram_gb, ram_gb)


# Google이 직접 양자화한 Gemma 4 QAT Q4_0(Apache-2.0). 권장 메모리는 파일 크기에 기본 문맥 크기의 여유를 더한 어림값이다.
GEMMA_PRESETS: tuple[GemmaPreset, ...] = (
    _gemma_preset('light', '경량 (Gemma 4 E4B)', 'gemma-4-E4B-it-qat-q4_0-gguf',
                  '4b4a2c1d584be7264f87aac328a1bc739ce81b6c', 'gemma-4-E4B_q4_0-it.gguf',
                  '676c35070db6dbe52f93e9c864ee0fba4eddea94b9c875d9cb10daff453fbaee', 5154941280,
                  vram_gb=8, ram_gb=16),
    _gemma_preset('balanced', '균형 (Gemma 4 12B)', 'gemma-4-12B-it-qat-q4_0-gguf',
                  '29d097773436b69ff9feafd636ab4cf873786537', 'gemma-4-12b-it-qat-q4_0.gguf',
                  '93567e57a8fe10b23569b9d9ec38cd005deedf71e29477c421a4b83f418a538b', 6975879296,
                  vram_gb=10, ram_gb=16),
    _gemma_preset('quality', '고품질 (Gemma 4 26B)', 'gemma-4-26B-A4B-it-qat-q4_0-gguf',
                  'd1c082be9cf3c8a514acf63b8761f4b41935842e', 'gemma-4-26B_q4_0-it.gguf',
                  '3eca3b8f6d7baf218a7dd6bba5fb59a56ee25fe2d567b6f5f589b4f697eca51d', 14439363584,
                  vram_gb=20, ram_gb=32),
)

# PyInstaller 네이티브 의존성 탐색이 빌드 PC의 CUDA·TensorRT를 발견하거나
# onnxruntime-gpu가 섞여도 설치판에 싣지 않는다.
# DirectML 빌드에 정상으로 드는 onnxruntime_providers_shared.dll은 막지 않는다.
EXCLUDED_CUDA_DLL_PREFIXES = (
    'cublas', 'cudnn', 'nvblas', 'cudart', 'nvrtc', 'cusparse', 'cufft', 'curand',
    'cusolver', 'nvjitlink', 'nvfatbin', 'npp', 'nvjpeg', 'cupti',
    'onnxruntime_providers_cuda', 'onnxruntime_providers_tensorrt',
    'nvinfer', 'nvonnxparser',
)

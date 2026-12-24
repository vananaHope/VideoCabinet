"""Windows 설치판에서 제외할 CUDA·ONNX Runtime GPU DLL 접두사."""

# PyInstaller 네이티브 의존성 탐색이 빌드 PC의 CUDA·TensorRT를 발견하거나
# onnxruntime-gpu가 섞여도 설치판에 싣지 않는다.
# - cublas는 cublasLt*, cufft는 cufftw*, cusparse는 cusparseLt*,
#   cusolver는 cusolverMg*, nvrtc는 nvrtc-builtins*, npp는 nppc*/nppi*/npps*까지 포괄한다.
# - DirectML 빌드에 정상으로 드는 onnxruntime_providers_shared.dll은 막지 않는다.
EXCLUDED_CUDA_DLL_PREFIXES = (
    # CUDA 핵심·수학·런타임 라이브러리
    'cublas', 'cudnn', 'nvblas', 'cudart', 'nvrtc', 'cusparse', 'cufft', 'curand',
    'cusolver', 'nvjitlink', 'nvfatbin', 'npp', 'nvjpeg', 'cupti',
    # ONNX Runtime GPU 실행 공급자 및 TensorRT 런타임
    'onnxruntime_providers_cuda', 'onnxruntime_providers_tensorrt',
    'nvinfer', 'nvonnxparser',
)

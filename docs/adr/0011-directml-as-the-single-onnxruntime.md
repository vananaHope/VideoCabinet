# 장면 색인은 DirectML로 가속하고 ONNX Runtime은 DirectML 빌드 하나만 싣는다

장면 색인은 2초마다 한 장면을 CPU 스레드 2개로 인코딩해, 긴 영상 여러 편을 고르면 오래 걸렸다. GPU로 돌리려면 GPU를 지원하는 ONNX Runtime이 필요한데(#540, #541), 배포판을 고르는 데 두 가지 제약이 있었다. `onnxruntime`, `onnxruntime-directml`, `onnxruntime-gpu`는 모두 같은 `onnxruntime/` 폴더에 설치되므로 한 환경에 하나만 둘 수 있다. 그리고 `faster-whisper`도 말소리 구간 찾기(Silero VAD)에 `onnxruntime`을 쓴다.

그래서 Windows에서는 CPU 빌드를 빼고 `onnxruntime-directml` 하나만 설치하고 동봉한다. 이 빌드에는 CPU 실행기도 들어 있어 VAD와 검색어 모델은 그대로 CPU에서 돈다. `pyproject.toml`의 `[tool.uv] override-dependencies`가 `faster-whisper`가 끌어오는 CPU 빌드를 Windows에서만 막는다. Python 3.10(고정 기준 3.10.11)에서는 Python 3.10용 마지막 배포판인 1.23.0을, Python 3.11 이상에서는 1.24.4를 쓴다. DirectX 12를 지원하는 GPU면 제조사와 상관없이 쓸 수 있고, 앱이 따로 내려받는 것이 없다.

- 이미지 모델(`visual`)만 GPU에서 돌린다. 검색어 모델(`textual`)은 검색할 때 잠깐 쓰면서 GPU 메모리를 계속 차지하게 되므로 늘 CPU에서 돌린다.
- 설정의 **장면 색인 가속**은 `자동 (GPU 우선, 실패 시 CPU)`과 `CPU만 사용` 둘이다. GPU를 고르는 항목이나 "GPU만"은 두지 않는다.
- ONNX Runtime의 자동 재시도(`enable_fallback`)는 끈다. 켜 두면 라이브러리가 말없이 CPU로 바꿔, 화면에 보이는 장치와 실제 장치가 달라진다.
- GPU를 한 번 쓰지 못하면(열기나 추론 실패) 앱을 끌 때까지 CPU로 색인한다. 드라이버 문제나 메모리 부족은 영상을 바꿔도 되풀이되기 쉬워, 영상마다 다시 시도하면 실패를 기다리는 시간만 쌓인다.
- 벡터의 모델 키에 장치를 넣지 않는다. GPU와 CPU 벡터는 같은 공간에 있다고 보고(기준: 코사인 유사도 0.995 이상) 섞어 저장하므로 설정을 바꿔도 다시 색인하지 않는다.

## Considered Options

- **`onnxruntime-gpu`와 받아쓰기용 CUDA 런타임 재사용**: NVIDIA GPU에서는 더 빠를 수 있다. 그러나 NVIDIA에서만 되고, 받아쓰기용 CUDA 런타임을 내려받지 않은 사용자는 쓸 수 없으며, `ctranslate2`와 ONNX Runtime이 요구하는 CUDA·cuDNN 버전을 함께 맞춰야 한다. 설치 파일에 CUDA DLL을 싣지 않는 규칙과도 부딪힌다.
- **CPU 빌드를 두고 DirectML 빌드를 따로 내려받기**: 설치 파일은 그대로지만, 이름이 같은 모듈 두 벌을 골라 싣고 불러야 하고 내려받기·검증·실패 안내가 하나 더 생긴다.
- **CPU만 유지**: 바꿀 것이 없지만 느린 문제가 남는다.

## Consequences

- 동봉 의존성이 바뀌어 런타임 지문이 달라진다. 이 변경이 처음 들어가는 릴리스는 패치를 만들 수 없고, 사용자는 전체 설치 파일로 한 번 업데이트해야 한다. 그다음부터는 다시 패치를 쓸 수 있다.
- 설치된 앱이 약 31 MB 커진다(922.8 MB에서 953.5 MB). 번들 크기 상한도 950 MB에서 980 MB로 올렸다.
- 번들에 `DirectML.dll`이 추가된다. 이 파일은 오픈 소스가 아니라 Microsoft의 재배포 허용 라이선스를 따른다. 원문과 제3자 고지를 `licenses/`에 함께 싣는다. 앱이 GPL-3.0-or-later이므로 이 조합의 라이선스 해석은 법률 검토를 받은 것이 아니다.
- DirectML은 Microsoft가 유지 관리만 하는 단계라 새 기능이 나오지 않는다. 바꿔야 할 때는 의존성과 `scripts/setup.ps1`, `OnnxSceneEncoder`의 실행기 목록, 번들 검사(`check_bundle.py`, `installer/entry.py`), 라이선스 원문을 함께 고친다. 이 변경 전으로 되돌릴 때는 옛 `scripts/setup.ps1`이 `onnxruntime-directml`을 지우지 않으므로 `.venv`를 지우고 새로 만든다.
- `uv` 없이 `pip`로 준비하면 override가 적용되지 않아 충돌하는 ONNX Runtime 배포판이 함께 설치된다. 이때는 [개발 문서](../development.md#환경-준비)의 명령으로 충돌 배포판을 지우고 Python 버전에 맞는 DirectML 빌드를 다시 설치한다.
- GitHub Actions의 Windows 러너에는 GPU가 없다. 실제 GPU 동작과 벡터 정합성은 GPU가 있는 PC에서 `scripts/check_scene_model.py --compare-gpu`로 확인한다.

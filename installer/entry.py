"""PyInstaller 진입점. 패키지 상대 import는 정상 모듈 이름에서 수행한다."""
import os
import sys

# 탐색기 실행에는 표준 스트림이 없다. 부모가 연결한 자식 JSON 파이프는 그대로 둔다.
for name in ('stdout', 'stderr'):
    if getattr(sys, name) is None:
        setattr(sys, name, open(os.devnull, 'w', encoding='utf-8'))
    elif sys.argv[1:2] == ['transcription']:
        # frozen Python은 PYTHONIOENCODING을 무시한다. 부모의 UTF-8 JSON 계약과 맞춘다.
        getattr(sys, name).reconfigure(encoding='utf-8')

if sys.argv[1:] == ['--check-bundle-imports']:
    # windowed 실행 파일의 예외 대화상자를 막고 빌드 로그에 원인을 남긴다.
    try:
        from pathlib import Path
        from PySide6.QtGui import QImage
        from PySide6.QtSvg import QSvgRenderer
        from my_video_manager import playback_icons, ui
        if QImage.fromData(playback_icons.svg('play', '#ffffff').encode(), 'SVG').isNull():
            raise RuntimeError('SVG image plugin failed')
        # 받아쓰기의 음성 구간 찾기(Silero VAD)와 장면 색인이 한 onnxruntime을 쓴다.
        # 번들에는 DirectML.dll을 넣지 않고 Windows 내장 DirectML을 쓰므로(ADR-0011),
        # 동봉 DLL 부재·DirectML 빌드·사전 확인 무예외·VAD CPU 실행을 본다.
        import numpy
        import onnxruntime
        from faster_whisper.vad import get_speech_timestamps, get_vad_model
        from my_video_manager.scene_index import check_directml_dll

        ort_file = getattr(onnxruntime, '__file__', None)
        capi_dir = Path(ort_file).resolve().parent / 'capi' if ort_file else None
        if capi_dir is None or not capi_dir.is_dir():
            raise RuntimeError('onnxruntime/capi directory not found')
        for entry in capi_dir.iterdir():
            if entry.name.lower() == 'directml.dll':
                raise RuntimeError(f'bundled DirectML.dll must not exist: {entry}')
        if 'DmlExecutionProvider' not in onnxruntime.get_available_providers():
            raise RuntimeError('onnxruntime is not the DirectML build')
        check_directml_dll(onnxruntime)
        if get_vad_model().session.get_providers() != ['CPUExecutionProvider']:
            raise RuntimeError('Silero VAD is not running on CPUExecutionProvider')
        if get_speech_timestamps(numpy.zeros(16000, dtype=numpy.float32)):
            raise RuntimeError('Silero VAD found speech in silence')
    except Exception:
        import traceback
        traceback.print_exc()
        raise SystemExit(1)
    print('bundle-imports-ok')
    raise SystemExit(0)

from my_video_manager.__main__ import main

raise SystemExit(main())

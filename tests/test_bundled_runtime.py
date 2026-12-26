from importlib import metadata
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from my_video_manager import adapters, cuda_runtime, transcription


@pytest.mark.parametrize("name", ["ffmpeg", "ffprobe"])
@pytest.mark.parametrize("frozen,bundled", [(False, True), (True, True), (True, False)])
def test_ffmpeg_resolution_preserves_source_and_prefers_installed_copy(tmp_path, monkeypatch, name, frozen, bundled):
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app.exe"))
    monkeypatch.setattr(adapters.shutil, "which", lambda _: "from-path.exe")
    expected = tmp_path / "ffmpeg" / f"{name}.exe"
    if bundled:
        expected.parent.mkdir()
        expected.touch()
    assert adapters.executable(name) == (str(expected) if frozen and bundled else "from-path.exe")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DLL 탐색(os.add_dll_directory)과 winget")
def test_missing_bundle_falls_back_to_winget(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app.exe"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(adapters.shutil, "which", lambda _: None)
    candidate = tmp_path / "Microsoft/WinGet/Packages/Gyan.FFmpeg_test/bin/ffmpeg.exe"
    candidate.parent.mkdir(parents=True)
    candidate.touch()
    assert adapters.executable("ffmpeg") == str(candidate)
    with pytest.raises(RuntimeError, match="ffprobe"):
        adapters.executable("ffprobe")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DLL 탐색(os.add_dll_directory)과 winget")
@pytest.mark.parametrize("frozen", [False, True])
def test_mpv_directory_registration(tmp_path, monkeypatch, frozen):
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app.exe"))
    monkeypatch.setattr(adapters, "__file__", str(tmp_path / "src/my_video_manager/adapters.py"))
    runtime = tmp_path / ("mpv" if frozen else ".runtime/mpv")
    runtime.mkdir(parents=True)
    registered = []
    monkeypatch.setattr(os, "add_dll_directory", lambda path: registered.append(path) or path)
    monkeypatch.setenv("PATH", "original")
    adapters._prepare_mpv_runtime.cache_clear()
    try:
        assert adapters._prepare_mpv_runtime() == str(runtime)
        assert registered == [str(runtime)]
        assert os.environ["PATH"].startswith(str(runtime) + os.pathsep)
    finally:
        adapters._prepare_mpv_runtime.cache_clear()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DLL 탐색(os.add_dll_directory)과 winget")
@pytest.mark.parametrize("frozen", [False, True])
def test_cuda_loader_uses_source_packages_or_explicit_data_directory(tmp_path, monkeypatch, frozen):
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    source = tmp_path / "venv/cuda.dll"
    data = tmp_path / "custom-data"
    installed = (data / "runtime/cuda/a", data / "runtime/cuda/b")
    monkeypatch.setattr(metadata, "distribution", lambda _: SimpleNamespace(files=[source], locate_file=lambda f: f))
    seen = []
    monkeypatch.setattr(cuda_runtime, "cuda_runtime_directories", lambda directory: seen.append(directory) or installed)
    monkeypatch.setattr(os, "add_dll_directory", lambda path: path)
    monkeypatch.setenv("PATH", "original")
    transcription.prepare_cuda_runtime.cache_clear()
    try:
        result = transcription.prepare_cuda_runtime(data)
        assert result == (tuple(map(str, installed)) if frozen else (str(source.parent),) * 2)
        assert seen == ([data] if frozen else [])
    finally:
        transcription.prepare_cuda_runtime.cache_clear()


@pytest.mark.parametrize("frozen", [False, True])
def test_transcription_model_path_keeps_source_cache_and_uses_prepared_installation(tmp_path, monkeypatch, frozen):
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    calls = []
    model_directory = tmp_path / "models"
    prepared_path = model_directory / "large-v3-turbo/pinned"
    monkeypatch.setattr(transcription, "prepare_cuda_runtime", lambda data: calls.append(("cuda", data)))
    monkeypatch.setitem(sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: 1))
    class Model:
        def __init__(self, path, **kwargs):
            calls.append(("model", path))
        def transcribe(self, audio, **kwargs):
            return [], SimpleNamespace(language="ko", language_probability=1)
    def download(name, *, cache_dir, revision):
        calls.append(("download", name, cache_dir, revision))
        return "source-cache"
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model))
    monkeypatch.setitem(sys.modules, "faster_whisper.audio", SimpleNamespace(decode_audio=lambda path: []))
    monkeypatch.setitem(sys.modules, "faster_whisper.utils", SimpleNamespace(download_model=download))
    class Preparation:
        def __init__(self, data):
            calls.append(("prepare", data))
        def prepared(self):
            return SimpleNamespace(model_directory=prepared_path)
    monkeypatch.setattr(cuda_runtime, "SubtitlePreparation", Preparation)
    result = transcription.transcribe_on_gpu(tmp_path / "video.mkv", model_directory, "ko")
    assert result.spoken_language == "ko"
    assert result.model == "large-v3-turbo"
    assert ("cuda", tmp_path) in calls
    if frozen:
        assert ("prepare", tmp_path) in calls
        assert ("model", str(prepared_path)) in calls
        assert not any(call[0] == "download" for call in calls)
    else:
        assert ("download", "large-v3-turbo", str(model_directory), transcription.WHISPER_REVISION) in calls
        assert ("model", "source-cache") in calls
        assert not any(call[0] == "prepare" for call in calls)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DLL 탐색(os.add_dll_directory)과 winget")
def test_missing_bundled_mpv_keeps_system_search(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app.exe"))
    monkeypatch.setenv("PATH", "original")
    monkeypatch.setattr(os, "add_dll_directory", lambda path: pytest.fail("없는 폴더 등록"))
    adapters._prepare_mpv_runtime.cache_clear()
    try:
        assert adapters._prepare_mpv_runtime() is None
        assert os.environ["PATH"] == "original"
    finally:
        adapters._prepare_mpv_runtime.cache_clear()


def test_unprepared_frozen_transcription_never_downloads(tmp_path, monkeypatch):
    from my_video_manager.subtitles import TranscriberError
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(cuda_runtime.SubtitlePreparation, "prepare", lambda *a, **kw: pytest.fail("자식 다운로드"))
    monkeypatch.setattr(transcription, "prepare_cuda_runtime", lambda *a: pytest.fail("준비 전 CUDA 등록"))
    with pytest.raises(TranscriberError) as caught:
        transcription.transcribe_on_gpu(tmp_path / "video.mkv", tmp_path / "models", "ko")
    assert caught.value.kind == "preparation_required"
    assert "준비" in str(caught.value)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('frozen', [False, True])
def test_application_starts_model_cleanup_once_only_for_installation(tmp_path, monkeypatch, frozen):
    from my_video_manager import __main__
    calls = []
    signal = SimpleNamespace(connect=lambda callback: None)
    app = SimpleNamespace(setWindowIcon=lambda icon: None, setQuitOnLastWindowClosed=lambda value: None,
                          aboutToQuit=signal, exec=lambda: calls.append('exec') or 0,
                          property=lambda name: False)
    window = SimpleNamespace(tray=SimpleNamespace(open=lambda: None), show=lambda: calls.append('show'))
    instance = SimpleNamespace(start=lambda: True, close=lambda: None, activated=signal)
    monkeypatch.setattr(sys, 'frozen', frozen, raising=False)
    monkeypatch.setattr(sys, 'argv', ['app.exe', '--data-dir', str(tmp_path)])
    modules = {
        'PySide6.QtWidgets': SimpleNamespace(QApplication=lambda args: app, QMessageBox=SimpleNamespace(
            critical=lambda *args: pytest.fail(str(args)))),
        'PySide6.QtGui': SimpleNamespace(QIcon=lambda path: None),
        'my_video_manager.ui': SimpleNamespace(MainWindow=lambda core: window),
        'my_video_manager.single_instance': SimpleNamespace(SingleInstance=lambda *args: instance),
        'my_video_manager.web_thumbnail': SimpleNamespace(register_thumbnail_scheme=lambda: None),
        'my_video_manager.theme': SimpleNamespace(apply_theme=lambda app: None),
        'my_video_manager.app_logging': SimpleNamespace(configure_app_logging=lambda directory: None),
        'my_video_manager.backup_recovery': SimpleNamespace(open_with_backup_recovery=lambda *args: SimpleNamespace(
            close=lambda: None, backup_restore_status=lambda: None, subscription_clis=SimpleNamespace(resolve=None))),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(cuda_runtime.SubtitlePreparation, 'start_cleanup_if_ready',
                        lambda self: calls.append(('cleanup', self.data_directory)))
    assert __main__.main() == 0
    assert calls == (['show', ('cleanup', tmp_path), 'exec'] if frozen else ['show', 'exec'])


ENTRY_SCRIPT = Path(__file__).resolve().parents[1] / "installer" / "entry.py"


def _run_bundle_import_check(
    tmp_path,
    monkeypatch,
    capsys,
    *,
    create_capi: bool = True,
    bundled_directml: str | None = None,
    providers=("DmlExecutionProvider", "CPUExecutionProvider"),
    directml_check=lambda ort=None: (True, ""),
    vad_providers=("CPUExecutionProvider",),
    vad_speech=(),
):
    import runpy
    import my_video_manager
    from my_video_manager import scene_index

    ort_root = tmp_path / "onnxruntime"
    ort_root.mkdir(parents=True, exist_ok=True)
    capi = ort_root / "capi"
    if create_capi:
        capi.mkdir(parents=True, exist_ok=True)
    ort_init = ort_root / "__init__.py"
    ort_init.write_text("", encoding="utf-8")
    if bundled_directml is not None:
        (capi / bundled_directml).write_bytes(b"")

    session_calls = []
    check_calls = []
    vad_inputs = []

    def fake_inference_session(*args, **kwargs):
        session_calls.append((args, kwargs))
        raise AssertionError("GPU 세션이 생성되면 안 된다")

    fake_ort = SimpleNamespace(
        __file__=str(ort_init),
        get_available_providers=lambda: list(providers),
        InferenceSession=fake_inference_session,
    )

    def fake_check(ort=None):
        check_calls.append(ort)
        return directml_check(ort)

    vad_model = SimpleNamespace(session=SimpleNamespace(get_providers=lambda: list(vad_providers)))

    def fake_get_speech_timestamps(audio, *args, **kwargs):
        vad_inputs.append(audio)
        return list(vad_speech)

    fake_vad = SimpleNamespace(
        get_vad_model=lambda: vad_model,
        get_speech_timestamps=fake_get_speech_timestamps,
    )
    fake_faster_whisper = SimpleNamespace(__path__=[], vad=fake_vad)
    fake_qt_gui = SimpleNamespace(
        QImage=SimpleNamespace(fromData=lambda data, fmt: SimpleNamespace(isNull=lambda: False))
    )
    fake_qt_svg = SimpleNamespace(QSvgRenderer=object)
    fake_playback_icons = SimpleNamespace(svg=lambda name, color: "<svg/>")
    fake_ui = SimpleNamespace()

    monkeypatch.setattr(sys, "argv", [str(ENTRY_SCRIPT), "--check-bundle-imports"])
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_faster_whisper)
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", fake_vad)
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", fake_qt_gui)
    monkeypatch.setitem(sys.modules, "PySide6.QtSvg", fake_qt_svg)
    monkeypatch.setitem(sys.modules, "my_video_manager.playback_icons", fake_playback_icons)
    monkeypatch.setattr(my_video_manager, "playback_icons", fake_playback_icons, raising=False)
    monkeypatch.setitem(sys.modules, "my_video_manager.ui", fake_ui)
    monkeypatch.setattr(my_video_manager, "ui", fake_ui, raising=False)
    monkeypatch.setattr(scene_index, "check_directml_dll", fake_check)

    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(ENTRY_SCRIPT), run_name="__main__")
    captured = capsys.readouterr()
    return exited.value.code, captured.out, captured.err, SimpleNamespace(
        ort=fake_ort,
        session_calls=session_calls,
        check_calls=check_calls,
        vad_inputs=vad_inputs,
    )


@pytest.mark.parametrize("directml_result", [(True, ""), (False, "missing")])
def test_check_bundle_imports_passes_with_system_directml_and_cpu_vad(
    tmp_path, monkeypatch, capsys, directml_result
):
    code, out, err, state = _run_bundle_import_check(
        tmp_path, monkeypatch, capsys, directml_check=lambda ort=None: directml_result
    )
    assert code == 0, err
    assert out == "bundle-imports-ok\n"
    assert state.check_calls == [state.ort]
    assert state.session_calls == []
    assert len(state.vad_inputs) == 1 and state.vad_inputs[0].shape == (16000,)


@pytest.mark.parametrize("dll_name", ["DirectML.dll", "directml.dll"])
def test_check_bundle_imports_fails_when_directml_dll_is_bundled(tmp_path, monkeypatch, capsys, dll_name):
    code, out, err, _state = _run_bundle_import_check(
        tmp_path, monkeypatch, capsys, bundled_directml=dll_name
    )
    assert code == 1
    assert "bundle-imports-ok" not in out
    assert "DirectML.dll" in err


def test_check_bundle_imports_fails_without_dml_provider(tmp_path, monkeypatch, capsys):
    code, out, err, _state = _run_bundle_import_check(
        tmp_path, monkeypatch, capsys, providers=("CPUExecutionProvider",)
    )
    assert code == 1
    assert "bundle-imports-ok" not in out
    assert "DirectML" in err


def test_check_bundle_imports_fails_when_directml_check_raises(tmp_path, monkeypatch, capsys):
    def explode(ort=None):
        raise RuntimeError("directml probe error")

    code, out, err, _state = _run_bundle_import_check(
        tmp_path, monkeypatch, capsys, directml_check=explode
    )
    assert code == 1
    assert "bundle-imports-ok" not in out
    assert "directml probe error" in err


def test_check_bundle_imports_fails_when_silero_vad_does_not_use_cpu(tmp_path, monkeypatch, capsys):
    code, out, err, _state = _run_bundle_import_check(
        tmp_path, monkeypatch, capsys, vad_providers=("DmlExecutionProvider", "CPUExecutionProvider")
    )
    assert code == 1
    assert "bundle-imports-ok" not in out
    assert "CPUExecutionProvider" in err


def test_check_bundle_imports_fails_when_capi_directory_is_missing(tmp_path, monkeypatch, capsys):
    code, out, err, _state = _run_bundle_import_check(
        tmp_path, monkeypatch, capsys, create_capi=False
    )
    assert code == 1
    assert "bundle-imports-ok" not in out
    assert "onnxruntime/capi" in err

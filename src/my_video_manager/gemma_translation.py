"""Gemma 로컬 번역 주체. 저장한 설정으로 llama-server를 켜고 대기열의 묶음을 그 서버로 보낸다."""

from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread

from .gemma_assets import GemmaAssetError, GemmaAssets, check_gguf
from .llama_server import (AUTO_BACKEND, BACKENDS, LlamaServer, LlamaServerError, LlamaServerStopped, ServerConfig,
                           select_backend)
from .openai_compatible import OpenAICompatibleTranslator, parse_base_url
from .translation import TranslationCancelled, TranslationError
from .translation_options import GEMMA_CONTEXT_SIZES, LOCAL_GGUF, GemmaSettings

# 느린 CPU에서는 한 묶음에 몇 분이 걸린다. 취소와 받아쓰기는 이 시간과 상관없이 요청을 바로 끊는다.
RESPONSE_SECONDS = 1800
_CONTEXT_FULL = 'exceeds the available context size'


class GemmaTranslation:
    """설정, 받은 파일, 서버를 하나로 묶는다. 화면은 이 객체를 직접 쓴다.

    작업에 고정한 옵션 대신 요청할 때의 설정을 쓴다. 받기·지우기·장치 확인은 작업자 스레드에서 부른다.
    """

    def __init__(self, settings, connect, assets: GemmaAssets, server: LlamaServer, *, detect=select_backend):
        self._settings, self._connect = settings, connect
        self._assets, self._server, self._detect = assets, server, detect
        self._detected: str | None = None  # 그래픽카드는 앱을 켠 동안 바뀌지 않는다고 본다.

    def snapshot(self) -> dict:
        """공개 표시 값. 파일 기록만 읽고 장치를 확인하거나 서버를 켜지 않는다. detected는 확인하기 전에는 None이다."""
        saved, defaults = GemmaSettings.load(self._settings), GemmaSettings()
        return dict(model=saved.model, path=saved.path, device=saved.device, batch_size=saved.batch_size,
                    context_size=saved.context_size, temperature=saved.temperature,
                    defaults=dict(batch_size=defaults.batch_size, context_size=defaults.context_size,
                                  temperature=defaults.temperature),
                    context_sizes=list(GEMMA_CONTEXT_SIZES), detected=self._detected,
                    presets=[dict(id=item.id, label=item.label, size=item.model.size, vram_gb=item.vram_gb,
                                  ram_gb=item.ram_gb, installed=self._assets.model(item.id) is not None)
                             for item in self._assets.presets],
                    runtimes=[dict(backend=item.backend, size=sum(asset.size for asset in item.assets),
                                   installed=self._assets.runtime(item.backend) is not None)
                              for item in self._assets.runtimes])

    def missing(self) -> str:
        """저장한 설정으로 번역하려면 더 받아야 하는 것: 'model', 'runtime', 없으면 빈 문자열. 장치를 확인하지 않는다."""
        settings = GemmaSettings.load(self._settings)
        if settings.model == LOCAL_GGUF:
            try:
                check_gguf(settings.path)
            except GemmaAssetError:
                return 'model'
        elif self._assets.model(settings.model) is None:
            return 'model'
        ready = any(self._assets.runtime(backend) for backend in self._backends(settings.device, self._detected))
        return '' if ready else 'runtime'

    @staticmethod
    def _backends(device: str, detected: str | None) -> tuple[str, ...]:
        """써 볼 순서. auto는 가장 빠른 장치의 런타임을 받지 않았으면 받아 둔 다음 장치로 돌린다."""
        if device != AUTO_BACKEND:
            return (device,)
        return BACKENDS[BACKENDS.index(detected):] if detected else BACKENDS

    def save(self, *, model: str, path: str = '', device: str = AUTO_BACKEND, batch_size: int, context_size: int,
             temperature: float) -> None:
        """입력이 잘못되면 ValueError다. 모델을 아직 받지 않았어도 저장한다."""
        changed = GemmaSettings.parse(model=model, path=path, device=device, batch_size=batch_size,
                                      context_size=context_size, temperature=temperature)
        before = GemmaSettings.load(self._settings)
        with self._connect() as db:
            changed.store(db)
        if changed.server_settings != before.server_settings:
            # 진행 중이거나 받아쓰기를 기다리던 묶음은 새 설정으로 다시 한다. 화면 스레드가 프로세스가 끝나기를 기다리지 않게 뒤에서 끈다.
            Thread(target=self._server.stop, name='gemma-restart', daemon=True).start()

    def detect_device(self, cancellation: Event | None = None) -> str:
        """이 PC에서 쓸 수 있는 가장 빠른 장치. 처음 한 번만 자식 프로세스로 확인한다."""
        if self._detected is None:
            self._detected = self._detect(AUTO_BACKEND, cancellation=cancellation)
        return self._detected

    def install_runtime(self, backend, *, cancellation=None, progress=None) -> Path:
        return self._assets.install_runtime(backend, cancellation=cancellation, progress=progress)

    def install_model(self, preset, *, cancellation=None, progress=None) -> Path:
        return self._assets.install_model(preset, cancellation=cancellation, progress=progress)

    def remove_runtime(self, backend) -> None:
        with self._server.closed(self._assets.runtime(backend)):
            self._assets.remove_runtime(backend)

    def remove_model(self, preset) -> None:
        with self._server.closed(self._assets.model(preset)):
            self._assets.remove_model(preset)

    @contextmanager
    def gpu_reserved(self):
        with self._server.gpu_reserved():
            yield

    def stop(self) -> None:
        self._server.stop()

    def translate(self, lines, spoken_language, *, cancellation=None, model='', effort='', **request):
        cancellation = cancellation if cancellation is not None else Event()
        mark = self._server.mark()
        settings = GemmaSettings.load(self._settings)
        try:
            config = self._config(settings, cancellation)
            with self._server.using(config, cancellation, since=mark) as server:
                translator = OpenAICompatibleTranslator(parse_base_url(server.url), lambda: None,
                                                        timeout=RESPONSE_SECONDS,
                                                        parameters={'temperature': settings.temperature})
                try:
                    return translator.translate(lines, spoken_language, model=settings.model_name,
                                                cancellation=cancellation, **request)
                except TranslationError as error:
                    if server.stopped:
                        raise LlamaServerStopped from None
                    raise self._local_error(error, server) from None
        except LlamaServerStopped:
            # 받아쓰기나 설정 변경으로 끊긴 묶음은 실패가 아니다. 대기열이 다시 부른다.
            raise TranslationCancelled from None
        except LlamaServerError as error:
            raise TranslationError('gemma_server', f'{error} {error.detail}'.strip()) from None

    def _config(self, settings: GemmaSettings, cancellation: Event) -> ServerConfig:
        if settings.model == LOCAL_GGUF:
            try:
                model = check_gguf(settings.path)
            except GemmaAssetError as error:
                raise TranslationError('gemma_model_missing', str(error)) from None
        else:
            model = self._assets.model(settings.model)
        if model is None:
            raise TranslationError('gemma_model_missing', '고른 모델을 아직 내려받지 않았습니다.')
        detected = self.detect_device(cancellation) if settings.device == AUTO_BACKEND else None
        for backend in self._backends(settings.device, detected):
            executable = self._assets.runtime(backend)
            if executable is not None:
                return ServerConfig(executable, model, backend, settings.context_size)
        raise TranslationError('gemma_runtime_missing', '고른 장치의 실행 파일을 아직 내려받지 않았습니다.')

    def _local_error(self, error: TranslationError, server) -> TranslationError:
        """서버 주소와 키를 안내하는 범용 API 문구를 이 PC의 서버에 맞게 바꾼다."""
        if _CONTEXT_FULL in error.detail:
            return TranslationError('gemma_context', error.detail)
        if error.kind == 'format':
            return error
        if error.kind == 'response_timeout':
            return TranslationError('gemma_timeout', error.detail)
        crash = self._server.crash_detail(server) if error.kind == 'connection' else None
        return TranslationError('gemma_server', crash or error.detail)

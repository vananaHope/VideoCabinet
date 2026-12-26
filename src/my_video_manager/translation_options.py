"""번역 방식별 모델 선택, 범용 API와 Gemma 로컬 설정과 저장. 화면에는 공개 표시 값만 돌려준다."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re

from .gemma_assets import GemmaAssetError, check_gguf
from .llama_server import AUTO_BACKEND, BACKENDS
from .openai_compatible import ApiEndpoint, parse_base_url
from .runtime_assets import GEMMA_PRESETS
from .translation_models import (
    API_PRESETS, API_PROVIDER, CLI_EFFORTS, CLI_PROVIDERS, DEFAULT_PROVIDER, EXPENSIVE_EFFORTS, GEMMA_PROVIDER,
    PROVIDERS,
    model_choice, provider, stored_provider,
)

API_SETTINGS_KEY = 'translation.api'
MAX_API_BATCH_SIZE = 200
MAX_REQUEST_INTERVAL = 600
GEMMA_SETTINGS_KEY = 'translation.gemma'
LOCAL_GGUF = 'file'  # 프리셋 대신 path의 .gguf 파일을 쓴다.
MAX_GEMMA_BATCH_SIZE = 80
GEMMA_CONTEXT_SIZES = (4096, 8192, 16384, 32768)
MAX_TEMPERATURE = 2


@dataclass(frozen=True)
class ApiSettings:
    """검증한 범용 API 설정. 키는 api_key_store에만 있다."""

    preset: str
    endpoint: ApiEndpoint
    model: str
    request_interval: float = 0  # 요청을 시작한 때부터 다음 요청까지의 최소 초
    batch_size: int = provider(API_PROVIDER).batch_size

    @classmethod
    def parse(cls, *, preset, base_url, model, request_interval, batch_size):
        if preset not in {item.id for item in API_PRESETS}:
            raise ValueError('지원하지 않는 API 프리셋입니다.')
        endpoint = parse_base_url(base_url)
        model = model.strip() if isinstance(model, str) else ''
        if not model:
            raise ValueError('모델 ID를 입력하세요.')
        check_model_id(API_PROVIDER, model)
        # bool은 수로 읽지 않는다.
        if type(request_interval) not in (int, float) or not 0 <= request_interval <= MAX_REQUEST_INTERVAL:
            raise ValueError(f'요청 최소 간격은 0~{MAX_REQUEST_INTERVAL}초 사이로 입력하세요.')
        if type(batch_size) is not int or not 1 <= batch_size <= MAX_API_BATCH_SIZE:
            raise ValueError(f'묶음 크기는 1~{MAX_API_BATCH_SIZE}줄 사이의 정수로 입력하세요.')
        return cls(preset, endpoint, model, request_interval, batch_size)

    @classmethod
    def load(cls, settings):
        """저장한 설정. 저장한 적이 없거나 읽을 수 없으면 None이고 다른 서버로 대신하지 않는다."""
        try:
            return cls.parse(**settings.get(API_SETTINGS_KEY, None))
        except (TypeError, ValueError):
            return None

    def store(self, db):
        value = asdict(self)
        value['base_url'] = value.pop('endpoint')['base_url']
        store_setting(db, API_SETTINGS_KEY, value)


@dataclass(frozen=True)
class GemmaSettings:
    """검증한 Gemma 로컬 설정. 모델 파일과 실행 파일이 준비됐는지는 담지 않는다."""

    model: str = GEMMA_PRESETS[0].id  # 프리셋 ID 또는 LOCAL_GGUF
    path: str = ''
    device: str = AUTO_BACKEND
    batch_size: int = provider(GEMMA_PROVIDER).batch_size
    context_size: int = 8192
    temperature: float = 0.3

    @property
    def model_name(self) -> str:
        return Path(self.path).name if self.model == LOCAL_GGUF else self.model

    @property
    def server_settings(self):
        """바뀌면 서버를 다시 켜야 하는 값."""
        return self.model, self.path, self.device, self.context_size

    @classmethod
    def parse(cls, *, model, path, device, batch_size, context_size, temperature):
        if model == LOCAL_GGUF:
            if not isinstance(path, str) or not path.strip():
                raise ValueError('.gguf 모델 파일을 고르세요.')
            try:
                path = str(check_gguf(path.strip()))
            except GemmaAssetError as error:
                raise ValueError(str(error)) from None
        elif model in [item.id for item in GEMMA_PRESETS]:
            path = ''
        else:
            raise ValueError('지원하지 않는 Gemma 모델입니다.')
        value = cls(model, path, device, batch_size, context_size, temperature)
        value._check()
        return value

    def _check(self):
        if self.device not in (AUTO_BACKEND, *BACKENDS):
            raise ValueError('지원하지 않는 장치입니다.')
        # bool은 수로 읽지 않는다.
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= MAX_GEMMA_BATCH_SIZE:
            raise ValueError(f'묶음 크기는 1~{MAX_GEMMA_BATCH_SIZE}줄 사이의 정수로 입력하세요.')
        if type(self.context_size) is not int or self.context_size not in GEMMA_CONTEXT_SIZES:
            raise ValueError('지원하지 않는 문맥 크기입니다.')
        if type(self.temperature) not in (int, float) or not 0 <= self.temperature <= MAX_TEMPERATURE:
            raise ValueError(f'Temperature는 0~{MAX_TEMPERATURE} 사이로 입력하세요.')

    @classmethod
    def load(cls, settings):
        """저장한 설정. 저장한 적이 없거나 읽을 수 없으면 기본값이다. 파일이 사라진 것은 번역할 때 알린다."""
        try:
            value = cls(**settings.get(GEMMA_SETTINGS_KEY, {}))
            value._check()
            if not isinstance(value.path, str) or value.model not in {LOCAL_GGUF, *(item.id for item in GEMMA_PRESETS)}:
                return cls()
            return value
        except (TypeError, ValueError):
            return cls()

    def store(self, db):
        store_setting(db, GEMMA_SETTINGS_KEY, asdict(self))


def store_setting(db, name, value):
    db.execute('INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (name, json.dumps(value, ensure_ascii=False)))


def check_model_id(identifier, model):
    """빈 값은 기본 모델이다. CLI 모델은 명령 인자가 되므로 좁게, 서버마다 형식이 다른 API 모델은 넓게 받는다."""
    if model == '':
        return
    if identifier == API_PROVIDER:
        valid = isinstance(model, str) and model.isprintable() and len(model) <= 300
    else:
        valid = isinstance(model, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*', model)
    if not valid:
        raise ValueError('모델 ID 형식이 올바르지 않습니다.')


class TranslationOptions:
    def __init__(self, settings, connect):
        self.settings, self.connect = settings, connect

    def selection(self, identifier):
        item = provider(identifier)
        if identifier == API_PROVIDER:
            api = ApiSettings.load(self.settings)
            return dict(provider=identifier, model=api.model if api else '', effort='')
        if identifier == GEMMA_PROVIDER:
            return dict(provider=identifier, model=GemmaSettings.load(self.settings).model_name, effort='')
        model = self.settings.get('translation.model.' + identifier, item.default_model)
        if not isinstance(model, str):
            model = item.default_model
        effort = self.settings.get('translation.effort.' + identifier, '')
        if not isinstance(effort, str) or effort not in (model_choice(identifier, model).reasoning_efforts or ()):
            effort = ''
        return dict(provider=identifier, model=model, effort=effort)

    def batch_size(self, identifier):
        if identifier == GEMMA_PROVIDER:
            return GemmaSettings.load(self.settings).batch_size
        api = ApiSettings.load(self.settings) if identifier == API_PROVIDER else None
        return api.batch_size if api else provider(identifier).batch_size

    def snapshot(self):
        selected = stored_provider(self.settings.get('translation.cli', DEFAULT_PROVIDER))
        return dict(provider=selected,
                    selections=[self.selection(name) for name in CLI_PROVIDERS],
                    providers=[dict(id=p.id, label=p.label, default_model=p.default_model,
                                    notice=p.external_notice, models=[self.model_data(m) for m in p.models],
                                    custom_efforts=list(model_choice(p.id, 'custom').reasoning_efforts or ()),
                                    effort_suffixes=list(CLI_EFFORTS) if p.id == 'antigravity' else [],
                                    unknown_model=self.model_data(model_choice(p.id, 'custom')),
                                    expensive_efforts=list(EXPENSIVE_EFFORTS),
                                    effort_notice='번역이 느려지고 구독 사용량을 더 씁니다.') for p in PROVIDERS
                               # 설정 화면(#560)이 생기기 전에는 이미 고른 경우에만 보인다.
                               if p.id != GEMMA_PROVIDER or selected == GEMMA_PROVIDER])

    @staticmethod
    def model_data(choice):
        return dict(id=choice.model_id, label=choice.label, efforts=list(choice.reasoning_efforts or ()))

    def parse(self, identifier, selections):
        """검사한 저장 값과 안내. selections는 구독 CLI만이고, 나머지 방식의 모델은 자기 설정에 있다."""
        provider(identifier)
        changes = {'translation.cli': identifier}
        notices = []
        names = [s.get('provider') for s in selections] if isinstance(selections, list) else []
        if sorted(names, key=str) != sorted(CLI_PROVIDERS):
            raise ValueError('방식별 모델 설정이 필요합니다.')
        for selection in selections:
            name, model, effort = selection['provider'], selection['model'], selection['effort']
            check_model_id(name, model)
            if not isinstance(effort, str) or (effort and effort not in (model_choice(name, model).reasoning_efforts or ())):
                if effort:
                    notices.append('지원하지 않는 추론 강도를 기본으로 되돌렸습니다.')
                effort = ''
            changes['translation.model.' + name] = model
            changes['translation.effort.' + name] = effort
        return changes, ' '.join(notices)

    def store(self, changes):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for name, value in changes.items():
                store_setting(db, name, value)

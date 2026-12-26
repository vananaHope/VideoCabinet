"""번역 방식별 모델 선택, 범용 API 설정과 저장. 화면에는 공개 표시 값만 돌려준다."""
from dataclasses import asdict, dataclass, replace
import json
import re

from .openai_compatible import ApiEndpoint, parse_base_url
from .translation_models import (
    API_PRESETS, API_PROVIDER, CLI_EFFORTS, CLI_PROVIDERS, PROVIDERS, DEFAULT_PROVIDER, EXPENSIVE_EFFORTS,
    model_choice, provider, stored_provider,
)

API_SETTINGS_KEY = 'translation.api'
MAX_API_BATCH_SIZE = 200
MAX_REQUEST_INTERVAL = 600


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
        model = self.settings.get('translation.model.' + identifier, item.default_model)
        if not isinstance(model, str):
            model = item.default_model
        effort = self.settings.get('translation.effort.' + identifier, '')
        if not isinstance(effort, str) or effort not in (model_choice(identifier, model).reasoning_efforts or ()):
            effort = ''
        return dict(provider=identifier, model=model, effort=effort)

    def batch_size(self, identifier):
        api = ApiSettings.load(self.settings) if identifier == API_PROVIDER else None
        return api.batch_size if api else provider(identifier).batch_size

    def snapshot(self):
        selected = stored_provider(self.settings.get('translation.cli', DEFAULT_PROVIDER))
        # 주소와 키를 입력할 화면이 생기기 전(#556)에는 이미 쓰고 있을 때만 범용 API를 보인다.
        shown = [p for p in PROVIDERS if p.id in (selected, *CLI_PROVIDERS)]
        return dict(provider=selected,
                    selections=[self.selection(p.id) for p in shown],
                    providers=[dict(id=p.id, label=p.label, default_model=p.default_model,
                                    notice=p.external_notice, models=[self.model_data(m) for m in p.models],
                                    custom_efforts=list(model_choice(p.id, 'custom').reasoning_efforts or ()),
                                    effort_suffixes=list(CLI_EFFORTS) if p.id == 'antigravity' else [],
                                    unknown_model=self.model_data(model_choice(p.id, 'custom')),
                                    expensive_efforts=list(EXPENSIVE_EFFORTS),
                                    effort_notice='번역이 느려지고 구독 사용량을 더 씁니다.') for p in shown])

    @staticmethod
    def model_data(choice):
        return dict(id=choice.model_id, label=choice.label, efforts=list(choice.reasoning_efforts or ()))

    def save(self, identifier, selections):
        provider(identifier)
        changes = {'translation.cli': identifier}
        notices = []
        api = None
        names = [s.get('provider') for s in selections] if isinstance(selections, list) else []
        if sorted(names, key=str) not in (sorted(CLI_PROVIDERS), sorted((*CLI_PROVIDERS, API_PROVIDER))):
            raise ValueError('방식별 모델 설정이 필요합니다.')
        for selection in selections:
            name, model, effort = selection['provider'], selection['model'], selection['effort']
            check_model_id(name, model)
            if name == API_PROVIDER:
                if name == identifier and not model.strip():
                    raise ValueError('모델 ID를 입력하세요.')
                api = ApiSettings.load(self.settings)
                api = replace(api, model=model.strip()) if api and model.strip() else None
                continue
            if not isinstance(effort, str) or (effort and effort not in (model_choice(name, model).reasoning_efforts or ())):
                if effort:
                    notices.append('지원하지 않는 추론 강도를 기본으로 되돌렸습니다.')
                effort = ''
            changes['translation.model.' + name] = model
            changes['translation.effort.' + name] = effort
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for name, value in changes.items():
                store_setting(db, name, value)
            if api:
                api.store(db)
        return ' '.join(notices)

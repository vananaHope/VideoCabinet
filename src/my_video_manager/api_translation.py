"""범용 API 번역 주체. 하나뿐인 주소·모델·키 설정을 갖고 대기열의 묶음을 그 서버로 보낸다."""

from threading import Event, RLock
import time

from .api_key_store import ApiKey, ApiKeyStoreError
from .openai_compatible import ConnectionCheck, OpenAICompatibleTranslator, parse_base_url
from .translation import TranslationCancelled, TranslationError
from .translation_models import API_PRESETS, API_PROVIDER, provider
from .translation_options import ApiSettings


class ApiTranslation:
    """작업에 고정한 옵션 대신 요청할 때의 설정을 쓴다. 옛 모델이나 키를 새 서버로 보내지 않기 위해서다."""

    def __init__(self, settings, connect, keys):
        self._settings, self._connect, self._keys = settings, connect, keys
        self._changing = RLock()  # 주소와 키는 함께 바뀌고 함께 읽힌다.
        self._key_changes = 0
        self._translator = None
        self._last_request = None

    def _current(self):
        return ApiSettings.load(self._settings)

    def snapshot(self):
        """공개 표시 값. 키는 가린 값과 그 키를 쓰는 서버만 담는다."""
        saved = self._current()
        first = API_PRESETS[0]
        key, key_error = None, ''
        try:
            key = self._keys.saved()
        except ApiKeyStoreError as error:
            key_error = str(error)
        return dict(preset=saved.preset if saved else first.id,
                    base_url=saved.endpoint.base_url if saved else first.base_url,
                    model=saved.model if saved else '',
                    request_interval=saved.request_interval if saved else 0,
                    batch_size=saved.batch_size if saved else provider(API_PROVIDER).batch_size,
                    saved=saved is not None, local=saved is not None and saved.endpoint.local,
                    server=saved.endpoint.origin if saved else '',
                    key=dict(server=key[0], masked=key[1].masked()) if key else None, key_error=key_error,
                    presets=[dict(id=item.id, label=item.label, base_url=item.base_url,
                                  requires_key=item.requires_key) for item in API_PRESETS])

    def save(self, *, preset, base_url, model, request_interval, batch_size, api_key):
        """api_key가 비어 있으면 같은 서버에 저장한 키를 그대로 쓴다. 다른 서버의 키는 쓰지 않는다."""
        changed = ApiSettings.parse(preset=preset, base_url=base_url, model=model,
                                    request_interval=request_interval, batch_size=batch_size)
        endpoint = changed.endpoint
        key = ApiKey(api_key) if api_key else None
        with self._changing:
            if key is None and not endpoint.local and self._keys.read(endpoint.origin) is None:
                raise ValueError('원격 서버에는 API 키가 필요합니다. 이 서버의 API 키를 입력하세요.')
            with self._connect() as db:
                db.execute('BEGIN IMMEDIATE')
                changed.store(db)
                if key is not None:
                    self._keys.save(key, endpoint.origin)  # 실패하면 설정도 되돌린다.
            self._key_changes += key is not None

    def delete_key(self):
        with self._changing:
            self._keys.delete()
            self._key_changes += 1

    def check(self, *, base_url=None, api_key='', cancellation=None) -> ConnectionCheck:
        """저장하지 않은 주소·키도 확인한다. 비운 값은 저장한 값을 쓴다. 요청 간격은 적용하지 않는다."""
        if base_url is None:
            saved = self._current()
            if saved is None:
                raise ValueError('Base URL을 입력하세요.')
            endpoint = saved.endpoint
        else:
            endpoint = parse_base_url(base_url)
        key = ApiKey(api_key) if api_key else None
        translator = OpenAICompatibleTranslator(endpoint, lambda: key or self._saved_key(endpoint))
        return translator.check_connection(cancellation=cancellation)

    def translate(self, lines, spoken_language, *, model='', effort='', **request):
        with self._changing:
            current, key_changes = self._current(), self._key_changes
            if current is None:
                raise TranslationError('api_settings_missing', '저장한 범용 API 설정이 없습니다.')
            if self._translator is None or self._translator.endpoint != current.endpoint:
                # response_format을 받지 않는 모델을 기억하므로 주소가 같으면 다시 쓴다.
                self._translator = OpenAICompatibleTranslator(
                    current.endpoint, lambda: self._key(current.endpoint), pace=self._pace)
            translator = self._translator
        try:
            return translator.translate(lines, spoken_language, model=current.model, **request)
        except TranslationError:
            # 기다리는 동안 설정을 바꿨으면 옛 서버의 실패로 작업을 멈추지 않고 새 설정으로 다시 한다.
            if self._current() != current or self._key_changes != key_changes:
                raise TranslationCancelled from None
            raise

    def _key(self, endpoint):
        with self._changing:
            current = self._current()
            if current is None or current.endpoint != endpoint:
                raise TranslationCancelled
            return self._saved_key(endpoint)

    def _saved_key(self, endpoint):
        """읽지 못하는 키는 키가 필요 없는 로컬 서버를 막지 않는다."""
        try:
            return self._keys.read(endpoint.origin)
        except ApiKeyStoreError:
            if endpoint.local:
                return None
            raise

    def _pace(self, cancellation: Event):
        while self._last_request is not None:
            current = self._current()  # 기다리는 동안 줄인 간격도 바로 따른다.
            remaining = self._last_request + (current.request_interval if current else 0) - time.monotonic()
            if remaining <= 0:
                break
            if cancellation.wait(min(remaining, 1)):
                raise TranslationCancelled
        self._last_request = time.monotonic()

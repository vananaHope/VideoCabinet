"""번역 대화상자의 범용 API 입력: 저장한 값 보이기, 입력 풀기, 연결 확인. 저장한 키의 원문은 화면으로 보내지 않는다."""
from .openai_compatible import parse_base_url
from .translation import TranslationError
from .web_translation_data import TranslationApiCheckData, TranslationApiDraftData

MODELS_UNSUPPORTED = '서버가 모델 목록을 주지 않습니다. Base URL이 맞는지 확인하고, 맞다면 모델 ID를 직접 입력하세요.'
KEY_UNCHECKED = '키를 확인하지 않고 목록을 주는 서버도 있어, 키 오류는 번역할 때 나올 수 있습니다.'
# 대기열을 두고 쓴 TranslationError 문구가 연결 확인에는 맞지 않는 종류.
CHECK_FAILURES = {
    'api_key_missing': '이 서버에는 API 키가 필요합니다. 키를 입력한 뒤 다시 확인하세요.',
    'usage_limit': '서버의 요청 한도에 걸렸습니다. 잠시 뒤 다시 확인하세요.',
    'format': '서버의 응답이 모델 목록 형식이 아닙니다. Base URL을 확인하세요.',
}
LOCAL_UNREACHABLE = '이 PC의 서버에 연결하지 못했습니다. 서버가 켜져 있는지, 주소와 포트가 맞는지 확인하세요.'
# 문구가 상태를 다 말하지 못해 서버가 준 사유(키는 가려져 있다)를 덧붙이는 종류.
DETAILED = frozenset({'api_key_rejected', 'request_rejected', 'server', 'usage_limit'})


def _checked(tone, message, models=()) -> TranslationApiCheckData:
    return TranslationApiCheckData(pending=False, tone=tone, message=message, models=list(models))


def _outcome(result, local) -> TranslationApiCheckData:
    if result.status == 'connected' and result.models:
        message = f'모델 {len(result.models)}개를 불러왔습니다. 모델 목록에서 고르거나 모델 ID를 직접 입력하세요.'
        return _checked('success', message if local else f'{message}\n{KEY_UNCHECKED}', result.models)
    if result.status == 'connected':
        return _checked('warning', '서버에 연결했지만 쓸 수 있는 모델이 없습니다. 서버에 모델을 받은 뒤 다시 확인하세요.')
    if result.status == 'models_unsupported':
        return _checked('warning', MODELS_UNSUPPORTED)
    if result.status == 'connection' and local:
        return _checked('error', LOCAL_UNREACHABLE)
    message = CHECK_FAILURES.get(result.status) or str(TranslationError(result.status, result.detail))
    return _checked('error', f'{message}\n{result.detail}' if result.status in DETAILED and result.detail else message)


def _number(text, kind):
    """숫자가 아니면 None이다. 범위와 안내 문구는 ApiSettings.parse가 정한다."""
    try:
        return kind(text)
    except (TypeError, ValueError):
        return None


class ApiForm:
    """settings는 저장한 값, checked는 마지막 연결 확인(없으면 None)이다."""

    def __init__(self, model):
        self.model, self.core = model, model.core
        self.settings = self.core.translation_api_settings()
        self.checked = None
        self.worker = None

    def draft(self) -> TranslationApiDraftData:
        saved = self.settings
        return TranslationApiDraftData(preset=saved['preset'], base_url=saved['base_url'], model=saved['model'],
                                       request_interval=f"{saved['request_interval']:g}",
                                       batch_size=str(saved['batch_size']), api_key='')

    @staticmethod
    def parse(draft):
        """입력을 save_translation_api_settings의 인자로 바꾼다."""
        if not isinstance(draft, dict):
            raise ValueError('범용 API 설정을 입력하세요.')
        return dict(preset=draft.get('preset'), base_url=draft.get('base_url'), model=draft.get('model'),
                    request_interval=_number(draft.get('request_interval'), float),
                    batch_size=_number(draft.get('batch_size'), int), api_key=draft.get('api_key') or '')

    def check(self, draft):
        entered = self.parse(draft)
        self.cancel()
        try:
            local = parse_base_url(entered['base_url']).local
        except ValueError as error:
            self.checked = _checked('error', str(error))
            return
        self.checked = TranslationApiCheckData(pending=True, tone='', message='', models=[])

        def done(result, error):
            self.worker = None
            self.checked = _checked('error', error) if result is None else _outcome(result, local)
            self.model.owner.publish()
        self.worker = self.model.owner.window.translations.check_api(
            done, base_url=entered['base_url'], api_key=entered['api_key'])

    def cancel(self):
        if self.worker is not None:
            self.worker.cancel()
            self.worker = None

    def delete_key(self):
        self.core.delete_translation_api_key()
        # 지운 키로 받은 연결 확인 결과는 더 맞지 않는다.
        self.cancel()
        self.checked = None
        self.settings = self.core.translation_api_settings()
        self.model.information = '저장한 API 키를 지웠습니다.'

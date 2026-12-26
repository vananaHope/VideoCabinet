"""번역 방식별 모델 선택과 저장. 화면에는 공개 표시 값만 돌려준다."""
import json
import re

from .translation_models import (
    CLI_EFFORTS, PROVIDERS, DEFAULT_PROVIDER, EXPENSIVE_EFFORTS, model_choice, provider, stored_provider,
)


class TranslationOptions:
    def __init__(self, settings, connect):
        self.settings, self.connect = settings, connect

    def selection(self, identifier):
        item = provider(identifier)
        model = self.settings.get('translation.model.' + identifier, item.default_model)
        if not isinstance(model, str):
            model = item.default_model
        effort = self.settings.get('translation.effort.' + identifier, '')
        if not isinstance(effort, str) or effort not in (model_choice(identifier, model).reasoning_efforts or ()):
            effort = ''
        return dict(provider=identifier, model=model, effort=effort)

    def snapshot(self):
        return dict(provider=stored_provider(self.settings.get('translation.cli', DEFAULT_PROVIDER)),
                    selections=[self.selection(p.id) for p in PROVIDERS],
                    providers=[dict(id=p.id, label=p.label, default_model=p.default_model,
                                    notice=p.external_notice, models=[self.model_data(m) for m in p.models],
                                    custom_efforts=list(model_choice(p.id, 'custom').reasoning_efforts or ()),
                                    effort_suffixes=list(CLI_EFFORTS) if p.id == 'antigravity' else [],
                                    unknown_model=self.model_data(model_choice(p.id, 'custom')),
                                    expensive_efforts=list(EXPENSIVE_EFFORTS),
                                    effort_notice='번역이 느려지고 구독 사용량을 더 씁니다.') for p in PROVIDERS])

    @staticmethod
    def model_data(choice):
        return dict(id=choice.model_id, label=choice.label, efforts=list(choice.reasoning_efforts or ()))

    def save(self, identifier, selections):
        provider(identifier)
        changes = {'translation.cli': identifier}
        notices = []
        if not isinstance(selections, list) or len(selections) != len(PROVIDERS) or {s.get('provider') for s in selections} != {p.id for p in PROVIDERS}:
            raise ValueError('방식별 모델 설정이 필요합니다.')
        for selection in selections:
            name, model, effort = selection['provider'], selection['model'], selection['effort']
            provider(name)
            if not isinstance(model, str) or (model and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*', model)):
                raise ValueError('모델 ID 형식이 올바르지 않습니다.')
            if not isinstance(effort, str) or (effort and effort not in (model_choice(name, model).reasoning_efforts or ())):
                if effort:
                    notices.append('지원하지 않는 추론 강도를 기본으로 되돌렸습니다.')
                effort = ''
            changes['translation.model.' + name] = model
            changes['translation.effort.' + name] = effort
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for name, value in changes.items():
                db.execute('INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                           (name, json.dumps(value, ensure_ascii=False)))
        return ' '.join(notices)

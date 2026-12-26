"""번역 대화상자와 설정에 보이는 Gemma 로컬의 모델·실행 파일·장치 상태와 단추."""
from pathlib import Path

from .gemma_controls import GemmaControls, GemmaOutcome, GemmaTask
from .llama_server import AUTO_BACKEND, BACKENDS
from .translation_options import LOCAL_GGUF
from .web_translation_data import (TranslationGemmaData, TranslationGemmaDraftData, TranslationGemmaFileData,
                                   TranslationGemmaNoticeData, TranslationGemmaSummaryData, TranslationGemmaTaskData)

DEVICES = {'cuda': 'NVIDIA (CUDA)', 'vulkan': 'Vulkan', 'cpu': 'CPU'}
DEVICE_DETAILS = {
    'cuda': 'NVIDIA 그래픽카드에서 돌립니다.',
    'vulkan': 'AMD·Intel을 포함한 그래픽카드에서 돌립니다.',
    'cpu': '그래픽카드를 쓰지 않습니다. 느리지만 받아쓰기와 함께 돌 수 있습니다.',
}
PHASES = {'verify': '받은 파일을 확인하는 중…', 'extract': '압축을 푸는 중…'}


def size_label(size: int) -> str:
    return f'{size / 1e9:.1f} GB' if size >= 1e9 else f'{size / 1e6:.0f} MB'


def _draft(state: dict) -> TranslationGemmaDraftData:
    return TranslationGemmaDraftData(model=state['model'], path=state['path'], device=state['device'],
                                     batch_size=str(state['batch_size']), context_size=str(state['context_size']),
                                     temperature=f"{state['temperature']:g}")


def _models(state: dict) -> list[TranslationGemmaFileData]:
    return [*(TranslationGemmaFileData(
        id=item['id'], label=item['label'], size=item['size'], installed=item['installed'],
        detail=f"{size_label(item['size'])} · 그래픽 메모리 {item['vram_gb']} GB 이상을 권장합니다. CPU로 돌리면 RAM "
               f"{item['ram_gb']} GB 이상을 권장합니다.") for item in state['presets']),
        TranslationGemmaFileData(id=LOCAL_GGUF, label='내 모델 파일 (.gguf)', size=0, installed=True,
                                 detail='이 PC에 있는 파일을 복사하지 않고 그대로 씁니다.')]


def _devices(state: dict) -> list[TranslationGemmaFileData]:
    runtimes = {item['backend']: item for item in state['runtimes']}
    files = [TranslationGemmaFileData(id=name, label=DEVICES[name], detail=DEVICE_DETAILS[name],
                                      size=runtimes[name]['size'], installed=runtimes[name]['installed'])
             for name in BACKENDS if name in runtimes]
    found = next((item for item in files if item['id'] == state['detected']), None)
    # 확인하기 전에는 받을 크기를 모른다. 받기를 누르면 장치를 확인한 뒤 함께 받는다.
    auto = TranslationGemmaFileData(id=AUTO_BACKEND, label=f"자동 · {found['label']}" if found else '자동',
                                    detail=found['detail'] if found else '이 PC에서 쓸 수 있는 장치를 확인하는 중…',
                                    size=found['size'] if found else 0, installed=bool(found and found['installed']))
    return [auto, *files]


def _task(task: GemmaTask) -> TranslationGemmaTaskData:
    percent, cancellable = None, task.action == 'install' and not task.cancellation.is_set()
    if task.cancellation.is_set():
        label = '취소하는 중…'
    elif task.action != 'install':
        label = '지우는 중…'
    elif task.phase in PHASES:
        label = PHASES[task.phase]
    elif task.total:
        percent = task.received * 100 // task.total
        label = f'내려받는 중… {percent}% ({size_label(task.received)} / {size_label(task.total)})'
    else:
        label = '받을 파일을 확인하는 중…'
    return TranslationGemmaTaskData(label=label, percent=percent, cancellable=cancellable)


def _notice(outcome: GemmaOutcome) -> TranslationGemmaNoticeData:
    if outcome.cancelled:
        return TranslationGemmaNoticeData(tone='info', message='내려받기를 취소했습니다. 받던 파일은 지웠습니다.')
    if outcome.error:
        return TranslationGemmaNoticeData(tone='error', message=outcome.error)
    return TranslationGemmaNoticeData(tone='success', message={
        'install': '다 받았습니다. 확인을 누르면 이 설정으로 번역합니다.',
        'remove-model': '모델을 지웠습니다.', 'remove-runtime': '실행 파일을 지웠습니다.'}[outcome.action])


def gemma_summary(controls: GemmaControls) -> TranslationGemmaSummaryData:
    """저장한 설정과 준비 상태. 설정 화면의 번역 카드가 쓴다."""
    state = controls.gemma.snapshot()
    model = next(item['label'] for item in _models(state) if item['id'] == state['model'])
    device = next(item['label'] for item in _devices(state) if item['id'] == state['device'])
    missing = controls.gemma.missing()
    if controls.task:
        text = _task(controls.task)['label']
    elif missing == 'model':
        text = ('고른 모델 파일을 쓸 수 없습니다. 선택 / 재시도에서 다시 고르세요.' if state['model'] == LOCAL_GGUF
                else '모델이 없습니다. 선택 / 재시도에서 내려받으세요.')
    elif missing:
        text = '실행 파일이 없습니다. 선택 / 재시도에서 내려받으세요.'
    else:
        text = '준비됨'
    return TranslationGemmaSummaryData(model=Path(state['path']).name if state['model'] == LOCAL_GGUF else model,
                                       device=device, state=text, ready=not missing)


def _number(text, kind):
    """숫자가 아니면 None이다. 범위와 안내 문구는 GemmaSettings.parse가 정한다."""
    try:
        return kind(text)
    except (TypeError, ValueError):
        return None


class GemmaForm:
    """번역 대화상자의 Gemma 로컬. 작업은 앱 수명의 GemmaControls가 돌리므로 창을 닫아도 이어진다."""

    def __init__(self, model):
        self.model, self.controls = model, model.owner.window.gemma
        self.picked, self.seen = '', None
        self.controls.detect()

    def draft(self) -> TranslationGemmaDraftData:
        return _draft(self.controls.gemma.snapshot())

    def data(self) -> TranslationGemmaData:
        state = self.controls.gemma.snapshot()
        task, outcome = self.controls.task, self.controls.outcome
        return TranslationGemmaData(
            models=_models(state), devices=_devices(state), context_sizes=[str(size) for size in state['context_sizes']],
            defaults=_draft({**state, **state['defaults']}), picked=self.picked,
            task=_task(task) if task else None, notice=_notice(outcome) if outcome else None)

    @staticmethod
    def parse(draft) -> dict:
        """입력을 GemmaTranslation.save의 인자로 바꾼다."""
        if not isinstance(draft, dict):
            raise ValueError('Gemma 로컬 설정을 입력하세요.')
        return dict(model=draft.get('model'), path=draft.get('path'), device=draft.get('device'),
                    batch_size=_number(draft.get('batch_size'), int),
                    context_size=_number(draft.get('context_size'), int),
                    temperature=_number(draft.get('temperature'), float))

    def act(self, command, draft):
        if command == 'cancel':
            self.controls.cancel()
            return
        if command == 'seen':
            self.seen = self.controls.outcome
            return
        if command == 'picked':
            self.picked = ''  # 화면이 입력에 옮겼다.
            return
        if command == 'pick':
            self.picked = ''
            self.model.owner.pick_model(self._picked)
            return
        if not isinstance(draft, dict):
            raise ValueError('Gemma 로컬 설정을 입력하세요.')
        state = self.controls.gemma.snapshot()
        model = next((item for item in _models(state) if item['id'] == draft.get('model')), None)
        device = next((item for item in _devices(state) if item['id'] == draft.get('device')), None)
        if model is None or device is None:
            raise ValueError('지원하지 않는 모델이나 장치입니다.')
        backend = state['detected'] if device['id'] == AUTO_BACKEND else device['id']
        if command == 'install':
            self._start(self.controls.install, model['id'], device['id'])
        elif command == 'remove-model' and model['id'] != LOCAL_GGUF:
            self.model.confirm(f"{model['label']} 모델({size_label(model['size'])})을 지울까요?\n이 모델로 번역하던 작업은 "
                               '멈추고, 다시 쓰려면 새로 내려받아야 합니다.',
                               lambda: self._start(self.controls.remove_model, model['id']),
                               title='모델 지우기', destructive=True)
        elif command == 'remove-runtime' and backend:
            self.model.confirm(f"{DEVICES[backend]}용 실행 파일을 지울까요?\n이 장치로 번역하던 작업은 멈추고, 다시 쓰려면 "
                               '새로 내려받아야 합니다.',
                               lambda: self._start(self.controls.remove_runtime, backend),
                               title='실행 파일 지우기', destructive=True)
        else:
            raise ValueError('지원하지 않는 Gemma 작업입니다.')

    @staticmethod
    def _start(start, *arguments):
        if not start(*arguments):
            raise ValueError('진행 중인 Gemma 작업이 끝난 뒤 다시 시도하세요.')

    def _picked(self, path):
        self.picked = path

    def close(self):
        """보인 결과를 지운다. 보지 못한 결과와 닫은 뒤에 끝나는 작업의 결과는 다음에 열 때 보인다."""
        if self.seen is not None and self.controls.outcome is self.seen:
            self.controls.forget_outcome()

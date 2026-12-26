import { useState } from 'react'
import type { TranslationApiCheckData, TranslationApiDraftData, TranslationApiSettingsData } from '@/bridge-types'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Notice, type NoticeTone } from '@/components/ui/notice'
import { Choice } from './dialog-parts'

const rows = (items: readonly { id: string; label: string }[]) => items.map(item => ({ id: item.id, title: item.label, detail: '', status: '', start: 0, end: null }))

/** 주소의 서버(scheme·host·port)와 이 PC의 서버인지. 안내를 고르는 데만 쓰고, 허용할지는 저장·확인할 때 코어가 정한다. */
function serverOf(address: string) {
  try {
    const url = new URL(address.trim())
    return { origin: url.origin, local: ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname) }
  } catch { return { origin: '', local: false } }
}

function keyHint(settings: TranslationApiSettingsData, server: ReturnType<typeof serverOf>) {
  const { key, key_error: error } = settings
  if (key && key.server === server.origin) return `비워 두면 저장한 키 ${key.masked}를 씁니다.`
  const local = server.local ? '로컬 서버는 키 없이 연결할 수 있습니다.' : ''
  if (error) return local || error
  if (key) return `${local} 저장한 키 ${key.masked}는 ${key.server}에만 씁니다. 새 키를 저장하면 그 키를 대신합니다.`.trim()
  return local || '키는 이 PC의 Windows 사용자 계정으로 암호화해 저장하고 백업에 넣지 않습니다.'
}

/**
 * 범용 API(OpenAI 호환) 입력. 읽는 순서대로 묶는다: 서버와 키, 연결 확인 → 모델 → 요청 조절.
 * 연결 확인 결과는 확인한 주소·키와 지금 입력이 같을 때만 보인다.
 */
export function ApiTranslationForm({ settings, check, draft, update, onCheck, onDeleteKey }: {
  settings: TranslationApiSettingsData; check: TranslationApiCheckData | null; draft: TranslationApiDraftData
  update: (patch: Partial<TranslationApiDraftData>) => void; onCheck: () => Promise<boolean>; onDeleteKey: () => void
}) {
  const inputs = JSON.stringify([draft.base_url, draft.api_key])
  const [checkedInputs, setCheckedInputs] = useState('')
  const shown = checkedInputs === inputs ? check : null
  const models = shown?.models ?? []
  function choosePreset(id: string) {
    const preset = settings.presets.find(item => item.id === id)!
    // 저장한 제공자로 돌아오면 저장한 값을 되살린다. 저장한 적 없는 직접 입력은 지금 주소에서 고쳐 쓴다.
    // 다른 서버로 옮기면 그 서버의 것이 아닌 모델과 입력 중인 키를 비운다.
    if (id === settings.preset) update({ preset: id, base_url: settings.base_url, model: settings.model, api_key: '' })
    else if (id === 'custom') update({ preset: id })
    else update({ preset: id, base_url: preset.base_url, model: '', api_key: '' })
  }
  async function runCheck() {
    if (await onCheck()) setCheckedInputs(inputs)
  }
  return <>
    <div className="space-y-2 border-t pt-3" role="group" aria-label="API 서버">
      <div className="grid grid-cols-2 gap-3">
        <Choice label="제공자" rows={rows(settings.presets)} value={draft.preset} onChange={choosePreset} />
        <label className="flex flex-col gap-2 text-body">Base URL<Input aria-label="Base URL" placeholder="https://" spellCheck={false} value={draft.base_url} title={draft.base_url} onChange={event => update({ base_url: event.target.value })} /></label>
        <label className="col-span-2 flex flex-col gap-2 text-body">API 키<Input type="password" aria-label="API 키" aria-describedby="api-key-hint" autoComplete="off" value={draft.api_key} onChange={event => update({ api_key: event.target.value })} /></label>
      </div>
      <p id="api-key-hint" className="wrap-anywhere text-label text-muted-foreground">{keyHint(settings, serverOf(draft.base_url))}</p>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" onClick={() => { if (!shown?.pending) void runCheck() }}>{shown?.pending ? '연결 확인 중…' : '연결 확인 · 모델 불러오기'}</Button>
        {(settings.key || settings.key_error) && <Button variant="destructive-outline" size="sm" onClick={onDeleteKey}>저장한 키 지우기</Button>}
      </div>
      {shown && !shown.pending && <Notice tone={shown.tone as NoticeTone} clamp={false}>{shown.message}</Notice>}
    </div>
    <div className="space-y-2 border-t pt-3" role="group" aria-label="API 모델과 요청">
      <div className="grid grid-cols-2 gap-3">
        <label className="flex flex-col gap-2 text-body">모델 ID<Input aria-label="모델 ID" spellCheck={false} value={draft.model} title={draft.model} onChange={event => update({ model: event.target.value })} /></label>
        {models.length > 0 && <Choice label="모델 목록" rows={rows([
          ...(models.includes(draft.model) ? [] : [{ id: draft.model, label: draft.model ? `${draft.model} (목록에 없음)` : '모델을 고르세요' }]),
          ...models.map(id => ({ id, label: id })),
        ])} value={draft.model} onChange={model => update({ model })} />}
        <label className="col-start-1 flex flex-col gap-2 text-body">요청 최소 간격(초)<Input type="number" min={0} step="any" aria-label="요청 최소 간격(초)" value={draft.request_interval} onChange={event => update({ request_interval: event.target.value })} /></label>
        <label className="flex flex-col gap-2 text-body">묶음 크기(줄)<Input type="number" min={1} step={1} aria-label="묶음 크기(줄)" value={draft.batch_size} onChange={event => update({ batch_size: event.target.value })} /></label>
      </div>
      <p className="text-label text-muted-foreground">분당 요청 수가 정해진 서버면 간격을 늘리고, 모델이 긴 응답을 자주 틀리면 묶음을 줄이세요.</p>
    </div>
  </>
}

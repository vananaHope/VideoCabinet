import { RotateCcw } from 'lucide-react'
import { useState } from 'react'
import type { DialogValues, TranslationApiCheckData, TranslationApiSettingsData, TranslationCliData, TranslationGemmaData, TranslationModelData, TranslationProviderData, TranslationSettingsData } from '@/bridge-types'
import { CliSetup } from '@/components/subscription-cli'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Notice } from '@/components/ui/notice'
import { ApiTranslationForm } from './ApiTranslationForm'
import { Choice } from './dialog-parts'
import { GemmaTranslationForm } from './GemmaTranslationForm'

const rows = (items: { id: string; label: string }[]) => items.map(item => ({ id: item.id, title: item.label, detail: '', status: '', start: 0, end: null }))
const modelEfforts = (provider: TranslationProviderData, value: unknown, item: TranslationModelData) =>
  typeof value === 'string' && provider.effort_suffixes.some(suffix => value.toLowerCase().endsWith(`-${suffix}`)) ? [] : item.efforts

export function TranslationForm({ data, api, apiCheck, clis, gemma, form, update, onCheckApi, onDeleteKey, onCli, onCliSeen, onGemma, busy }: {
  data: TranslationSettingsData; api: TranslationApiSettingsData | null; apiCheck: TranslationApiCheckData | null; clis: TranslationCliData[]; gemma: TranslationGemmaData | null
  form: Pick<DialogValues, 'choice' | 'selections' | 'api' | 'gemma'>
  update: (patch: Partial<DialogValues>) => void; onCheckApi: () => Promise<boolean>; onDeleteKey: () => void
  onCli: (cli: string, command: string, enabled?: boolean) => void; onCliSeen: (cli: string) => void; onGemma: (command: string) => void; busy: boolean
}) {
  const selected = data.providers.find(p => p.id === form.choice)!
  const draft = form.api
  const gemmaDraft = form.gemma
  const cli = clis.find(c => c.id === form.choice)
  return <div className="space-y-3" data-translation-form onKeyDown={event => {
    // 모델·주소 직접 입력의 Enter는 전체 대화상자를 저장하지 않는다.
    if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.stopPropagation()
  }}>
    {/* 단추는 대화상자 끝(취소·확인)을 빼고 모두 작은 윤곽선 단추다. 읽는 순서대로 묶는다: 방식과 전송 안내 → CLI 설치·로그인 → 모델·추론 강도(범용 API는 서버·키 → 모델, Gemma 로컬은 모델·장치와 받기 → 번역 조절). 대화상자가 스크롤되므로 안내는 접지 않는다. */}
    <fieldset disabled={busy} className="space-y-3">
      <div className="space-y-2">
        <Choice label="번역 방식" rows={rows(data.providers)} value={form.choice} onChange={choice => update({ choice })} />
        {selected.notice && <Notice tone="info" role="note" clamp={false}>{selected.notice}</Notice>}
      </div>
      {cli && <CliSetup key={`cli-${cli.id}`} cli={cli} onSeen={() => onCliSeen(cli.id)} onCommand={(command, enabled) => onCli(cli.id, command, enabled)} />}
      {form.selections.some(s => s.provider === form.choice)
        ? <CliModelForm key={form.choice} selected={selected} form={form} update={update} />
        : gemma && gemmaDraft && form.choice === 'gemma_local'
          ? <GemmaTranslationForm gemma={gemma} draft={gemmaDraft} update={patch => update({ gemma: { ...gemmaDraft, ...patch } })} onCommand={onGemma} />
        : api && draft && <ApiTranslationForm settings={api} check={apiCheck} draft={draft} update={patch => update({ api: { ...draft, ...patch } })} onCheck={onCheckApi} onDeleteKey={onDeleteKey} />}
    </fieldset>
  </div>
}

function CliModelForm({ selected, form, update }: {
  selected: TranslationProviderData; form: Pick<DialogValues, 'choice' | 'selections'>; update: (patch: Partial<DialogValues>) => void
}) {
  const [notice, setNotice] = useState('')
  const current = form.selections.find(s => s.provider === form.choice)!
  const currentModel = typeof current.model === 'string' ? current.model : ''
  const model = selected.models.find(m => m.id === currentModel) ?? selected.unknown_model
  const efforts = modelEfforts(selected, currentModel, model)
  function selectModel(value: string) {
    const next = selected.models.find(m => m.id === value) ?? selected.unknown_model
    const effort = modelEfforts(selected, value, next).includes(current.effort) ? current.effort : ''
    setNotice(effort !== current.effort ? '지원하지 않는 추론 강도를 기본으로 되돌렸습니다.' : '')
    update({ selections: form.selections.map(s => s.provider === form.choice ? { ...s, model: value, effort } : s) })
  }
  function editModel(value: string) {
    // 직접 입력 중에는 중간 접미사(예: gemini-low → gemini-low-latency)에서 고른 강도를 지우지 않고 저장 시 정리한다.
    setNotice('')
    update({ selections: form.selections.map(s => s.provider === form.choice ? { ...s, model: value } : s) })
  }
  return <div className="space-y-2 border-t pt-3">
    <div className="grid grid-cols-2 gap-3">
      <p className="col-start-1 row-start-1 self-center text-body-strong">모델</p>
      <Choice label="모델 목록" rows={rows([
        { id: '', label: '기본(CLI 기본값)' },
        ...selected.models,
        ...(!selected.models.some(m => m.id === currentModel) && currentModel ? [{ id: currentModel, label: currentModel }] : []),
      ])} value={currentModel} onChange={selectModel} />
      <label className="flex flex-col gap-2 text-body">모델 직접 입력<Input aria-label="모델 직접 입력" value={currentModel} title={currentModel} onChange={event => editModel(event.target.value)} /></label>
      {efforts.length > 0 && <Choice label="추론 강도" rows={rows([{ id: '', label: '기본(모델 기본값)' }, ...efforts.map(id => ({ id, label: id }))])}
        value={current.effort} onChange={effort => update({ selections: form.selections.map(s => s.provider === form.choice ? { ...s, effort } : s) })} />}
      {/* 기본값 버튼은 제공자와 관계없이 묶음 머리 행 오른쪽 끝에 보인다. Tab은 입력 칸 다음에 오도록 DOM에서는 맨 뒤에 둔다. */}
      <Button variant="outline" size="sm" className="col-start-2 row-start-1 self-center justify-self-end" onClick={() => { setNotice(''); update({ selections: form.selections.map(s => s.provider === form.choice ? { ...s, model: selected.default_model, effort: '' } : s) }) }}>
        <RotateCcw aria-hidden="true" />모델·강도 기본값</Button>
    </div>
    {efforts.includes(current.effort) && selected.expensive_efforts.includes(current.effort) && <Notice tone="warning" role="note" clamp={false}>{selected.effort_notice}</Notice>}
    {notice && <Notice tone="warning" clamp={false}>{notice}</Notice>}
  </div>
}

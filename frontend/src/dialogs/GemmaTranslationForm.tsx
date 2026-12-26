import { RotateCcw } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef } from 'react'
import type { TranslationGemmaData, TranslationGemmaDraftData } from '@/bridge-types'
import { StatusBadge } from '@/components/page-parts'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Notice, type NoticeTone } from '@/components/ui/notice'
import { Progress } from '@/components/ui/progress'
import { Choice } from './dialog-parts'

const rows = (items: readonly { id: string; label: string }[]) => items.map(item => ({ id: item.id, title: item.label, detail: '', status: '', start: 0, end: null }))
const sizeLabel = (size: number) => size >= 1e9 ? `${(size / 1e9).toFixed(1)} GB` : `${Math.round(size / 1e6)} MB`

/**
 * Gemma 로컬 입력. 읽는 순서대로 묶는다: 모델과 장치, 받기·지우기 → 번역 조절.
 * 받기와 지우기는 저장하지 않은 지금 입력을 따른다. 결과를 보이면 seen으로 알려 닫은 뒤 다시 보이지 않게 한다.
 */
export function GemmaTranslationForm({ gemma, draft, update, onCommand }: {
  gemma: TranslationGemmaData; draft: TranslationGemmaDraftData
  update: (patch: Partial<TranslationGemmaDraftData>) => void; onCommand: (command: string) => void
}) {
  const files = useRef<HTMLDivElement>(null)
  const focused = useRef<HTMLElement>(null)
  const model = gemma.models.find(item => item.id === draft.model) ?? gemma.models[0]
  const device = gemma.devices.find(item => item.id === draft.device) ?? gemma.devices[0]
  const local = model.id === 'file'
  const missing = [model, device].filter(item => !item.installed)
  const { task, notice, picked } = gemma
  useLayoutEffect(() => {
    // 받기를 누르면 그 단추가 취소로 바뀐다. 사라진 단추의 초점은 늘 있는 장치 칸으로 옮긴다. 취소로 옮기면 Enter를 이어 눌렀을 때 바로 취소된다.
    if (focused.current && !focused.current.isConnected && document.activeElement?.contains(files.current)) files.current?.querySelector<HTMLElement>('[role=combobox][aria-label="장치"]')?.focus()
  })
  useEffect(() => {
    if (!picked) return
    update({ model: 'file', path: picked })
    onCommand('picked') // 한 번만 쓴다. 남겨 두면 다른 방식에 다녀올 때 그 뒤에 고른 모델을 덮는다.
  }, [picked])
  const message = notice?.message
  useEffect(() => { if (message) onCommand('seen') }, [message])
  const size = missing.reduce((sum, item) => sum + item.size, 0)
  return <>
    <div ref={files} className="space-y-2 border-t pt-3" role="group" aria-label="Gemma 모델과 장치" data-gemma onFocus={event => { focused.current = event.target }}>
      <div className="grid grid-cols-2 gap-3">
        <Choice label="모델" rows={rows(gemma.models)} value={model.id} onChange={id => update({ model: id })} />
        <Choice label="장치" rows={rows(gemma.devices)} value={device.id} onChange={id => update({ device: id })} />
        <p className="text-label text-muted-foreground">{model.detail}</p>
        <p className="text-label text-muted-foreground">{device.detail}</p>
        {local && <div className="col-span-2 flex items-end gap-2">
          <label className="flex min-w-0 flex-1 flex-col gap-2 text-body">모델 파일 경로<Input aria-label="모델 파일 경로" spellCheck={false} value={draft.path} title={draft.path} onChange={event => update({ path: event.target.value })} /></label>
          <Button variant="outline" onClick={() => onCommand('pick')}>파일 고르기…</Button>
        </div>}
      </div>
      {task
        ? <div className="space-y-2">
            <div className="flex items-center gap-2">
              <div className="min-w-0 flex-1"><p className="text-body tabular-nums">{task.label}</p><p className="text-label text-muted-foreground">이 창을 닫아도 계속합니다.</p></div>
              {task.cancellable && <Button variant="outline" size="sm" onClick={() => onCommand('cancel')}>취소</Button>}
            </div>
            {task.percent !== null && <Progress value={task.percent} aria-label="Gemma 내려받기 진행률" />}
          </div>
        : <div className="flex flex-wrap items-center gap-2">
            {missing.length > 0
              ? <Button variant="outline" size="sm" onClick={() => onCommand('install')}>{missing.length === 2 ? '모델과 실행 파일' : missing[0] === model ? '모델' : '실행 파일'} 내려받기{size > 0 && ` (${sizeLabel(size)})`}</Button>
              : <StatusBadge variant="success">{local ? '실행 파일 준비됨' : '준비됨'}</StatusBadge>}
            {!local && model.installed && <Button variant="destructive-outline" size="sm" onClick={() => onCommand('remove-model')}>모델 지우기</Button>}
            {device.installed && <Button variant="destructive-outline" size="sm" onClick={() => onCommand('remove-runtime')}>실행 파일 지우기</Button>}
          </div>}
      {notice && <Notice tone={notice.tone as NoticeTone} clamp={false}>{notice.message}</Notice>}
    </div>
    <div className="space-y-2 border-t pt-3" role="group" aria-label="Gemma 번역 조절">
      <div className="grid grid-cols-3 gap-3">
        <p className="col-span-2 row-start-1 self-center text-body-strong">번역 조절</p>
        <label className="flex flex-col gap-2 text-body">묶음 크기(줄)<Input type="number" min={1} step={1} aria-label="묶음 크기(줄)" value={draft.batch_size} onChange={event => update({ batch_size: event.target.value })} /></label>
        <Choice label="문맥 크기(토큰)" rows={rows(gemma.context_sizes.map(id => ({ id, label: Number(id).toLocaleString('ko-KR') })))} value={draft.context_size} onChange={context_size => update({ context_size })} />
        <label className="flex flex-col gap-2 text-body">Temperature<Input type="number" min={0} max={2} step="any" aria-label="Temperature" value={draft.temperature} onChange={event => update({ temperature: event.target.value })} /></label>
        {/* 다른 방식의 기본값 단추와 같은 자리(머리 행 오른쪽 끝)에 두고, Tab은 입력 칸 다음에 온다. */}
        <Button variant="outline" size="sm" className="col-start-3 row-start-1 self-center justify-self-end"
          onClick={() => update({ batch_size: gemma.defaults.batch_size, context_size: gemma.defaults.context_size, temperature: gemma.defaults.temperature })}>
          <RotateCcw aria-hidden="true" />기본값 복원</Button>
      </div>
      <p className="text-label text-muted-foreground">줄을 빠뜨리면 묶음을 줄이세요. 문맥을 늘리면 메모리를 더 쓰고, Temperature를 낮추면 표현이 덜 바뀝니다.</p>
    </div>
  </>
}

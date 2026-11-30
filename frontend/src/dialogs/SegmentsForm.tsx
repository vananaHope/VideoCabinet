import type { DialogData, DialogValues, SegmentRowData, SegmentValuesData } from '@/bridge-types'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group'

type SegmentValues = Pick<DialogValues, 'segments' | 'series' | 'auto_skip'>

/** 오프닝·엔딩 구간 표시 창: 종류마다 시작·끝(초)을 입력하거나 '지금' 단추로 지금 재생 위치를 찍는다. 둘 다 비우면 건너뛰지 않는다.
 *  시리즈에 속한 화(data.series_label)는 적용 범위(이 화만 / 시리즈 전체)를 고르고, 이 화만일 때 종류마다
 *  "이 화에는 없음"과 "시리즈 따르기로 되돌리기"를 쓴다. 칸을 고치면 그 종류는 시리즈를 따르지 않는다.
 *  맨 아래 자동 건너뛰기는 시리즈에 속한 화면 시리즈 설정, 밖이면 영상 설정이다(이름에 범위가 들어 있다). */
export function SegmentsForm({ data, values, update }: {
  data: DialogData; values: SegmentValues; update: (patch: Partial<SegmentValues>) => void
}) {
  const now = data.position.toFixed(3)
  const inSeries = !!data.series_label
  const wholeSeries = inSeries && values.series
  const change = (kind: string, patch: Partial<SegmentValuesData>) =>
    update({ segments: values.segments.map(entry => entry.kind === kind ? { ...entry, ...patch } : entry) })
  return <div className="space-y-4">
    {inSeries && <div className="space-y-1">
      <RadioGroup aria-label="적용 범위" value={values.series ? 'series' : 'video'}
        onValueChange={scope => update({ series: scope === 'series' })}>
        <label className="flex items-center gap-2 text-body"><RadioGroupItem value="video" />이 화만</label>
        <label className="flex min-w-0 items-center gap-2 text-body"><RadioGroupItem value="series" />
          <span className="min-w-0 break-words">{data.series_label}</span></label>
      </RadioGroup>
      {wholeSeries && data.series_note && <p className="break-words text-label text-muted-foreground">{data.series_note}</p>}
    </div>}
    {data.segments.map(row => {
      const entry = values.segments.find(value => value.kind === row.kind) ?? { kind: row.kind, start: '', end: '', follow: false }
      const edit = (patch: Partial<SegmentValuesData>) => change(row.kind, { ...patch, follow: false })
      return <div key={row.kind} role="group" aria-label={row.label} className="min-w-0 space-y-2" data-segment={row.kind}>
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
          <p className="flex min-w-0 flex-wrap items-baseline gap-x-2 text-body-strong">
            {row.label}{row.origin && <span className="text-label font-normal text-muted-foreground">{row.origin}</span>}
          </p>
          <SegmentActions row={row} entry={entry} wholeSeries={wholeSeries} edit={edit}
            follow={() => change(row.kind, { start: row.series_start, end: row.series_end, follow: true })} />
        </div>
        <div className="grid grid-cols-2 gap-3">
          {(['start', 'end'] as const).map(field => <SegmentTime key={field} label={`${row.label} ${field === 'start' ? '시작' : '끝'}(초)`}
            caption={field === 'start' ? '시작(초)' : '끝(초)'} value={entry[field]} maximum={data.maximum}
            onChange={value => { if (value !== entry[field]) edit({ [field]: value }) }} onNow={() => edit({ [field]: now })} />)}
        </div>
      </div>
    })}
    {data.auto_skip_label && <div className="space-y-1">
      <label className="flex min-w-0 items-start gap-2 text-body"><Checkbox className="mt-0.5" checked={values.auto_skip}
        onCheckedChange={checked => update({ auto_skip: checked === true })} />
        <span className="min-w-0 break-words">{data.auto_skip_label}</span></label>
      {data.auto_skip_note && <p className="break-words pl-6 text-label text-muted-foreground">{data.auto_skip_note}</p>}
    </div>}
  </div>
}

/** 따를 구간(시리즈 구간·챕터 구간)이 있는 종류는 이 화만 고칠 때 "이 화에는 없음"과 되돌리기(row.follow_label)를,
 *  아니면(시리즈 전체로 저장할 때 포함) 비우기를 쓴다. */
function SegmentActions({ row, entry, wholeSeries, edit, follow }: {
  row: SegmentRowData; entry: SegmentValuesData; wholeSeries: boolean
  edit: (patch: Partial<SegmentValuesData>) => void; follow: () => void
}) {
  const empty = !entry.start && !entry.end
  if (!row.follow_label || wholeSeries) {
    return <Button variant="ghost" size="xs" disabled={empty} onClick={() => edit({ start: '', end: '' })}>{row.label} 비우기</Button>
  }
  return <div className="flex flex-wrap gap-1">
    <Button variant="ghost" size="xs" disabled={empty && !entry.follow} onClick={() => edit({ start: '', end: '' })}>이 화에는 없음</Button>
    <Button variant="ghost" size="xs" disabled={entry.follow} aria-label={`${row.label} ${row.follow_label}`}
      onClick={follow}>{row.follow_label}</Button>
  </div>
}

function SegmentTime({ label, caption, value, maximum, onChange, onNow }: {
  label: string; caption: string; value: string; maximum: number; onChange: (value: string) => void; onNow: () => void
}) {
  return <div className="flex min-w-0 items-end gap-2">
    <label className="min-w-0 flex-1 space-y-2 text-body">{caption}
      <Input type="number" min={0} max={maximum} step={0.001} aria-label={label} value={value}
        onChange={event => onChange(event.target.value)}
        onBlur={() => { if (value !== '' && Number.isFinite(Number(value))) onChange(Number(Number(value).toFixed(3)).toString()) }} />
    </label>
    <Button variant="outline" aria-label={`${label}을 지금 위치로`} onClick={onNow}>지금</Button>
  </div>
}

import { X } from 'lucide-react'
import { useEffect, useRef } from 'react'
import type { DialogData, DialogValues, SuggestedVideoData } from '@/bridge-types'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { EmptyState, StatusBadge } from '@/components/page-parts'
import { cardVariants, duration, Thumbnail } from '@/components/video-card'

type ChosenValues = Pick<DialogValues, 'members'>

/** 고른 영상 가운데 지금 목록에 있는 것. 붙이거나 거절해서 빠졌거나 다시 찾은 결과에 없는 영상은 세지 않는다. */
export function chosenSuggestions(data: DialogData, values: ChosenValues) {
  const shown = new Set(data.suggestions?.videos.map(video => video.id))
  return values.members.filter(id => shown.has(id))
}

/**
 * 비슷한 영상 제안: 한 줄에 네 장인 후보 카드. 처음에는 모두 꺼진 채이고, 카드 어디를 눌러도 켜고 끈다(키보드는 카드마다 체크박스에 Tab·Space).
 * 카드의 ×는 그 영상을 이 태그의 제안에서 영구히 뺀다(제안 거절).
 */
export function SuggestionsForm({ data, values, update, onDismiss, onFolderOnly }: { data: DialogData; values: ChosenValues; update: (patch: Partial<ChosenValues>) => void; onDismiss: (id: string) => Promise<boolean>; onFolderOnly: (on: boolean) => void }) {
  const suggestions = data.suggestions
  const list = useRef<HTMLUListElement>(null)
  const dismissed = useRef<{ id: string; next?: string } | null>(null)
  // 거절한 카드와 함께 초점이 사라지지 않게 다음 카드로 옮긴다. ×가 아니라 체크박스로 옮겨 Enter를 누르고 있어도 잇달아 거절되지 않는다.
  useEffect(() => {
    const last = dismissed.current
    if (!last || suggestions?.videos.some(video => video.id === last.id)) return
    dismissed.current = null
    list.current?.querySelector<HTMLElement>(`[data-suggestion="${last.next}"] [role="checkbox"]`)?.focus()
  }, [suggestions?.videos])
  if (!suggestions) return null
  const { videos, pending, progress } = suggestions
  const chosen = chosenSuggestions(data, values)
  const toggle = (id: string, on: boolean) => update({ members: on ? [...values.members.filter(member => member !== id), id] : values.members.filter(member => member !== id) })
  async function dismiss(id: string) {
    const index = videos.findIndex(video => video.id === id)
    dismissed.current = { id, next: (videos[index + 1] ?? videos[index - 1])?.id }
    if (!await onDismiss(id)) dismissed.current = null
  }
  return <>
    <div className="flex h-line-body shrink-0 items-center gap-3">
      {videos.length > 0 && <p className="shrink-0 text-body-strong tabular-nums">후보 {videos.length}편 · {chosen.length}편 고름</p>}
      {suggestions.rule_note && <p className="min-w-0 truncate text-label text-muted-foreground" title={suggestions.rule_note}>{suggestions.rule_note}</p>}
      <span role="status" aria-live="polite" className="ml-auto shrink-0 text-label text-muted-foreground tabular-nums">{pending && videos.length ? progress : ''}</span>
      {/* 라이브러리에서 폴더를 골랐을 때만 있다. 후보가 없어도 남아 있어 전체로 되돌릴 수 있다. */}
      {suggestions.folder && <label className="flex min-w-0 shrink-0 cursor-pointer items-center gap-2 text-body" title={`${suggestions.folder} (하위 폴더 포함)`}>
        <Checkbox checked={suggestions.folder_only} onCheckedChange={checked => onFolderOnly(checked === true)} aria-label="현재 폴더만" />현재 폴더만
        <span className="max-w-40 truncate text-label text-muted-foreground">{suggestions.folder}</span>
      </label>}
    </div>
    {videos.length ? <div data-suggestions className="-m-1 min-h-60 overflow-y-auto p-1">
      <ul ref={list} aria-label="비슷한 영상" className="grid grid-cols-4 gap-3">
        {videos.map(video => <li key={video.id} className="relative min-w-0">
          <SuggestionCard video={video} chosen={chosen.includes(video.id)} onChange={on => toggle(video.id, on)} />
          {/* 거절하면 다음 카드가 포인터 아래로 밀려온다. 두 번 누름의 뒤쪽 누름이 그 카드까지 거절하지 않게 첫 누름만 받는다. */}
          <Button variant="secondary" size="icon-xs" className="absolute top-1.5 right-1.5" aria-label={`${video.title} 제안 거절`} title="제안 거절 · 이 태그의 제안에 다시 나오지 않습니다"
            onClick={event => { if (event.detail < 2) void dismiss(video.id) }}><X aria-hidden="true" /></Button>
        </li>)}
      </ul>
    </div>
      : pending ? <div role="status" aria-live="polite" className="flex min-h-60 items-center justify-center rounded-xl border border-dashed text-body text-muted-foreground tabular-nums">{progress}</div>
        : suggestions.empty ? <div className="flex min-h-60 flex-col *:flex-1"><EmptyState title="제안할 영상이 없습니다" description={suggestions.empty} /></div> : null}
  </>
}

function SuggestionCard({ video, chosen, onChange }: { video: SuggestedVideoData; chosen: boolean; onChange: (on: boolean) => void }) {
  return <label data-suggestion={video.id} className={cardVariants({ variant: chosen ? 'selected' : 'default', class: 'cursor-pointer' })} title={video.title}>
    <Thumbnail video={video} />
    <span className="flex min-w-0 flex-col gap-1 p-2">
      <span className="flex min-w-0 items-center gap-2">
        <Checkbox checked={chosen} onCheckedChange={checked => onChange(checked === true)} aria-label={video.title} />
        <span className="min-w-0 truncate text-body-strong">{video.title}</span>
      </span>
      <span className="flex h-badge min-w-0 items-center gap-2">
        <span className="text-label text-muted-foreground tabular-nums">{duration(video.duration)}</span>
        {video.missing && <StatusBadge variant="destructive">파일 없음</StatusBadge>}
      </span>
    </span>
  </label>
}

import type { DialogData, DialogValues, SuggestedVideoData } from '@/bridge-types'
import { Checkbox } from '@/components/ui/checkbox'
import { EmptyState, StatusBadge } from '@/components/page-parts'
import { cardVariants, duration, Thumbnail } from '@/components/video-card'

type ChosenValues = Pick<DialogValues, 'members'>

/** 고른 영상 가운데 지금 목록에 있는 것. 붙여서 빠졌거나 다시 찾은 결과에 없는 영상은 세지 않는다. */
export function chosenSuggestions(data: DialogData, values: ChosenValues) {
  const shown = new Set(data.suggestions?.videos.map(video => video.id))
  return values.members.filter(id => shown.has(id))
}

/**
 * 비슷한 영상 제안: 한 줄에 네 장인 후보 카드. 처음에는 모두 꺼진 채이고, 카드 어디를 눌러도 켜고 끈다(키보드는 카드마다 체크박스에 Tab·Space).
 * 후보가 넘치면 카드 격자만 스크롤해 아래 단추 줄은 늘 보인다. 다시 찾는 동안 남은 카드와 고른 값은 그대로 두고 머리 줄에 진행만 보인다.
 */
export function SuggestionsForm({ data, values, update }: { data: DialogData; values: ChosenValues; update: (patch: Partial<ChosenValues>) => void }) {
  const suggestions = data.suggestions
  if (!suggestions) return null
  const { videos, pending, progress } = suggestions
  const chosen = chosenSuggestions(data, values)
  const toggle = (id: string, on: boolean) => update({ members: on ? [...values.members.filter(member => member !== id), id] : values.members.filter(member => member !== id) })
  return <>
    <div className="flex h-line-body shrink-0 items-center gap-3">
      {videos.length > 0 && <p className="shrink-0 text-body-strong tabular-nums">후보 {videos.length}편 · {chosen.length}편 고름</p>}
      {suggestions.rule_note && <p className="min-w-0 truncate text-label text-muted-foreground" title={suggestions.rule_note}>{suggestions.rule_note}</p>}
      <span role="status" aria-live="polite" className="ml-auto shrink-0 text-label text-muted-foreground tabular-nums">{pending && videos.length ? progress : ''}</span>
    </div>
    {videos.length ? <div data-suggestions className="-m-1 min-h-60 overflow-y-auto p-1">
      <ul aria-label="비슷한 영상" className="grid grid-cols-4 gap-3">
        {videos.map(video => <li key={video.id} className="min-w-0"><SuggestionCard video={video} chosen={chosen.includes(video.id)} onChange={on => toggle(video.id, on)} /></li>)}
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

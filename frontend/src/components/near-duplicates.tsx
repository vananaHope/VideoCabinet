import { createContext, memo, startTransition, useContext, useEffect, useId, useLayoutEffect, useRef, useState } from "react"
import { ChevronDown, ChevronUp } from "lucide-react"
import { request } from "@/bridge"
import type { DismissalData, FoldersBridge, NearDuplicateDismissalRequest, NearDuplicateGroupData, NearDuplicateSearchData, NearDuplicateVideoData } from "@/bridge-types"
import { CodecText, factsOf, keepUnchanged, recordsOf, sizeOf, totalSize, type Codecs } from "@/components/duplicate-parts"
import { NearCleanupDialog, type NearCleanupTarget } from "@/components/near-cleanup"
import { EmptyState, StatusBadge } from "@/components/page-parts"
import { Button } from "@/components/ui/button"
import { listFrame, listRow } from "@/components/ui/list"
import { PendingStatus } from "@/components/ui/pending-status"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import { Placeholder, Skeleton } from "@/components/ui/skeleton"
import { Thumbnail } from "@/components/video-card"
import { formatDateTime } from "@/lib/dates"
import { useGenerationGuard } from "@/lib/generation"

export const nearDuplicatesId = "near-duplicates"

const idsOf = (group: NearDuplicateGroupData) => group.videos.map(video => video.videoId).sort((a, b) => a - b)
const keyOf = (group: NearDuplicateGroupData) => idsOf(group).join(",")

type VideoProps = { video: NearDuplicateVideoData; chosen: boolean; suggested: boolean; open: boolean; codecs?: Codecs; onApart?: () => void }

function Video({ video, chosen, suggested, open, codecs, onApart }: VideoProps) {
  const id = useId()
  const facts = factsOf(video)
  return <div className="flex min-w-0 items-start gap-3 px-2 py-1" data-near-duplicate-video={video.videoId}>
    <RadioGroupItem id={id} value={String(video.videoId)} className="mt-0.5" aria-describedby={`${id}-facts`} />
    <span className="w-24 shrink-0 overflow-hidden rounded-md"><Thumbnail video={video} /></span>
    <div className="min-w-0 flex-1 space-y-0.5">
      <div className="flex min-w-0 items-start gap-2">
        <label htmlFor={id} className="min-w-0 flex-1 text-body-strong wrap-anywhere">{video.title}</label>
        {chosen ? <StatusBadge variant="outline">{suggested ? "추천 원본" : "고른 원본"}</StatusBadge> : suggested && <StatusBadge variant="muted">추천</StatusBadge>}
      </div>
      <div id={`${id}-facts`} className="space-y-0.5 text-label text-muted-foreground tabular-nums">
        <div className="grid grid-cols-5 gap-x-3"><span>{facts.resolution}</span><span>{sizeOf(video.size)}</span><span>{facts.bitrate}</span><span>{facts.format}</span><span>{facts.length}</span></div>
        <p>{recordsOf(video)}</p>
      </div>
      <ul aria-label="위치" className="space-y-0.5 text-label text-muted-foreground">{video.locations.map(location => <li key={location.path} className="flex min-w-0 flex-wrap gap-x-3">
        <span className="min-w-0 wrap-anywhere">{location.path}</span>{open && <CodecText codec={codecs?.[location.path]} />}
      </li>)}</ul>
    </div>
    {onApart && <Button variant="ghost" size="xs" aria-label={`이 영상만 다름(무시): ${video.title}`} onClick={onApart}>이 영상만 다름(무시)</Button>}
  </div>
}

/** 검사 중 잠금은 그룹 전체가 아니라 까닭과 단추만 다시 그린다. */
const LockReason = createContext("")

function GroupSummary({ id, children }: { id: string; children: string }) {
  return <p id={id} className="min-w-0 flex-1 truncate text-label text-muted-foreground tabular-nums">{useContext(LockReason) || children}</p>
}

function CleanButton({ title, reasonId, onClean }: { title?: string; reasonId: string; onClean: () => void }) {
  const locked = !!useContext(LockReason)
  return <Button variant="destructive-outline" size="sm" aria-label={`원본만 남기기: ${title}`} aria-disabled={locked || undefined} aria-describedby={reasonId} onClick={() => { if (!locked) onClean() }}>원본만 남기기…</Button>
}

type GroupProps = {
  group: NearDuplicateGroupData
  original: number
  open: boolean
  codecs?: Codecs
  onToggle: (key: string) => void
  onClean: (target: NearCleanupTarget) => void
  onChoose: (key: string, original: number) => void
  onDismiss: (request: NearDuplicateDismissalRequest) => void
}

const Group = memo(function Group({ group, original, open, codecs, onToggle, onClean, onChoose, onDismiss }: GroupProps) {
  const id = useId()
  const videoIds = idsOf(group)
  const key = keyOf(group)
  const others = group.videos.filter(video => video.videoId !== original)
  const title = group.videos.find(video => video.videoId === original)?.title
  const Chevron = open ? ChevronUp : ChevronDown
  return <li className="deferred-item space-y-1 rounded-lg border p-1" data-near-duplicate-group={key}>
    <div className="flex min-w-0 items-center gap-2 px-2 pt-1">
      <GroupSummary id={id}>{`영상 ${group.videos.length}편 · 원본을 뺀 용량 ${totalSize(others.flatMap(video => video.locations))}`}</GroupSummary>
      <Button variant="ghost" size="sm" aria-expanded={open} aria-label={`코덱 비교: ${title}`} onClick={() => onToggle(key)}>코덱 비교<Chevron aria-hidden="true" /></Button>
      <Button variant="outline" size="sm" aria-label={`다른 영상임(무시): ${title}`} onClick={() => onDismiss({ videoIds, apart: null })}>다른 영상임(무시)</Button>
      <CleanButton title={title} reasonId={id} onClean={() => onClean({ videos: group.videos, keep: original })} />
    </div>
    <RadioGroup aria-label="원본" value={String(original)} onValueChange={value => onChoose(key, Number(value))}>
      {group.videos.map(video => <Video key={video.videoId} video={video} chosen={video.videoId === original} suggested={video.videoId === group.suggested} open={open} codecs={codecs}
        onApart={group.videos.length > 2 ? () => onDismiss({ videoIds, apart: video.videoId }) : undefined} />)}
    </RadioGroup>
  </li>
})

function Dismissals({ dismissals, onRestore }: { dismissals: DismissalData[]; onRestore: (dismissedAt: string) => void }) {
  return <section aria-label="무시한 유사 영상" className="space-y-2 pt-2">
    <h3 className="text-body-strong">무시한 유사 영상 {dismissals.length}</h3>
    <ul className={listFrame()}>{dismissals.map(dismissal => <li key={dismissal.dismissedAt} className={listRow()} data-dismissal={dismissal.dismissedAt}>
      <div className="min-w-0 flex-1 py-1">
        <ul>{dismissal.videos.map(video => <li key={video.id} className="flex min-w-0 gap-2"><span className="min-w-0 wrap-anywhere">{video.title}</span>
          {(video.excluded || video.missing) && <span className="shrink-0 text-label text-muted-foreground">{video.excluded ? "제외" : "파일 없음"}</span>}</li>)}</ul>
        <p className="text-label text-muted-foreground tabular-nums">{formatDateTime(dismissal.dismissedAt)}</p>
      </div>
      <Button variant="outline" size="sm" aria-label={`무시 해제: ${dismissal.videos.map(video => video.title).join(", ")}`} onClick={() => onRestore(dismissal.dismissedAt)}>무시 해제</Button>
    </li>)}</ul>
  </section>
}

type FocusSpot = { videos: string[]; group: number; dismissal: number }

function rememberFocus(root: HTMLElement): FocusSpot {
  const at = (selector: string) => [...root.querySelectorAll(selector)].findIndex(item => item.contains(document.activeElement))
  const group = at("[data-near-duplicate-group]")
  return { group, dismissal: at("[data-dismissal]"), videos: root.querySelectorAll<HTMLElement>("[data-near-duplicate-group]")[group]?.dataset.nearDuplicateGroup?.split(",") ?? [] }
}

function focusTarget(root: HTMLElement, focusSpot: FocusSpot): HTMLElement | undefined {
  const groups = [...root.querySelectorAll<HTMLElement>("[data-near-duplicate-group]")]
  const dismissals = [...root.querySelectorAll<HTMLElement>("[data-dismissal]")]
  const same = groups.find(group => group.dataset.nearDuplicateGroup?.split(",").some(id => focusSpot.videos.includes(id)))
  const item = focusSpot.dismissal >= 0 ? dismissals[Math.min(focusSpot.dismissal, dismissals.length - 1)] ?? groups[0]
    : same ?? groups[Math.min(Math.max(focusSpot.group, 0), groups.length - 1)] ?? dismissals[0]
  return item?.querySelector<HTMLElement>("button:not([role=radio])") ?? undefined
}

type Props = {
  bridge: FoldersBridge
  libraryChange: number
  lockReason: string
  expanded: string | null
  codecs: Codecs
  onToggle: (key: string) => void
  onError: (error: string) => void
}

export function NearDuplicates({ bridge, libraryChange, lockReason, expanded, codecs, onToggle, onError }: Props) {
  const [search, setSearch] = useState<NearDuplicateSearchData | null>(null)
  const [searching, setSearching] = useState(true)
  const [choices, setChoices] = useState<Record<string, number>>({})
  const [confirming, setConfirming] = useState<NearCleanupTarget | null>(null)
  const fresh = useGenerationGuard()
  const root = useRef<HTMLDivElement>(null)
  const focusSpot = useRef<FocusSpot | null>(null)

  useEffect(() => {
    const receive = (json: string) => {
      const next: NearDuplicateSearchData = JSON.parse(json)
      if (!fresh(next)) return
      focusSpot.current = root.current?.contains(document.activeElement) ? rememberFocus(root.current) : null
      const keys = new Set(next.found?.groups.map(keyOf))
      startTransition(() => {
        setChoices(known => Object.fromEntries(Object.entries(known).filter(([key]) => keys.has(key))))
        setSearch(previous => ({ ...next, found: next.found && { ...next.found, groups: keepUnchanged(previous?.found?.groups, next.found.groups, keyOf) } }))
      })
    }
    bridge.foldersNearDuplicatesFound.connect(receive)
    bridge.foldersNearDuplicatesSearching.connect(setSearching)
    return () => {
      bridge.foldersNearDuplicatesSearching.disconnect(setSearching)
      bridge.foldersNearDuplicatesFound.disconnect(receive)
      void request(reply => bridge.stopNearDuplicates(reply))
    }
  }, [bridge, fresh])

  const [actions] = useState(() => {
    const ask = (send: (reply: (json: string) => void) => void) => request(send).catch(error => onError(String(error)))
    return {
      find: (libraryChange: number) => ask(reply => bridge.findNearDuplicates(libraryChange, reply)),
      choose: (key: string, original: number) => setChoices(known => ({ ...known, [key]: original })),
      dismiss: (dismissal: NearDuplicateDismissalRequest) => { void ask(reply => bridge.dismissNearDuplicates(JSON.stringify(dismissal), reply)) },
      restore: (dismissedAt: string) => { void ask(reply => bridge.restoreNearDuplicates(dismissedAt, reply)) },
    }
  })
  useEffect(() => { void actions.find(libraryChange) }, [actions, libraryChange])

  const found = search?.found
  const open = found?.groups.find(group => keyOf(group) === expanded)
  const openFiles = open && JSON.stringify(open.videos.map(video => [video.videoId, video.locations]))
  const openIds = open && JSON.stringify(idsOf(open))
  useEffect(() => {
    if (!openIds) return
    request(reply => bridge.expandNearDuplicate(openIds, reply)).catch(error => onError(String(error)))
    return () => { void request(reply => bridge.collapseDuplicate(reply)) }
  }, [bridge, openIds, openFiles, onError])

  useLayoutEffect(() => {
    const before = focusSpot.current
    focusSpot.current = null
    if (!before || !root.current || document.activeElement !== document.body) return
    ;(focusTarget(root.current, before) ?? document.getElementById(nearDuplicatesId))?.focus()
  }, [search])

  if (!search) return <Placeholder label="유사 영상을 찾는 중" layout="stack"><PendingStatus pending label="유사 영상을 찾는 중…" /><Skeleton shape="block" className="h-24" /></Placeholder>
  return <div ref={root} className="space-y-2">
    {!found ? <EmptyState title="유사 영상을 찾지 못했습니다" description={search.error} action={<Button variant="outline" aria-disabled={searching || undefined} onClick={() => { if (!searching) void actions.find(libraryChange) }}>다시 시도</Button>} />
    : <>
      <p className="text-label text-muted-foreground tabular-nums">장면 색인 완료된 {found.compared}편 기준{found.unindexed > 0 && ` (미색인 ${found.unindexed}편은 색인 후 유사 중복 비교에 포함)`}</p>
      <LockReason value={lockReason}>{found.groups.length ? <ul className="flex flex-col gap-2">{found.groups.map(group => { const key = keyOf(group); return <Group key={key} group={group} original={choices[key] ?? group.suggested} open={key === expanded}
          codecs={key === expanded ? codecs : undefined} onToggle={onToggle} onClean={setConfirming} onChoose={actions.choose} onDismiss={actions.dismiss} /> })}</ul>
        : found.compared ? <EmptyState title="유사 중복 후보가 없습니다" description="장면 색인을 마친 영상 가운데 화면과 길이가 거의 같은 영상이 있으면 여기에 표시합니다." />
        : <EmptyState title="장면 색인을 마친 영상이 없습니다" description="라이브러리에서 영상의 장면 색인을 만들면 화질이나 포맷만 다른 영상을 찾아 여기에 표시합니다." />}</LockReason>
      {found.dismissals.length > 0 && <Dismissals dismissals={found.dismissals} onRestore={actions.restore} />}
    </>}
    <PendingStatus pending={searching} label="유사 영상을 다시 찾는 중…" />
    <NearCleanupDialog bridge={bridge} target={confirming} outdated={confirming !== null && !found?.groups.some(group => group.videos === confirming.videos)}
      libraryChange={libraryChange} onClose={() => setConfirming(null)} onError={onError} />
  </div>
}

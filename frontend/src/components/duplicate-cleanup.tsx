import { memo, useEffect, useId, useLayoutEffect, useRef, useState } from "react"
import { cva } from "class-variance-authority"
import { ChevronDown, ChevronUp } from "lucide-react"
import { request } from "@/bridge"
import type { DuplicateCleanupRequest, DuplicateCodecData, DuplicateGroupData, DuplicateLocationData, DuplicatesData, FoldersBridge } from "@/bridge-types"
import { ConfirmDialog, EmptyState, StatusBadge } from "@/components/page-parts"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { InlineNotice, Notice } from "@/components/ui/notice"
import { PendingStatus } from "@/components/ui/pending-status"
import { selectableItem } from "@/components/ui/selectable-item"
import { Placeholder, Skeleton } from "@/components/ui/skeleton"
import { duration, Thumbnail } from "@/components/video-card"
import { bitRate, fileSize } from "@/lib/file-size"
import { useGenerationGuard } from "@/lib/generation"

type Codecs = Record<string, DuplicateCodecData>
type Choice = { places: string; keep: string[] }

const header = cva(["flex w-full min-w-0 items-center gap-3 rounded-md p-2 text-left", selectableItem({ selected: false, inner: "muted" })])
const pathList = cva("overflow-y-auto rounded-md border p-2 text-label wrap-anywhere", { variants: { size: { default: "max-h-32", short: "max-h-20" } }, defaultVariants: { size: "default" } })

const placesOf = (group: DuplicateGroupData) => JSON.stringify(group.locations.map(location => location.path))
const name = (path: string) => path.split(/[\\/]/).pop() ?? path

function keepOf(group: DuplicateGroupData, choice: Choice | undefined) {
  return choice?.places === placesOf(group) ? choice.keep : [group.keep]
}

function reclaimable(locations: DuplicateLocationData[]) {
  const known = locations.filter(location => location.size !== null)
  if (!known.length) return locations.length ? "용량 모름" : "0 B"
  const total = fileSize(known.reduce((sum, location) => sum + (location.size ?? 0), 0))
  return known.length < locations.length ? `${total} 이상` : total
}

function reuse(previous: DuplicateGroupData[] | null, next: DuplicateGroupData[]) {
  const known = new Map(previous?.map(group => [group.videoId, group]))
  return next.map(group => {
    const old = known.get(group.videoId)
    return old && JSON.stringify(old) === JSON.stringify(group) ? old : group
  })
}

function CodecText({ codec }: { codec?: DuplicateCodecData }) {
  if (!codec) return <PendingStatus pending label="코덱 읽는 중…" />
  if (codec.state === "missing") return <InlineNotice tone="error" text="파일 없음" />
  if (codec.state === "failed") return <InlineNotice tone="warning" text={`코덱을 읽지 못함: ${codec.message}`} />
  return <span>{codec.video} · {codec.audio || "소리 없음"}</span>
}

function LocationChoice({ location, kept, last, codec, onKeep }: { location: DuplicateLocationData; kept: boolean; last: boolean; codec?: DuplicateCodecData; onKeep: (keep: boolean) => void }) {
  const id = useId()
  return <li className="flex min-w-0 items-start gap-3 rounded-md px-2 py-1.5" data-duplicate-location={location.path}>
    <Checkbox id={id} className="mt-0.5" checked={kept} aria-disabled={last || undefined} aria-describedby={`${id}-facts${last ? ` ${id}-last` : ""}`} onCheckedChange={checked => { if (!last) onKeep(checked === true) }} />
    <div className="min-w-0 flex-1 space-y-0.5">
      <label htmlFor={id} className="block text-body wrap-anywhere">{location.path}</label>
      <div id={`${id}-facts`} className="flex min-w-0 flex-wrap items-center gap-x-3 text-label text-muted-foreground tabular-nums">
        <span>{location.size === null ? "용량 모름" : fileSize(location.size)}</span>
        <CodecText codec={codec} />
        {location.subtitlesIfKept.length > 0 && <span>외부 자막 {location.subtitlesIfKept.length}개</span>}
      </div>
      {last && <p id={`${id}-last`} className="text-label text-muted-foreground">남길 위치가 하나는 있어야 해서 해제할 수 없습니다. 바꾸려면 다른 위치를 먼저 고르세요.</p>}
    </div>
    <StatusBadge variant={kept ? "outline" : "muted"}>{kept ? "남김" : "휴지통으로"}</StatusBadge>
  </li>
}

type GroupProps = {
  group: DuplicateGroupData
  choice?: Choice
  open: boolean
  codecs?: Codecs
  lockReason: string
  onToggle: (id: number) => void
  onChoose: (id: number, choice: Choice) => void
  onClean: (group: DuplicateGroupData, keep: string[]) => void
}

const Group = memo(function Group({ group, choice, open, codecs, lockReason, onToggle, onChoose, onClean }: GroupProps) {
  const id = useId()
  const keep = keepOf(group, choice)
  const discard = group.locations.filter(location => !keep.includes(location.path))
  const facts = [
    group.width && group.height ? `${group.width}×${group.height}` : "해상도 모름",
    group.bitrate === null ? "비트레이트 모름" : `평균 ${bitRate(group.bitrate)}`, group.format, duration(group.duration),
  ]
  const records = [
    group.tagCount ? `태그 ${group.tagCount}개` : "태그 없음", group.highlightCount ? `하이라이트 ${group.highlightCount}개` : "하이라이트 없음",
    group.hasSubtitles ? "자막 있음" : "자막 없음", group.hasTranslation ? "번역 있음" : "번역 없음",
    group.finished ? "다 봄" : group.abandoned ? "보다 만 영상" : "아직 안 봄",
  ]
  const reason = lockReason || (discard.length ? "" : "모든 위치를 남기기로 골라 옮길 복사본이 없습니다.")
  return <li className="deferred-item rounded-lg border p-1" data-duplicate-group={group.videoId}>
    <button type="button" className={header()} aria-expanded={open} aria-controls={open ? id : undefined} onClick={() => onToggle(group.videoId)}>
      <span className="w-24 shrink-0 overflow-hidden rounded-md"><Thumbnail video={group} /></span>
      <span className="min-w-0 flex-1 space-y-0.5">
        <span className="block truncate text-body-strong" title={group.title}>{group.title}</span>
        <span className="block text-label text-muted-foreground tabular-nums">{facts.join(" · ")}</span>
        <span className="block text-label text-muted-foreground tabular-nums">{records.join(" · ")}</span>
      </span>
      <span className="shrink-0 text-right tabular-nums"><span className="block text-label text-muted-foreground">확보 가능</span><span className="block text-body-strong">{reclaimable(discard)}</span></span>
      {open ? <ChevronUp aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" /> : <ChevronDown aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />}
    </button>
    {!open ? <ul className="space-y-0.5 px-2 pb-1 text-label text-muted-foreground" aria-label="위치">{group.locations.map(location => <li key={location.path} className="flex min-w-0 gap-3"><span className="min-w-0 flex-1 wrap-anywhere">{location.path}</span><span className="shrink-0 tabular-nums">{location.size === null ? "용량 모름" : fileSize(location.size)}</span></li>)}</ul>
    : <div id={id} role="group" aria-label={`${group.title} 남길 위치`} className="space-y-1 border-t pt-2">
      <p className="px-2 text-label text-muted-foreground">남길 위치를 고르세요. 고르지 않은 위치의 파일은 휴지통으로 옮깁니다.</p>
      <ul>{group.locations.map(location => { const kept = keep.includes(location.path); return <LocationChoice key={location.path} location={location} kept={kept} last={kept && keep.length === 1} codec={codecs?.[location.path]}
        onKeep={on => onChoose(group.videoId, { places: placesOf(group), keep: on ? [...keep, location.path] : keep.filter(path => path !== location.path) })} /> })}</ul>
      <div className="flex min-w-0 items-center gap-3 px-2 pb-1">
        <p id={`${id}-reason`} className="min-w-0 flex-1 text-label text-muted-foreground">{reason || `복사본 ${discard.length}개를 옮기면 ${reclaimable(discard)}를 확보할 수 있습니다.`}</p>
        <Button variant="destructive-outline" size="sm" aria-disabled={!!reason || undefined} aria-describedby={`${id}-reason`} onClick={() => { if (!reason) onClean(group, keep) }}>휴지통으로 옮기기…</Button>
      </div>
    </div>}
  </li>
})

function cleanupOf(group: DuplicateGroupData, keep: string[]) {
  const kept = group.locations.filter(location => keep.includes(location.path))
  const discard = group.locations.filter(location => !keep.includes(location.path))
  const connected = new Set(kept.flatMap(location => location.subtitlesIfKept))
  const disconnects = [...new Set(discard.flatMap(location => location.subtitlesIfKept))].filter(path => !connected.has(path))
  return { kept, discard, disconnects }
}

function Confirmation({ group, keep }: { group: DuplicateGroupData; keep: string[] }) {
  const { kept, discard, disconnects } = cleanupOf(group, keep)
  return <>
    <section className="space-y-1"><h3 className="text-body-strong">휴지통으로 옮길 파일 {discard.length}개 · 예상 확보 용량 {reclaimable(discard)}</h3>
      <ul tabIndex={0} aria-label="휴지통으로 옮길 파일" className={pathList()}>{discard.map(location => <li key={location.path}>{location.path}</li>)}</ul></section>
    <section className="space-y-1"><h3 className="text-body-strong">남길 파일 {kept.length}개</h3>
      <ul tabIndex={0} aria-label="남길 파일" className={pathList({ size: "short" })}>{kept.map(location => <li key={location.path}>{location.path}</li>)}</ul></section>
    {disconnects.length > 0 && <Notice tone="warning" clamp={false} title="외부 자막 연결이 끊깁니다">자막 파일은 그대로 두지만 이 영상과의 연결이 끊깁니다: {disconnects.map(name).join(", ")}</Notice>}
  </>
}

export function DuplicateCleanup({ bridge, libraryChange, lockReason, onError }: { bridge: FoldersBridge; libraryChange: number; lockReason: string; onError: (error: string) => void }) {
  const [groups, setGroups] = useState<DuplicateGroupData[] | null>(null)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [expanded, setExpanded] = useState<number | null>(null)
  const [choices, setChoices] = useState<Record<number, Choice>>({})
  const [codecs, setCodecs] = useState<Codecs>({})
  const [confirming, setConfirming] = useState<{ group: DuplicateGroupData; keep: string[] } | null>(null)
  const fresh = useGenerationGuard()
  const list = useRef<HTMLUListElement>(null)
  const focused = useRef(-1)

  useEffect(() => {
    let disposed = false
    request<DuplicatesData>(reply => bridge.duplicates(reply)).then(next => {
      if (disposed || !fresh(next)) return
      setFailed(false)
      focused.current = [...list.current?.children ?? []].findIndex(item => item.contains(document.activeElement))
      setGroups(previous => reuse(previous, next.groups))
      if (!next.groups.length) setConfirming(null)
    }).catch(error => {
      if (disposed) return
      setGroups(null)
      setConfirming(null)
      setFailed(true)
      onError(String(error))
    })
    return () => { disposed = true }
  }, [bridge, libraryChange, attempt, fresh, onError])

  useEffect(() => {
    const read = (json: string) => { const codec: DuplicateCodecData = JSON.parse(json); setCodecs(known => ({ ...known, [codec.path]: codec })) }
    bridge.foldersCodecRead.connect(read)
    return () => bridge.foldersCodecRead.disconnect(read)
  }, [bridge])

  const open = groups?.find(group => group.videoId === expanded)
  const openPlaces = open && placesOf(open)
  useEffect(() => {
    if (expanded === null || !openPlaces) return
    request(reply => bridge.expandDuplicate(expanded, reply)).catch(error => onError(String(error)))
    return () => { void request(reply => bridge.collapseDuplicate(reply)) }
  }, [bridge, expanded, openPlaces, onError])

  useLayoutEffect(() => {
    if (focused.current < 0 || document.activeElement !== document.body) return
    const headers = list.current?.querySelectorAll<HTMLElement>("[data-duplicate-group] > button")
    const next = headers?.[Math.min(focused.current, headers.length - 1)] ?? document.getElementById("folders-section")
    next?.focus()
  }, [groups])

  const [actions] = useState(() => ({
    toggle: (id: number) => { setCodecs({}); setExpanded(current => current === id ? null : id) },
    choose: (id: number, choice: Choice) => setChoices(known => ({ ...known, [id]: choice })),
    clean: (group: DuplicateGroupData, keep: string[]) => setConfirming({ group, keep }),
  }))
  function clean() {
    if (!confirming) return
    const { kept, discard, disconnects } = cleanupOf(confirming.group, confirming.keep)
    const chosen: DuplicateCleanupRequest = { videoId: confirming.group.videoId, keep: kept.map(location => location.path), discard: discard.map(location => location.path), disconnects }
    request(reply => bridge.cleanDuplicate(JSON.stringify(chosen), reply)).catch(error => onError(String(error)))
  }

  if (failed) return <div className="p-2"><EmptyState title="복사본 목록을 읽지 못했습니다" description="다시 불러오면 지금 라이브러리에서 다시 찾습니다." action={<Button variant="outline" onClick={() => { onError(""); setFailed(false); setAttempt(value => value + 1) }}>다시 불러오기</Button>} /></div>
  if (!groups) return <div className="p-2"><Placeholder label="복사본을 찾는 중" layout="stack"><Skeleton shape="block" className="h-24" /><Skeleton shape="block" className="h-24" /></Placeholder></div>
  if (!groups.length) return <div className="p-2"><EmptyState title="정리할 복사본이 없습니다" description="같은 영상 파일이 두 곳 이상에 있으면 여기에 표시합니다." /></div>
  const outdated = confirming !== null && !groups.includes(confirming.group)
  return <>
    <p className="px-3 py-2 text-body text-muted-foreground">같은 영상 파일이 두 곳 이상에 있습니다. 남길 위치를 고르고 나머지를 휴지통으로 옮깁니다. 태그와 시청 기록은 그대로입니다.</p>
    <ul ref={list} className="flex flex-col gap-2 px-1 pb-1">
      {groups.map(group => <Group key={group.videoId} group={group} choice={choices[group.videoId]} open={group.videoId === expanded} codecs={group.videoId === expanded ? codecs : undefined}
        lockReason={group.videoId === expanded ? lockReason : ""} onToggle={actions.toggle} onChoose={actions.choose} onClean={actions.clean} />)}
    </ul>
    <ConfirmDialog open={confirming !== null} onOpenChange={next => { if (!next) setConfirming(null) }} size="default" variant="destructive"
      title="복사본을 휴지통으로 옮길까요?" description="영구 삭제가 아니라 휴지통으로 옮깁니다. 휴지통에서 되돌릴 수 있고, 휴지통을 비워야 디스크 공간이 늘어납니다."
      confirmLabel="휴지통으로 옮기기" confirmDisabled={outdated} onConfirm={clean}>{outdated ? <Notice tone="warning" clamp={false} title="확인하는 동안 이 영상이 바뀌었습니다">옮길 파일이나 끊길 자막이 달라졌을 수 있습니다. 취소한 뒤 목록에서 다시 확인하세요.</Notice> : confirming && <Confirmation {...confirming} />}</ConfirmDialog>
  </>
}

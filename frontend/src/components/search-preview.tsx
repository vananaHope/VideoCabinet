import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react"
import type { CSSProperties, KeyboardEvent } from "react"
import { request } from "@/bridge"
import type { SearchBridge } from "@/bridge-types"
import { noticeCorner } from "@/components/ui/notice"
import { announceLayoutChange, onLayoutChange } from "@/lib/layout-change"

type Box = { left: number; top: number; width: number; height: number }

const RATIO = 16 / 9
const MAX_WIDTH = 480
const GAP = 8

function previewBox(list: HTMLElement): Box {
  const area = list.getBoundingClientRect()
  const top = (list.closest("main") ?? list).getBoundingClientRect().top + GAP
  const row = (list.querySelector('[aria-selected="true"]') ?? list).getBoundingClientRect()
  const rowTop = Math.min(Math.max(row.top, area.top), area.bottom)
  const rowBottom = Math.min(Math.max(row.bottom, area.top), area.bottom)
  const notices = noticeCorner(list.closest("[data-page]") ?? list)
  const boxes = [[rowBottom + GAP, area.bottom], [top, rowTop - GAP]].flatMap(([from, to]) => [
    { from, to, right: Math.min(row.right, notices.left - GAP) },
    { from, to: Math.min(to, notices.top - GAP), right: row.right },
  ].map(space => {
    const width = Math.floor(Math.max(0, Math.min(MAX_WIDTH, space.right - row.left, (space.to - space.from) * RATIO)))
    const height = Math.floor(width / RATIO)
    return { left: Math.round(row.left), top: Math.round(from > rowTop ? from : Math.max(from, space.to - height)), width, height }
  }))
  return boxes.reduce((best, box) => box.width > best.width ? box : best)
}

export function useSearchPreview(bridge: SearchBridge | null, onError: (error: unknown) => void) {
  const [shown, setShown] = useState<{ key: string; box: Box } | null>(null)
  const run = useRef(0)
  const active = useRef("")
  const placed = useRef<Box | null>(null)
  const forget = useCallback(() => { active.current = ""; placed.current = null; setShown(null) }, [])
  const stop = useCallback(() => {
    if (!active.current) return
    forget()
    if (bridge) request(reply => bridge.stopPreview(reply)).catch(onError)
  }, [bridge, forget, onError])
  const start = useCallback((key: string) => {
    const list = document.getElementById("search-results")
    if (!bridge || !list) return
    const box = previewBox(list), id = ++run.current
    active.current = key; placed.current = box
    setShown({ key, box })
    request(reply => bridge.preview(id, key, box.left, box.top, box.width, box.height, reply)).catch((error: unknown) => {
      if (id === run.current) forget()
      onError(error)
    })
  }, [bridge, forget, onError])
  useEffect(() => {
    if (!bridge) return
    const closed = (id: number) => { if (id === run.current) forget() }
    bridge.previewClosed.connect(closed)
    return () => bridge.previewClosed.disconnect(closed)
  }, [bridge, forget])
  const open = shown !== null
  useEffect(() => {
    if (!open) return
    const release = (event: globalThis.KeyboardEvent) => { if (event.code === "Space") stop() }
    window.addEventListener("keyup", release, true)
    window.addEventListener("blur", stop)
    document.addEventListener("visibilitychange", stop)
    return () => { window.removeEventListener("keyup", release, true); window.removeEventListener("blur", stop); document.removeEventListener("visibilitychange", stop) }
  }, [open, stop])
  useLayoutEffect(() => {
    if (!open || !bridge) return
    let frame = 0
    const place = () => {
      frame = 0
      const list = document.getElementById("search-results"), previous = placed.current
      if (!list || !previous) return
      const box = previewBox(list)
      if (box.left === previous.left && box.top === previous.top && box.width === previous.width && box.height === previous.height) return
      placed.current = box
      setShown(current => current && { ...current, box })
      request(reply => bridge.placePreview(box.left, box.top, box.width, box.height, reply)).catch(onError)
    }
    const later = () => { if (!frame) frame = requestAnimationFrame(place) }
    const unsubscribe = onLayoutChange(later)
    window.addEventListener("resize", later)
    window.addEventListener("scroll", later, true)
    return () => { cancelAnimationFrame(frame); unsubscribe(); window.removeEventListener("resize", later); window.removeEventListener("scroll", later, true) }
  }, [open, bridge, onError])
  const onKeyDown = useCallback((event: KeyboardEvent, key: string | undefined) => {
    if (event.nativeEvent.isComposing || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return false
    if (event.code === "Space") {
      event.preventDefault()
      if (!event.repeat && !active.current && key !== undefined) start(key)
      return true
    }
    if (active.current && event.code === "KeyH") {
      event.preventDefault()
      if (!event.repeat && bridge) request(reply => bridge.highlightPreview(reply)).catch(onError)
      return true
    }
    if (active.current && event.key === "Escape") {
      event.preventDefault(); event.stopPropagation()
      stop()
      return true
    }
    return false
  }, [bridge, onError, start, stop])
  const leave = useCallback((key: string) => { if (key !== active.current) stop() }, [stop])
  return { box: shown?.box ?? null, onKeyDown, stop, leave }
}

export function SearchPreviewFrame({ box }: { box: Box | null }) {
  useLayoutEffect(announceLayoutChange, [box])
  return box && <div data-slot="search-preview" aria-hidden="true" className="preview-frame z-30 bg-popover outline outline-border shadow-lg"
    style={{ "--preview-left": `${box.left}px`, "--preview-top": `${box.top}px`, "--preview-width": `${box.width}px`, "--preview-height": `${box.height}px` } as CSSProperties} />
}

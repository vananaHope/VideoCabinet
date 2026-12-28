import { cva } from "class-variance-authority"
import { useVirtualizer } from "@tanstack/react-virtual"
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent, type ReactNode, type RefObject } from "react"
import { flushSync } from "react-dom"
import { VideoCard, VideoCardPlaceholder } from "@/components/video-card"
import { FolderCard } from "@/components/folder-card"
import { VideoMenu } from "@/components/video-menu"
import { FolderMenu } from "@/components/folder-menu"
import { EmptyState } from "@/components/page-parts"
import type { LibraryFolderAction, LibraryFolderCard, LibraryFolderResume, VideoData } from "@/bridge-types"
import type { Action } from "@/bridge"
import { menuKeyRow, type KeyGuideRow } from "@/lib/key-guide"
import { cardKeys, type CardKey } from "@/lib/library-folders"

export function openKeyboardMenu(event: KeyboardEvent, element: HTMLElement | null) {
  if (event.key !== "ContextMenu" && !(event.key === "F10" && event.shiftKey)) return false
  event.preventDefault()
  if (element && !event.repeat) {
    const rect = element.getBoundingClientRect()
    element.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, clientX: rect.left + rect.width / 2, clientY: rect.top + rect.height / 2 }))
  }
  return true
}

// 아래 keyDown과 같은 키. 키 안내 '지금 화면'에 보인다.
export const gridKeyRows: readonly KeyGuideRow[] = [
  { keys: ["← → ↑ ↓"], label: "영상·폴더 카드 선택" },
  { keys: ["Enter"], label: "선택한 영상 재생, 선택한 폴더 카드로 들어가기 (더블클릭과 같음)" },
  menuKeyRow,
]

// 자리 표시는 보이는 줄만 채우므로 스크롤하지 않는다. 스크롤바 자리는 scroll-stable이 늘 예약해 바뀔 때 열 폭이 같다.
const gridVariants = cva("scroll-stable h-full min-w-0 flex-1 rounded-lg p-1", {
  variants: {
    cardSize: { small: "library-grid-small", medium: "library-grid-medium", large: "library-grid-large" },
    loading: { true: "overflow-y-hidden", false: "overflow-y-auto" },
  },
  defaultVariants: { loading: false },
})

/** 첫 데이터의 상태. 실패는 끝난 상태라 기다림을 알리지 않는다. 뒤에 데이터가 오면 ready가 된다. */
export type FirstLoad = "pending" | "failed" | "ready"

type Dimensions = { columns: number; rowHeight: number; visibleRows: number }
/**
 * 보던 자리. 기준 카드마다 그 줄 위쪽이 격자 보기 영역 위쪽에서 얼마나 떨어져 있었는지와 그때의 스크롤.
 * 보이던 선택 카드가 먼저이고, 그 카드가 결과에서 빠지면 보이던 다른 카드를 왼쪽 위부터 차례로 쓴다.
 */
type Place = { cards: { id: CardKey; offset: number }[]; top: number }

// Chromium은 scrollTop을 기기 픽셀 단위로 잘라낸다. 폭을 계속 바꿀 때마다 그 차이가 쌓이지 않도록
// 자리를 기억할 때와 되살릴 때 모두 줄 시작과 기준점을 각각 같은 기기 픽셀에 맞추고 거리를 구한다.
function rowDistance(rowTop: number, from: number) {
  const scale = window.devicePixelRatio
  return (Math.round(rowTop * scale) - Math.round(from * scale)) / scale
}

function placeOf(ids: readonly CardKey[], selectedId: CardKey | null, { columns, rowHeight }: Dimensions, top: number, height: number): Place | null {
  if (!ids.length) return null
  const rowTop = (index: number) => Math.floor(index / columns) * rowHeight
  const card = (index: number) => ({ id: ids[index], offset: rowDistance(rowTop(index), top) })
  const first = Math.min(ids.length - 1, Math.floor(top / rowHeight) * columns)
  const last = Math.min(ids.length, Math.ceil((top + height) / rowHeight) * columns)
  const cards = Array.from({ length: last - first }, (_, index) => card(first + index))
  const selected = selectedId === null ? -1 : ids.indexOf(selectedId)
  if (selected >= 0 && rowTop(selected) + rowHeight > top && rowTop(selected) < top + height) cards.unshift(card(selected))
  return { cards, top }
}

/** 뒤로·앞으로에서 되살릴 자리. anchor의 카드가 결과에 있으면 그 카드의 줄을 그 높이(offset)에 두고, 없으면 top으로 간다. */
export type ScrollRequest = { top: number; anchor?: { id: CardKey; offset: number } | null }

/**
 * 고른 카드가 격자에 (일부라도) 보이면 그 줄 위쪽이 격자 스크롤 위쪽에서 떨어진 거리, 아니면 null.
 * 열 수와 줄 높이는 격자가 자기 요소에 적어 둔 값(aria-colcount, --grid-row-height)을 읽는다.
 */
export function shownCardOffset(grid: HTMLElement | null, ids: readonly CardKey[], selectedId: CardKey | null) {
  const index = selectedId === null ? -1 : ids.indexOf(selectedId)
  if (!grid || index < 0) return null
  const columns = Number(grid.getAttribute("aria-colcount")) || 1
  const rowHeight = parseFloat(grid.style.getPropertyValue("--grid-row-height")) * parseFloat(getComputedStyle(document.documentElement).fontSize)
  if (!Number.isFinite(rowHeight)) return null
  const rowTop = Math.floor(index / columns) * rowHeight
  const offset = rowTop - grid.scrollTop
  return offset + rowHeight > 0 && offset < grid.clientHeight ? rowDistance(rowTop, grid.scrollTop) : null
}

const noFolders: readonly LibraryFolderCard[] = []
const noResumes: ReadonlyMap<string, LibraryFolderResume> = new Map()
/** 격자 칸의 요소 ID. 폴더 ID에는 위치 글자가 들어 있어 폴더 카드는 놓인 순서로 부른다. */
const cardId = (key: CardKey, index: number) => typeof key === "string" ? `folder-card-${index}` : `video-${key}`

export function LibraryGrid({ cardSize, ids: videoIds, folders = noFolders, cards, selectedId: selectedVideo, selectedFolder = null, resumes = noResumes, scanning, total, onSelect, onEnter, onAction, onShowInFolder, onFolderAction, onResumeFolder, onRange, layoutPaused, revealRequest = 0, load = "ready", keepPlace = false, scrollRequest = null, emptyAction }: {
  /** 영상도 폴더 카드도 없을 때 빈 상태에 보일 다음 동작 단추. */
  emptyAction?: ReactNode
  /** 결과의 영상 ID 순서. 폴더 카드 뒤에 놓인다. 줄 수와 스크롤 높이는 폴더 카드와 영상을 합쳐 정한다. */
  ids: readonly number[];
  /** 영상 앞에 놓이는 폴더 카드. 영상 카드와 같은 크기라 같은 줄·같은 방향키 이동을 쓴다. */
  folders?: readonly LibraryFolderCard[];
  /** 고른 폴더 카드의 폴더 ID. 있으면 고른 영상은 없다. */
  selectedFolder?: string | null;
  /** 폴더 카드를 더블클릭하거나 고른 채 Enter를 눌렀다. */
  onEnter?: (folder: string) => void;
  /** 받은 카드. 결과에 들었지만 아직 받지 못한 영상은 같은 크기의 자리 표시로 그리고, 고르고 이동할 수 있다(#267). */
  cards: ReadonlyMap<number, VideoData>;
  cardSize: string; selectedId: number | null; scanning: boolean; total: number;
  onSelect: (key: CardKey) => void; onAction: (action: Action, id: number) => void;
  /** 영상 메뉴의 "폴더에서 보기". */
  onShowInFolder: (id: number) => void;
  /** 폴더 카드 메뉴에서 고른 작업. */
  onFolderAction: (name: LibraryFolderAction, folder: string) => void;
  /** 폴더마다 바로 이어 보거나 다음으로 볼 영상. 있는 폴더의 카드에 재생 단추가, 메뉴 맨 위에 그 재생이 놓인다. */
  resumes?: ReadonlyMap<string, LibraryFolderResume>;
  /** 폴더 카드의 재생 단추나 폴더 카드 메뉴에서 그 재생을 골랐다. */
  onResumeFolder: (folder: string) => void;
  /** 그린 줄(보이는 줄과 위아래 여유 줄)의 영상 ID. 그 칸의 카드를 먼저 받는 데 쓴다. */
  onRange?: (ids: readonly number[]) => void;
  layoutPaused: RefObject<boolean>;
  /** 값이 바뀔 때마다 선택한 카드의 행이 보이도록 스크롤한다. */
  revealRequest?: number;
  /** pending: 빈 라이브러리 안내 대신 실제 카드와 같은 크기의 자리 표시로 보이는 줄을 채운다. failed: 읽지 못했다고 알린다. */
  load?: FirstLoad;
  /** 결과가 바뀌어도 맨 위로 올리지 않고 보던 카드를 같은 세로 위치에 둔다. 선택 카드가 결과에서 빠지면 보이던 다른 카드로 이전 스크롤 근처를 지킨다. */
  keepPlace?: boolean;
  /** 새 값이 올 때마다 그 자리로 한 번 옮긴다(뒤로·앞으로에서 기록해 둔 자리, 다른 폴더로 옮길 때의 맨 위). keepPlace와 맨 위로 올리기보다 먼저다. */
  scrollRequest?: ScrollRequest | null;
}) {
  const loading = load === "pending"
  // 격자의 칸은 폴더 카드와 영상을 한 줄로 이은 것이다. 보던 자리 지키기와 방향키 이동은 이 줄로 한다.
  const ids = useMemo(() => cardKeys(folders, videoIds), [folders, videoIds])
  const selectedId: CardKey | null = selectedFolder ?? selectedVideo
  const scroll = useRef<HTMLDivElement>(null)
  const [dimensions, setDimensions] = useState<Dimensions>({ columns: 2, rowHeight: 256, visibleRows: 1 })
  // 그린 결과와 마지막 스크롤 위치. 목록이 줄어 브라우저가 스크롤을 깎기 전의 위치로 보던 자리를 찾는다.
  const shown = useRef({ key: "", ids, selectedId, dimensions, top: 0 })
  const pendingPlace = useRef<Place | null>(null)
  function restore(place: Place | null) {
    const element = scroll.current
    if (!place || !element) return
    const { ids, dimensions: { columns, rowHeight } } = shown.current
    const indexes = new Map(ids.map((id, index) => [id, index]))
    const anchor = place.cards.find(card => indexes.has(card.id))
    // 보이던 카드가 모두 결과에서 빠지면 맨 위가 아니라 이전 스크롤 근처에 남는다.
    // 같은 세로 위치에 두려면 스크롤이 0보다 작거나 끝보다 커야 할 때(예: 열이 늘어 선택 카드가 새 첫 줄이 됨)는
    // 목록 위아래에 빈 여백을 만들지 않고 브라우저가 가능한 범위로 깎게 둔다. 그 차이는 깎인 만큼뿐이고 카드는 계속 보인다.
    element.scrollTop = anchor ? rowDistance(Math.floor(indexes.get(anchor.id)! / columns) * rowHeight, anchor.offset) : place.top
    shown.current.top = element.scrollTop
  }
  useLayoutEffect(() => {
    const element = scroll.current!
    const measure = (sync: boolean) => {
      if (!element.clientWidth || document.hidden || layoutPaused.current) return
      const css = getComputedStyle(element)
      const rootSize = parseFloat(getComputedStyle(document.documentElement).fontSize)
      const cardWidth = parseFloat(css.getPropertyValue("--grid-card-width")) * rootSize
      const available = element.clientWidth - 8
      const columns = Math.max(1, Math.floor((available + 12) / (cardWidth + 12)))
      const width = (available - (columns - 1) * 12) / columns
      // 줄 = 카드 테두리 2px + 16:9 썸네일 + 정보 칸(글자 역할 줄 높이에서 정한 토큰) + 줄 간격 12px.
      const infoHeight = parseFloat(css.getPropertyValue("--library-card-info-height")) * rootSize
      const rowHeight = (width - 2) * 9 / 16 + infoHeight + 14
      element.style.setProperty('--grid-row-height', `${rowHeight / rootSize}rem`)
      const previous = shown.current
      // 폭이 바뀌어(폴더 패널 여닫기·창 크기·카드 크기) 열 수나 줄 높이가 바뀌면 보던 카드를 같은 세로 위치에 다시 둔다.
      if (previous.dimensions.columns !== columns || previous.dimensions.rowHeight !== rowHeight)
        pendingPlace.current = placeOf(previous.ids, previous.selectedId, previous.dimensions, element.scrollTop, element.clientHeight)
      const next = { columns, rowHeight, visibleRows: Math.max(1, Math.ceil(element.clientHeight / rowHeight)) }
      // 관찰자 콜백에서는 새 열 수를 같은 프레임에 그려, 늘어난 옛 열이나 어긋난 스크롤이 한 프레임도 보이지 않게 한다.
      if (sync) flushSync(() => setDimensions(next))
      else setDimensions(next)
    }
    const changed = () => measure(true)
    // 긴급 탈출로 다음 프레임의 scroll 알림이 미뤄져도 복귀할 때 마지막 위치를 쓴다.
    const rememberOnHide = () => {
      if (document.hidden && !layoutPaused.current && element.clientHeight) shown.current.top = element.scrollTop
    }
    const observer = new ResizeObserver(changed)
    observer.observe(element)
    window.addEventListener('resize', changed)
    document.addEventListener('visibilitychange', rememberOnHide)
    measure(false)
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', changed)
      document.removeEventListener('visibilitychange', rememberOnHide)
    }
  }, [layoutPaused, cardSize])
  const { columns, rowHeight, visibleRows } = dimensions
  const virtual = useVirtualizer({ count: Math.ceil(ids.length / columns), getScrollElement: () => scroll.current, estimateSize: () => rowHeight, overscan: 2 })
  // estimateSize 변경만으로는 TanStack의 기존 행 위치 캐시가 비워지지 않는다.
  useLayoutEffect(() => { virtual.measure() }, [virtual, rowHeight, columns])
  useLayoutEffect(() => {
    shown.current.dimensions = dimensions
    const place = pendingPlace.current
    pendingPlace.current = null
    restore(place)
  }, [dimensions])
  const selectedIndex = selectedId === null ? -1 : ids.indexOf(selectedId)
  const scrolled = useRef(scrollRequest)
  useLayoutEffect(() => {
    const key = ids.join(",")
    const before = shown.current
    shown.current = { ...before, key, ids, selectedId }
    if (scrollRequest && scrolled.current !== scrollRequest && scroll.current) {
      scrolled.current = scrollRequest
      // 기록한 카드가 결과에 있으면 픽셀이 아니라 그 카드 기준으로 되살린다. 그사이 패널·카드 크기·창 폭으로 열 수가 달라져도 카드가 같은 높이에 온다.
      const { columns, rowHeight } = before.dimensions
      const index = scrollRequest.anchor ? ids.indexOf(scrollRequest.anchor.id) : -1
      scroll.current.scrollTop = index >= 0 ? rowDistance(Math.floor(index / columns) * rowHeight, scrollRequest.anchor!.offset) : scrollRequest.top
      shown.current.top = scroll.current.scrollTop
      return
    }
    if (key === before.key || !before.key || layoutPaused.current) return
    if (keepPlace) restore(placeOf(before.ids, before.selectedId, before.dimensions, before.top, scroll.current?.clientHeight ?? 0))
    else { scroll.current?.scrollTo({ top: 0 }); shown.current.top = 0 }
  }, [ids, selectedId, keepPlace, layoutPaused, scrollRequest])
  const rows = virtual.getVirtualItems()
  const rangeStart = rows.length ? rows[0].index * columns : 0
  const rangeEnd = rows.length ? (rows[rows.length - 1].index + 1) * columns : 0
  // 카드 정보는 영상 칸만 받는다. 폴더 카드는 결과와 함께 온다.
  useEffect(() => { if (load === "ready") onRange?.(ids.slice(rangeStart, rangeEnd).filter((key): key is number => typeof key === "number")) }, [ids, rangeStart, rangeEnd, load, onRange])

  const revealed = useRef(revealRequest)
  useEffect(() => {
    if (revealed.current === revealRequest) return
    revealed.current = revealRequest
    if (selectedIndex >= 0) virtual.scrollToIndex(Math.floor(selectedIndex / columns), { align: "auto" })
  }, [revealRequest, selectedIndex, columns, virtual])

  function keyDown(event: KeyboardEvent<HTMLDivElement>) {
    if ((event.target as HTMLElement).closest('[role="menu"]') || event.nativeEvent.isComposing) return
    if (openKeyboardMenu(event, selectedIndex < 0 ? null : document.getElementById(cardId(selectedId!, selectedIndex)))) return
    if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return
    const offsets: Record<string, number> = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns, ArrowDown: columns }
    if (event.key in offsets && ids.length) {
      event.preventDefault()
      const index = Math.max(0, Math.min(ids.length - 1, Math.max(0, selectedIndex) + offsets[event.key]))
      onSelect(ids[index])
      virtual.scrollToIndex(Math.floor(index / columns), { align: "auto" })
    } else if (event.key === "Enter" && selectedId !== null) {
      event.preventDefault()
      // 누르고 있는 동안의 반복은 무시해 재생은 한 번, 폴더는 한 번에 한 단계만 들어간다.
      if (event.repeat) return
      if (typeof selectedId === "string") onEnter?.(selectedId)
      else onAction("play", selectedId)
    }
  }

  return <div ref={scroll} id="library-grid" role="grid" aria-label="라이브러리 영상 격자" aria-rowcount={Math.ceil(ids.length / columns)} aria-colcount={columns} aria-activedescendant={selectedId === null || (typeof selectedId === "string" && selectedIndex < 0) ? undefined : cardId(selectedId, selectedIndex)} aria-busy={loading} tabIndex={0} onKeyDown={keyDown} onScroll={event => { shown.current.top = event.currentTarget.scrollTop }} className={gridVariants({ cardSize: cardSize as "small" | "medium" | "large", loading })}>
    {loading ? <div aria-hidden="true" className="virtual-canvas" style={{ "--virtual-height": `${visibleRows * rowHeight}px` } as CSSProperties}>
      {Array.from({ length: visibleRows }, (_, row) => <div key={row} className="virtual-row gap-3 pb-3" style={{ "--virtual-top": `${row * rowHeight}px`, "--virtual-columns": columns } as CSSProperties}>
        {Array.from({ length: columns }, (_, column) => <VideoCardPlaceholder key={column} />)}
      </div>)}
    </div> : load === "failed" ? <EmptyState variant="page" title="영상 목록을 읽지 못했습니다" description="앱을 다시 시작하면 목록을 다시 읽습니다." />
    : !ids.length ? <EmptyState variant="page" title={total ? "조건에 맞는 영상이 없습니다" : "라이브러리가 비어 있습니다"}
      description={total ? "검색 조건이나 선택한 폴더를 바꿔 보세요." : "폴더 관리(Ctrl+7)에서 감시 폴더나 영상 파일을 추가하세요."} action={emptyAction} />
    // 줄 높이가 고정이라 전체 높이는 줄 수 × 줄 높이다. 가상화 캐시는 measure 뒤에야 바뀌므로 직접 계산해, 새 열 수를 그린 커밋에서 바로 보던 자리로 스크롤할 수 있게 한다.
    : <div className="virtual-canvas" style={{ "--virtual-height": `${Math.ceil(ids.length / columns) * rowHeight}px` } as CSSProperties}>
      {rows.map(row => <div key={row.key} role="row" aria-rowindex={row.index + 1} className="virtual-row gap-3 pb-3" style={{ "--virtual-top": `${row.start}px`, "--virtual-columns": columns } as CSSProperties}>
        {ids.slice(row.index * columns, (row.index + 1) * columns).map((id, index) => {
          const choose = () => { onSelect(id); scroll.current?.focus({ preventScroll: true }) }
          if (typeof id === "string") {
            // 폴더 카드는 늘 영상보다 앞이라 칸의 순번이 곧 폴더 카드 목록의 순번이다.
            const position = row.index * columns + index
            const resume = resumes.get(id)
            return <FolderMenu key={`folder:${id}`} folder={id} scanning={scanning} resume={resume} onAction={onFolderAction} onResume={onResumeFolder}>
              <FolderCard id={cardId(id, position)} data-folder={id} folder={folders[position]} resume={resume} onResume={() => { onResumeFolder(id); scroll.current?.focus({ preventScroll: true }) }} variant={selectedId === id ? "selected" : "default"} role="gridcell" aria-colindex={index + 1} aria-selected={selectedId === id} tabIndex={-1}
                onClick={choose} onDoubleClick={() => onEnter?.(id)} onContextMenu={() => onSelect(id)} />
            </FolderMenu>
          }
          const video = cards.get(id)
          return video ? <VideoMenu key={id} id={id} scanning={scanning} onAction={onAction} onShowInFolder={onShowInFolder}>
            <VideoCard id={`video-${id}`} video={video} cardSize={cardSize} variant={selectedId === id ? "selected" : "default"} role="gridcell" aria-colindex={index + 1} aria-selected={selectedId === id} tabIndex={-1}
              onClick={choose} onDoubleClick={() => onAction("play", id)} onContextMenu={() => onSelect(id)} />
          </VideoMenu>
            : <VideoCardPlaceholder key={id} id={`video-${id}`} selected={selectedId === id} role="gridcell" aria-colindex={index + 1} aria-selected={selectedId === id} aria-busy="true" aria-label="영상 정보를 읽는 중" onClick={choose} />
        })}
      </div>)}
    </div>}
  </div>
}

import { Fragment, useMemo, useRef, type KeyboardEvent, type CSSProperties, type PointerEvent } from "react"
import { KeyHints } from "@/components/key-hints"
import { ChevronDown, ChevronRight, FilePlus, FileX, Folder, Library } from "lucide-react"
import { cva } from "class-variance-authority"
import { selectableItem } from "@/components/ui/selectable-item"
import { folderPanelWidth, type LibraryFolder } from "@/bridge-types"
import type { KeyGuideRow } from "@/lib/key-guide"
import { ALL_VIDEOS, folderTrail, isExpanded } from "@/lib/library-folders"

// 아래 keyDown과 같은 키. 키 안내 '지금 화면'에 보인다.
export const folderKeyRows: readonly KeyGuideRow[] = [
  { keys: ["↑ ↓", "Home", "End"], label: "폴더 선택" },
  { keys: ["←"], label: "접기 · 상위 폴더로" },
  { keys: ["→"], label: "펴기 · 하위 폴더로" },
  { keys: ["Enter", "Tab"], label: "영상 격자로 이동" },
]

// 모든 행은 화살표 자리 + 아이콘 + 이름 + 영상 수다. 화살표 자리는 행 높이만큼 길어 누르기 쉽다.
const row = cva("folder-tree-row flex h-8 w-full min-w-0 items-center rounded-md pr-2 text-left text-label", {
  variants: { selected: { true: selectableItem({ selected: true }), false: selectableItem({ selected: false, tone: "quiet" }) } },
})
const folderHints = [{ keys: ["↑", "↓"], label: "이동" }, { keys: ["←", "→"], label: "접기/펴기" }, { keys: ["Enter", "Tab"], label: "영상 격자" }] as const
const icons = { all: Library, folder: Folder, direct: FilePlus, missing: FileX } as const
// 폭 조절 키 한 번에 바뀌는 폭(rem).
const WIDTH_STEP = 0.5

const rootSize = () => parseFloat(getComputedStyle(document.documentElement).fontSize)
/** 지금 넓힐 수 있는 폭(rem). 격자에 카드 한 열이 남는 데까지다. */
function widthLimit(panel: HTMLElement) {
  const room = document.getElementById("library-grid")?.parentElement
  // 격자 자리의 기준 폭(flex-basis)이 카드 한 열이다(index.css의 library-grid-room).
  const spare = room ? room.getBoundingClientRect().width - (parseFloat(getComputedStyle(room).flexBasis) || 0) : 0
  return Math.min(folderPanelWidth.max, Math.max(folderPanelWidth.min, (panel.getBoundingClientRect().width + Math.max(0, spare)) / rootSize()))
}
const clampWidth = (width: number, limit: number) => Math.round(Math.min(limit, Math.max(folderPanelWidth.min, width)) * 100) / 100

export function LibraryFolders({ folders, total, selected, toggledIds, width, onNavigate, onToggle, onKeysEnd, onResize }: {
  folders: LibraryFolder[]
  /** 영상 전체 행에 보일 등록 영상 수. 첫 데이터 전에는 없다. */
  total: number | null
  selected: string
  /** 기본 펼침과 반대로 둔 폴더(lib/library-folders.ts의 isExpanded). */
  toggledIds: string[]
  /** 패널 폭(rem). */
  width: number
  /** 폴더로 옮긴다. keys는 방향키로 옮긴 것으로, 연달아 옮기면 뒤로 기록에 한 칸으로 남는다. toggled를 주면 펼침도 함께 바꾼다. */
  onNavigate: (id: string, via: "click" | "keys", toggled?: string[]) => void
  onToggle: (toggled: string[]) => void
  /** 트리에서 초점이 나갔다. 다음 방향키 이동은 새 기록 칸이 된다. */
  onKeysEnd: () => void
  /** 폭을 바꾼다. commit이 false면 끄는 중이라 저장하지 않는다. */
  onResize: (width: number, commit: boolean) => void
}) {
  const toggled = useMemo(() => new Set(toggledIds), [toggledIds])
  const all = useMemo(() => [{ id: ALL_VIDEOS, parent: '', name: '영상 전체', path: '영상 전체', count: total ?? 0, depth: 0, kind: 'all' }, ...folders], [folders, total])
  const positions = useMemo(() => new Map(all.map((node, index) => [node.id, index])), [all])
  const parents = useMemo(() => new Set(folders.filter(n => n.parent).map(n => n.parent)), [folders])
  // 고른 폴더까지의 길은 저장된 펼침과 상관없이 늘 펼쳐 보인다.
  const trail = useMemo(() => new Set(folderTrail(folders, selected).map(node => node.id)), [folders, selected])
  const open = useMemo(() => new Set(folders.filter(node => parents.has(node.id) && ((trail.has(node.id) && node.id !== selected) || isExpanded(node, toggled))).map(node => node.id)),
    [folders, parents, trail, selected, toggled])
  const visible = useMemo(() => {
    const hidden = new Set<string>()
    return all.filter(node => {
      if (node.parent && (!open.has(node.parent) || hidden.has(node.parent))) { hidden.add(node.id); return false }
      return true
    })
  }, [all, open])
  const firstExtra = visible.find(node => node.kind === 'direct' || node.kind === 'missing')?.id
  function toggle(node: LibraryFolder) {
    const collapse = open.has(node.id)
    const next = new Set(toggled)
    if (isExpanded(node, toggled) === collapse) { if (next.has(node.id)) next.delete(node.id); else next.add(node.id) }
    // 고른 폴더의 상위를 접으면 그 상위 폴더로 옮겨 간다.
    if (collapse && trail.has(node.id) && selected !== node.id) onNavigate(node.id, "click", [...next])
    else onToggle([...next])
  }
  function choose(id: string, via: "click" | "keys") {
    onNavigate(id, via)
    requestAnimationFrame(() => document.getElementById(`folder-${positions.get(id)}`)?.scrollIntoView({ block: 'nearest' }))
  }
  function keyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.nativeEvent.isComposing) return
    const index = Math.max(0, visible.findIndex(node => node.id === selected))
    const node = visible[index]
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      choose(visible[Math.max(0, Math.min(visible.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1)))].id, "keys")
    } else if (event.key === 'Home' || event.key === 'End') {
      event.preventDefault()
      choose(visible[event.key === 'Home' ? 0 : visible.length - 1].id, "keys")
    } else if (event.key === 'ArrowLeft') {
      event.preventDefault()
      if (open.has(node.id)) toggle(node)
      else choose(node.parent, "keys")
    } else if (event.key === 'ArrowRight') {
      event.preventDefault()
      if (parents.has(node.id)) {
        if (!open.has(node.id)) toggle(node)
        else choose(visible[index + 1].id, "keys")
      }
    } else if (event.key === 'Enter' || (event.key === 'Tab' && !event.shiftKey)) {
      event.preventDefault()
      document.getElementById('library-grid')?.focus()
    }
  }

  const panelRef = useRef<HTMLElement>(null)
  // 경계선을 끄는 동안의 시작점. 끝나면 그려진 폭을 저장한다.
  const drag = useRef<{ x: number; width: number; limit: number; last: number } | null>(null)
  function resizeStart(event: PointerEvent<HTMLDivElement>) {
    const panel = panelRef.current
    if (event.button !== 0 || !panel) return
    event.preventDefault()
    event.currentTarget.setPointerCapture(event.pointerId)
    const current = panel.getBoundingClientRect().width / rootSize()
    drag.current = { x: event.clientX, width: current, limit: widthLimit(panel), last: current }
  }
  function resizeMove(event: PointerEvent<HTMLDivElement>) {
    const start = drag.current
    if (!start) return
    start.last = clampWidth(start.width + (event.clientX - start.x) / rootSize(), start.limit)
    onResize(start.last, false)
  }
  function resizeEnd() {
    const start = drag.current
    drag.current = null
    if (start) onResize(start.last, true)
  }
  function resizeKey(event: KeyboardEvent<HTMLDivElement>) {
    const panel = panelRef.current
    if (!panel || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault()
      const current = panel.getBoundingClientRect().width / rootSize()
      onResize(clampWidth(current + (event.key === 'ArrowRight' ? WIDTH_STEP : -WIDTH_STEP), widthLimit(panel)), true)
    } else if (event.key === 'Enter') {
      event.preventDefault()
      onResize(clampWidth(folderPanelWidth.default, widthLimit(panel)), true)
    }
  }

  return <><aside ref={panelRef} id="library-folder-panel" className="folder-panel flex flex-col gap-2 rounded-lg border p-2"
    style={{ '--folder-panel-width': `${width}rem`, '--folder-panel-min': `${folderPanelWidth.min}rem` } as CSSProperties}>
    <h2 className="text-label-strong">폴더 · 하위 폴더 포함</h2>
    <KeyHints wrap label="폴더 패널 키" items={folderHints} />
    <div id="library-folders" role="tree" aria-label="라이브러리 폴더" aria-activedescendant={`folder-${positions.get(selected)}`} tabIndex={0} onKeyDown={keyDown} onBlur={onKeysEnd} className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto rounded-md">
      {visible.map(node => {
        const Icon = icons[node.kind as keyof typeof icons] ?? Folder
        const parent = parents.has(node.id)
        return <Fragment key={node.id}>
          {/* 직접 추가·파일 없음은 위치로 만든 폴더가 아니라서 선으로 갈라 맨 아래에 둔다. */}
          {node.id === firstExtra && <div aria-hidden="true" className="mx-1 my-1 border-t" />}
          <button id={`folder-${positions.get(node.id)}`} role="treeitem" aria-level={node.depth + 1} aria-selected={selected === node.id} aria-expanded={parent ? open.has(node.id) : undefined} tabIndex={-1}
            className={row({ selected: selected === node.id })} style={{ '--folder-depth': node.depth } as CSSProperties} title={node.path}
            onClick={e => { choose(node.id, "click"); e.currentTarget.closest<HTMLElement>('[role="tree"]')?.focus() }} onDoubleClick={() => { if (parent) toggle(node) }}>
            <span aria-hidden="true" data-slot="folder-toggle" className="flex h-full w-5 shrink-0 items-center justify-center"
              onClick={parent ? e => { e.stopPropagation(); toggle(node) } : undefined} onDoubleClick={parent ? e => e.stopPropagation() : undefined}>
              {parent && (open.has(node.id) ? <ChevronDown className="size-3" /> : <ChevronRight className="size-3" />)}
            </span>
            <Icon aria-hidden="true" className="mr-1 size-3.5 shrink-0" />
            <span className="min-w-0 flex-1 truncate">{node.name}</span>
            {(node.kind !== 'all' || total !== null) && <span className="ml-1 shrink-0 tabular-nums">{node.count}</span>}
          </button>
        </Fragment>
      })}
    </div>
  </aside>
    {/* 폭 조절 경계선. 패널과 격자 사이 틈(0.5rem)에 겹쳐 놓여 자리를 차지하지 않는다. 끌거나 ←/→로 바꾸고 Enter로 기본 폭으로 되돌린다. */}
    <div role="separator" aria-orientation="vertical" aria-label="폴더 패널 폭" aria-valuenow={width} aria-valuemin={folderPanelWidth.min} aria-valuemax={folderPanelWidth.max}
      title="끌어서 폴더 패널 폭 조절 (←/→, Enter는 기본 폭)" tabIndex={0} className="-mx-2 w-2 shrink-0 cursor-col-resize touch-none rounded-full hover:bg-border active:bg-ring"
      onPointerDown={resizeStart} onPointerMove={resizeMove} onPointerUp={resizeEnd} onPointerCancel={resizeEnd} onKeyDown={resizeKey} />
  </>
}

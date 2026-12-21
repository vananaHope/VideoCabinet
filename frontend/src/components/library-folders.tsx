import { Fragment, useEffect, useMemo, useRef, useState, type ChangeEvent, type KeyboardEvent, type CSSProperties, type MouseEvent, type PointerEvent } from "react"
import { KeyHints } from "@/components/key-hints"
import { FolderMenuItems } from "@/components/folder-menu"
import { openKeyboardMenu } from "@/components/library-grid"
import { ContextMenu, ContextMenuContent, ContextMenuTrigger } from "@/components/ui/context-menu"
import { ChevronDown, ChevronRight, FilePlus, FileX, Folder, Library } from "lucide-react"
import { cva } from "class-variance-authority"
import { selectableItem } from "@/components/ui/selectable-item"
import { folderPanelWidth, type LibraryFolder, type LibraryFolderAction, type LibraryFolderResume } from "@/bridge-types"
import { menuKeyRow, type KeyGuideRow } from "@/lib/key-guide"
import { ALL_VIDEOS, expandSubtree, folderTrail, isExpanded } from "@/lib/library-folders"
import { findTyped, typedKey, typedRepeat } from "@/lib/type-ahead"

// 아래 keyDown과 같은 키. 키 안내 '지금 화면'에 보인다.
export const folderKeyRows: readonly KeyGuideRow[] = [
  { keys: ["↑ ↓", "Home", "End"], label: "폴더 선택" },
  { keys: ["←"], label: "접기 · 상위 폴더로" },
  { keys: ["→"], label: "펴기 · 하위 폴더로" },
  { keys: ["글자"], label: "그 이름으로 시작하는 폴더로 (한글도 됨)" },
  { keys: ["Enter", "Tab"], label: "영상 격자로 이동" },
  { ...menuKeyRow, label: "폴더 메뉴 열기 (우클릭과 같음)" },
]

// 모든 행은 화살표 자리 + 아이콘 + 이름 + 영상 수다. 화살표 자리는 행 높이만큼 길어 누르기 쉽다.
const row = cva("folder-tree-row flex h-8 w-full min-w-0 items-center rounded-md pr-2 text-left text-label", {
  variants: {
    selected: { true: selectableItem({ selected: true }), false: selectableItem({ selected: false, tone: "quiet" }) },
    // 메뉴가 열려 있는 행. 고르지 않은 행에서 메뉴를 열면 호버와 같은 면으로 어느 폴더의 메뉴인지 보인다.
    menu: { true: "", false: "" },
  },
  // 쉬는 글자색(text-muted-foreground)보다 뒤에 오도록 상태 변형(data-[menu])으로 건다.
  compoundVariants: [{ selected: false, menu: true, class: "data-[menu=open]:bg-muted data-[menu=open]:text-foreground" }],
  defaultVariants: { menu: false },
})
// 트리가 키를 받고 있을 때의 초점 윤곽선. 초점은 숨은 입력란이 갖고 있어 전역 :focus-visible 규칙이 트리에 닿지 않는다.
const tree = cva("min-h-0 flex-1 overflow-x-hidden overflow-y-auto rounded-md", {
  variants: { ring: { true: "outline-2 outline-offset-2 outline-ring", false: "outline-hidden" } },
})
const folderHints = [{ keys: ["↑", "↓"], label: "이동" }, { keys: ["←", "→"], label: "접기/펴기" }, { keys: ["글자"], label: "이름으로 찾기" }, { keys: ["Enter", "Tab"], label: "영상 격자" }] as const
const icons = { all: Library, folder: Folder, direct: FilePlus, missing: FileX } as const
// 폭 조절 키 한 번에 바뀌는 폭(rem).
const WIDTH_STEP = 0.5
// 글자로 찾기에서 이만큼(ms) 치지 않으면 친 글자를 잊고 다음 글자부터 새로 찾는다.
const TYPED_RESET = 1000

const rootSize = () => parseFloat(getComputedStyle(document.documentElement).fontSize)
/** 지금 넓힐 수 있는 폭(rem). 격자에 카드 한 열이 남는 데까지다. */
function widthLimit(panel: HTMLElement) {
  const room = document.getElementById("library-grid")?.parentElement
  // 격자 자리의 기준 폭(flex-basis)이 카드 한 열이다(index.css의 library-grid-room).
  const spare = room ? room.getBoundingClientRect().width - (parseFloat(getComputedStyle(room).flexBasis) || 0) : 0
  return Math.min(folderPanelWidth.max, Math.max(folderPanelWidth.min, (panel.getBoundingClientRect().width + Math.max(0, spare)) / rootSize()))
}
const clampWidth = (width: number, limit: number) => Math.round(Math.min(limit, Math.max(folderPanelWidth.min, width)) * 100) / 100

export function LibraryFolders({ folders, total, selected, toggledIds, width, scanning, resumes, onNavigate, onToggle, onKeysEnd, onResize, onFolderAction, onResumeFolder }: {
  folders: LibraryFolder[]
  /** 영상 전체 행에 보일 등록 영상 수. 첫 데이터 전에는 없다. */
  total: number | null
  selected: string
  /** 기본 펼침과 반대로 둔 폴더(lib/library-folders.ts의 isExpanded). */
  toggledIds: string[]
  /** 패널 폭(rem). */
  width: number
  /** 검사 중인지. 그동안 "이 폴더 다시 검사"는 고를 수 없다. */
  scanning: boolean
  /** 폴더 메뉴에서 고른 작업(Windows 탐색기에서 열기·위치 복사·이 폴더 다시 검사). */
  onFolderAction: (name: LibraryFolderAction, folder: string) => void
  /** 폴더마다 바로 이어 보거나 다음으로 볼 영상. 있는 폴더의 메뉴 맨 위에 그 재생이 놓인다. */
  resumes: ReadonlyMap<string, LibraryFolderResume>
  onResumeFolder: (folder: string) => void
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
  const trailNodes = useMemo(() => folderTrail(folders, selected), [folders, selected])
  const trail = useMemo(() => new Set(trailNodes.map(node => node.id)), [trailNodes])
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
  // 그 폴더와 그 아래를 모두 펴거나 접는다(영상 전체면 트리 전체). 접어서 고른 폴더가 가려지면 화살표로 접을 때처럼
  // 남아 보이는 가장 가까운 상위 폴더로 옮겨 간다.
  function expandAll(node: LibraryFolder, expand: boolean) {
    const next = expandSubtree(folders, toggledIds, node.id, expand)
    const hides = !expand && selected !== node.id && (node.kind === 'all' ? trailNodes.length > 1 : trail.has(node.id))
    if (hides) onNavigate(node.kind === 'all' ? trailNodes[0].id : node.id, "click", next)
    else if (next.length !== toggled.size || next.some(id => !toggled.has(id))) onToggle(next)
  }

  // 폴더 메뉴. 트리 전체가 메뉴 하나를 쓰고, 연 자리의 행(메뉴 키는 고른 행)이 그 메뉴의 폴더다.
  // 메뉴는 폴더를 옮기지 않는다. 고르지 않은 폴더도 그 자리에서 열고 복사하고 다시 검사할 수 있다.
  const [menu, setMenu] = useState<{ id: string; open: boolean }>({ id: ALL_VIDEOS, open: false })
  const menuNode = all.find(node => node.id === menu.id)
  // 위치로 만든 폴더에는 열기·복사·다시 검사가, 하위 폴더가 있는 폴더와 영상 전체에는 모두 펴기·접기가 있다. 직접 추가·파일 없음에는 메뉴가 없다.
  const expandable = (node: LibraryFolder) => node.kind === 'all' ? parents.size > 0 : parents.has(node.id)
  function menuRow(event: { target: EventTarget }) {
    const element = (event.target as Element).closest<HTMLElement>('[role="treeitem"]')
    const node = element ? all[Number(element.id.slice("folder-".length))] : undefined
    return node && (node.kind === 'folder' || expandable(node)) ? node : undefined
  }
  function menuTarget(event: MouseEvent<HTMLDivElement>) {
    const node = menuRow(event)
    // 기본 동작을 막으면 메뉴가 열리지 않는다.
    if (!node) event.preventDefault()
    else setMenu({ id: node.id, open: true })
  }
  // 터치·펜으로 길게 누르면 contextmenu 이벤트 없이 메뉴가 바로 열린다. 누를 때 그 행을 메뉴의 폴더로 잡아 두고,
  // 메뉴가 없는 행이면 기본 동작을 막아 길게 누르기를 시작하지 않게 한다.
  function menuTouchTarget(event: PointerEvent<HTMLDivElement>) {
    if (event.pointerType === "mouse") return
    const node = menuRow(event)
    if (!node) event.preventDefault()
    else setMenu({ id: node.id, open: false })
  }

  // 글자로 찾기. 한글 조합을 받으려면 입력란이 초점을 가져야 해서, 트리 대신 보이지 않는 입력란이 초점과 키를 받는다.
  // 입력란의 값이 지금까지 친 글자다. 한동안 치지 않으면 잊고 다음 글자부터 새로 찾는다.
  // 한글 입력기는 마지막 글자를 다음 키가 올 때까지 조합 중으로 쥐고 있다. 조합 중에 입력란을 비우면 입력기가 쥔 글자와 어긋나므로,
  // 그때는 지금까지 친 길이(skip)만 적어 두고 그 뒤에 친 것만 읽는다. 입력란은 조합이 끝난 뒤에 비운다.
  const find = useRef<HTMLInputElement>(null)
  const typed = useRef({ key: "", skip: 0, timer: 0, composing: false, settling: false, folderByLetter: new Map<string, string>(), lastFolder: undefined as string | undefined, shrunk: undefined as { tail: string; letter?: string; folder: string } | undefined })
  function forgetTyped() {
    const state = typed.current, input = find.current
    window.clearTimeout(state.timer)
    state.key = ""
    state.folderByLetter.clear()
    state.lastFolder = undefined
    state.shrunk = undefined
    if (!input) return
    if (state.composing) state.skip = typedKey(input.value).length
    else { state.skip = 0; input.value = "" }
  }
  function forgetTypedLater() {
    window.clearTimeout(typed.current.timer)
    typed.current.timer = window.setTimeout(() => {
      const state = typed.current, input = find.current
      forgetTyped()
      // 조합이 열려 있으면 초점을 잠깐 뗐다 돌려 조합을 끝낸다. 보이지 않는 입력란에 조합이 남아 있으면 조합 중에는 받지 않는 키
      // (키 안내 F1 등)가 까닭 없이 먹지 않는다. 조합이 끝나면 onCompositionEnd가 이 타이머를 다시 걸어 입력란을 비운다.
      if (!state.composing || !input || document.activeElement !== input) return
      state.settling = true
      input.blur()
      input.focus({ preventScroll: true })
      state.settling = false
    }, TYPED_RESET)
  }
  useEffect(() => { const state = typed.current; return () => window.clearTimeout(state.timer) }, [])
  function typedChange(event: ChangeEvent<HTMLInputElement>) {
    const state = typed.current
    const all = typedKey(event.currentTarget.value)
    // 잊은 글자까지 지웠으면 건너뛸 길이도 줄인다.
    state.skip = Math.min(state.skip, all.length)
    const key = all.slice(state.skip).trimStart()
    // 글자가 늘었을 때만 찾는다. 지우거나 조합이 확정되어 값이 그대로일 때는 옮기지 않는다.
    const grew = key.length > state.key.length
    const before = state.key
    state.key = key
    forgetTypedLater()
    const repeat = typedRepeat(key)
    // 한글 입력기는 다음 음절로 넘어가며 조합 중인 값을 줄였다 늘릴 수 있어서("각" → "가" → "가가"), 값이 줄었다고 지운 것으로 보지 않는다.
    let deleted = (event.nativeEvent as InputEvent).inputType?.startsWith("delete") ?? false
    let base = repeat ? selected : undefined, baseLetter = repeat?.letter
    // 조합 중 Backspace는 insertCompositionText로 오기도 한다. 줄었다가 늘 때 줄어든 낱자를 다시 치지 않았으면 다른 글자를 지우고 새로 친 것이다.
    const shrunk = state.shrunk
    if (!deleted && key.length < before.length && before.startsWith(key)) state.shrunk = { tail: before.slice(key.length), letter: typedRepeat(key)?.letter, folder: selected }
    else if (grew || !key) state.shrunk = undefined
    if (!deleted && grew && shrunk && key.startsWith(before) && !key.slice(before.length).startsWith(shrunk.tail)) {
      deleted = true
      base = shrunk.letter ? shrunk.folder : undefined
      baseLetter = shrunk.letter
    }
    if (deleted || !key) {
      state.folderByLetter.clear()
      if (baseLetter && base) state.folderByLetter.set(baseLetter, base)
      state.lastFolder = base ?? selected
    }
    if (!grew) return
    // 같은 음절을 거듭 칠 때는 다음 음절을 치는 도중의 조합 글자("가가"가 되기 전의 "각")가 그 글자로 시작하는 폴더로 옮겨 놓았을 수 있다.
    const movedElsewhere = state.lastFolder !== selected
    if (movedElsewhere) state.folderByLetter.clear()
    const from = (repeat && repeat.times > 1 ? state.folderByLetter.get(repeat.letter) : undefined) ?? selected
    const index = findTyped(visible.map(node => node.name), key, visible.findIndex(node => node.id === from))
    state.lastFolder = index >= 0 ? visible[index].id : selected
    if (repeat) state.folderByLetter.set(repeat.letter, state.lastFolder)
    if (state.lastFolder !== selected) choose(state.lastFolder, "keys")
  }
  // 초점 윤곽선은 키로 들어왔거나 키를 누른 뒤에만 보인다(입력란은 눌러서 초점을 받아도 :focus-visible이라 직접 가린다).
  // 초점이 들어올 때 마지막 조작이 키였는지는 패널 밖의 조작(Tab으로 들어옴, 메뉴에서 눌러 고름)까지 알아야 해서 문서에서 듣는다.
  const [focus, setFocus] = useState({ within: false, keys: false })
  const byKeys = useRef(false)
  useEffect(() => {
    const keys = () => { byKeys.current = true }
    const pointer = () => { byKeys.current = false }
    document.addEventListener("keydown", keys, true)
    document.addEventListener("pointerdown", pointer, true)
    return () => { document.removeEventListener("keydown", keys, true); document.removeEventListener("pointerdown", pointer, true) }
  }, [])
  // 폴더 메뉴는 React에서는 이 패널의 자식이라 메뉴 안의 키·초점 이벤트도 여기로 올라온다. 화면에서 패널 안인 것만 받는다.
  const inPanel = (event: { currentTarget: HTMLElement; target: EventTarget }) => event.currentTarget.contains(event.target as Node)

  function keyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (!inPanel(event)) return
    if (!focus.keys) setFocus(state => ({ ...state, keys: true }))
    if (openKeyboardMenu(event, document.getElementById(`folder-${positions.get(selected)}`))) return
    // 한글 조합 중이어도 아래 키는 받는다. 입력란이 보이지 않아 조합을 끝내려고 한 번 더 누를 까닭이 없다(입력기가 먹는 키는 key가 "Process"로 와서 걸리지 않는다).
    if (event.altKey || event.ctrlKey || event.metaKey) return
    const index = Math.max(0, visible.findIndex(node => node.id === selected))
    const node = visible[index]
    if (['ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight', 'Home', 'End', 'PageDown', 'PageUp', 'Enter', 'Tab', 'Escape'].includes(event.key)) forgetTyped()
    if (event.key === 'PageDown' || event.key === 'PageUp') {
      // 초점이 트리 밖의 입력란에 있어 브라우저가 대신 넘겨 주지 않는다. 고른 폴더는 그대로 두고 트리만 한 쪽씩 넘긴다.
      event.preventDefault()
      const list = document.getElementById('library-folders')
      list?.scrollBy({ top: (event.key === 'PageDown' ? 1 : -1) * list.clientHeight })
      return
    }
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
    <h2 className="text-label-strong">폴더</h2>
    <KeyHints wrap label="폴더 패널 키" items={folderHints} />
    <div className="relative flex min-h-0 flex-1 flex-col" onKeyDown={keyDown}
      onPointerDownCapture={event => { if (inPanel(event)) setFocus(state => ({ ...state, keys: false })) }}
      onFocus={event => { if (inPanel(event) && !typed.current.settling) setFocus(state => ({ within: true, keys: state.within ? state.keys : byKeys.current })) }}
      onBlur={event => { if (!inPanel(event) || typed.current.settling || event.currentTarget.contains(event.relatedTarget)) return; setFocus({ within: false, keys: false }); forgetTyped(); onKeysEnd() }}>
      {/* 고른 폴더는 이 입력란의 aria-activedescendant로 알린다(트리는 초점을 받지 않는다). role은 두지 않는다. combobox로 두면 페이지의 Alt+방향키가 열린 목록으로 보고 받지 않는다. */}
      {/* 글자로 찾기의 입력란. 보이지 않고 눌리지 않으며 Tab 자리는 트리의 자리다. 방향키 등 다른 키는 위 keyDown이 받는다. */}
      <input ref={find} id="library-folder-find" type="text" aria-label="폴더 이름으로 찾기" aria-controls="library-folders" aria-activedescendant={`folder-${positions.get(selected)}`}
        autoComplete="off" autoCorrect="off" spellCheck={false} className="pointer-events-none absolute top-0 left-0 size-px opacity-0"
        onChange={typedChange} onCompositionStart={() => { typed.current.composing = true }} onCompositionEnd={() => { typed.current.composing = false; forgetTypedLater() }} />
      <ContextMenu onOpenChange={open => setMenu(state => ({ ...state, open }))}>
      <ContextMenuTrigger asChild onContextMenu={menuTarget} onPointerDown={menuTouchTarget}>
    <div id="library-folders" role="tree" aria-label="라이브러리 폴더" tabIndex={-1}
      onFocus={() => find.current?.focus({ preventScroll: true })} className={tree({ ring: focus.within && focus.keys })}>
      {visible.map(node => {
        const Icon = icons[node.kind as keyof typeof icons] ?? Folder
        const parent = parents.has(node.id)
        return <Fragment key={node.id}>
          {/* 직접 추가·파일 없음은 위치로 만든 폴더가 아니라서 선으로 갈라 맨 아래에 둔다. */}
          {node.id === firstExtra && <div aria-hidden="true" className="mx-1 my-1 border-t" />}
          <button id={`folder-${positions.get(node.id)}`} role="treeitem" aria-level={node.depth + 1} aria-selected={selected === node.id} aria-expanded={parent ? open.has(node.id) : undefined} tabIndex={-1}
            data-menu={menu.open && menu.id === node.id ? "open" : undefined} className={row({ selected: selected === node.id, menu: menu.open && menu.id === node.id })} style={{ '--folder-depth': node.depth } as CSSProperties} title={node.path}
            onClick={() => { choose(node.id, "click"); find.current?.focus({ preventScroll: true }) }} onDoubleClick={() => { if (parent) toggle(node) }}>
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
      </ContextMenuTrigger>
      <ContextMenuContent>
        {menuNode && <FolderMenuItems folder={menuNode.id} disk={menuNode.kind === 'folder'} scanning={scanning} resume={resumes.get(menuNode.id)} onAction={onFolderAction} onResume={onResumeFolder}
          onExpandAll={expandable(menuNode) ? expand => expandAll(menuNode, expand) : undefined} />}
      </ContextMenuContent>
      </ContextMenu>
    </div>
  </aside>
    {/* 폭 조절 경계선. 패널과 격자 사이 틈(0.5rem)에 겹쳐 놓여 자리를 차지하지 않는다. 끌거나 ←/→로 바꾸고 Enter로 기본 폭으로 되돌린다. */}
    <div role="separator" aria-orientation="vertical" aria-label="폴더 패널 폭" aria-valuenow={width} aria-valuemin={folderPanelWidth.min} aria-valuemax={folderPanelWidth.max}
      title="끌어서 폴더 패널 폭 조절 (←/→, Enter는 기본 폭)" tabIndex={0} className="-mx-2 w-2 shrink-0 cursor-col-resize touch-none rounded-full hover:bg-border active:bg-ring"
      onPointerDown={resizeStart} onPointerMove={resizeMove} onPointerUp={resizeEnd} onPointerCancel={resizeEnd} onKeyDown={resizeKey} />
  </>
}

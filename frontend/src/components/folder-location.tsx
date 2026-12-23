import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react"
import { ArrowLeft, ArrowRight, ArrowUp, ChevronRight, Ellipsis } from "lucide-react"
import { cva } from "class-variance-authority"
import { Button } from "@/components/ui/button"
import { Switch } from "@/components/ui/switch"
import { selectableItem } from "@/components/ui/selectable-item"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import type { LibraryFolder } from "@/bridge-types"
import type { KeyGuideRow } from "@/lib/key-guide"
import { ALL_VIDEOS } from "@/lib/library-folders"

// LibraryPage의 페이지 키와 같은 키. 키 안내 '지금 화면'에 보인다.
export const locationKeyRows: readonly KeyGuideRow[] = [
  { keys: ["Alt+←"], label: "뒤로" },
  { keys: ["Alt+→"], label: "앞으로" },
  { keys: ["Alt+↑"], label: "상위 폴더로" },
]

// 상위 폴더는 누르면 그 폴더로 가는 조용한 단추이고, 지금 폴더만 강조 글자다.
// list는 폴더 이름 뒤의 ›다. 누르면 그 폴더의 하위 폴더 목록이 열린다. 열려 있는 동안에는 아래를 가리킨다.
const crumbButton = cva(["inline-flex h-6 shrink-0 items-center rounded-md text-label whitespace-nowrap transition-colors disabled:pointer-events-none disabled:opacity-50",
  selectableItem({ selected: false, tone: "quiet" })], {
  variants: { kind: { name: "px-2", list: "w-4 justify-center data-[state=open]:bg-muted data-[state=open]:text-foreground [&>svg]:size-3 data-[state=open]:[&>svg]:rotate-90" } },
  defaultVariants: { kind: "name" },
})

export type Crumb = Pick<LibraryFolder, "id" | "name" | "path">
const root: Crumb = { id: ALL_VIDEOS, name: "영상 전체", path: "영상 전체" }
const noFolders: readonly LibraryFolder[] = []

/** 폴더 이름 뒤의 ›. 그 폴더의 하위 폴더 목록을 열어 바로 옮겨 간다. 지금 길 위의 폴더는 굵게 보인다. */
function Subfolders({ of, items, onPath, disabled, onPick, onCloseAutoFocus }: {
  of: Crumb; items: readonly LibraryFolder[]; onPath?: string; disabled?: boolean; onPick: (id: string) => void; onCloseAutoFocus: (event: Event) => void
}) {
  return <DropdownMenu>
    <DropdownMenuTrigger asChild><button type="button" aria-label={`${of.name}의 하위 폴더`} title={`${of.name}의 하위 폴더`} disabled={disabled} className={crumbButton({ kind: "list" })}><ChevronRight aria-hidden="true" /></button></DropdownMenuTrigger>
    <DropdownMenuContent align="start" onCloseAutoFocus={onCloseAutoFocus}>
      {items.map(item => <DropdownMenuItem key={item.id} title={item.path} aria-current={item.id === onPath || undefined} onSelect={() => onPick(item.id)}>{item.name}</DropdownMenuItem>)}
    </DropdownMenuContent>
  </DropdownMenu>
}

/**
 * 폴더 위치 줄. 지금 보는 폴더까지의 길과 뒤로·앞으로·상위 폴더 단추다. 폴더 패널을 닫아도, 폴더를 고르지 않아도 같은 높이로 남는다.
 * 길이 길면 앞쪽 폴더부터 "…" 메뉴로 접고 마지막 폴더는 늘 보인다. 마지막 폴더 이름만으로도 넘치면 그 이름을 줄여 쓴다.
 * 폴더 이름 뒤의 ›는 그 폴더의 하위 폴더 목록을 여는 단추다. 지금 폴더에 하위 폴더가 있으면 그 뒤에도 ›가 붙는다.
 */
export function FolderLocation({ trail, folders = noFolders, disabled, canBack, canForward, onBack, onForward, onNavigate, subfolders = null, onSubfolders, onClearQuery }: {
  /** 맨 위 폴더부터 고른 폴더까지의 길. 비어 있으면 영상 전체다. */
  trail: readonly Crumb[]
  /** 폴더 패널과 같은 순서의 모든 폴더. ›의 하위 폴더 목록에 쓴다. 첫 데이터 전에는 비어 있어 지금 폴더 뒤의 ›가 없다. */
  folders?: readonly LibraryFolder[]
  disabled?: boolean
  canBack: boolean
  canForward: boolean
  onBack: () => void
  onForward: () => void
  onNavigate: (id: string) => void
  /**
   * "하위 폴더 포함". 하위 폴더가 있을 수 있는 폴더에서만 보인다(영상 전체와 직접 추가·파일 없음에서는 null).
   * included는 기억해 둔 켜고 끄기 값이다. searching이면 검색어가 있어 하위 폴더까지 찾는 중이라, 켜진 채 잠기고 기억해 둔 값은 바뀌지 않는다.
   */
  subfolders?: { included: boolean; searching: boolean } | null
  onSubfolders?: (included: boolean) => void
  onClearQuery?: () => void
}) {
  const crumbs = [root, ...trail]
  const key = crumbs.map(crumb => crumb.id).join("\n")
  // 접은 앞쪽 폴더 수. 길이나 줄 폭이 바뀌면 다 편 상태에서 다시 잰다.
  const [fit, setFit] = useState({ key, hidden: 0 })
  const hidden = fit.key === key ? fit.hidden : 0
  const list = useRef<HTMLOListElement>(null)
  const current = useRef<HTMLSpanElement>(null)
  const picked = useRef(false)
  const toggle = useRef<HTMLButtonElement>(null)
  // 누른 단추가 사라지거나(위쪽 폴더 이름, "…" 메뉴) 더 갈 곳이 없어 꺼지면 초점이 페이지 밖으로 떨어진다.
  // 그때는 지금 폴더 이름으로 옮겨 Tab 자리와 이 줄의 키(Alt+←·→·↑)가 이어지게 한다.
  const holdFocus = () => current.current?.focus({ preventScroll: true })
  // 이 줄에서 마지막으로 초점을 가졌던 요소. 초점이 다른 곳으로 옮겨 가면 잊는다(꺼져서 초점을 잃을 때는 옮겨 갈 곳이 없다).
  const focused = useRef<Element | null>(null)
  useLayoutEffect(() => {
    const was = focused.current
    if (was instanceof HTMLButtonElement && was.disabled && (document.activeElement === was || document.activeElement === document.body)) holdFocus()
  })
  useLayoutEffect(() => {
    const label = current.current
    if (label && label.scrollWidth > label.clientWidth && hidden < crumbs.length - 1) setFit({ key, hidden: hidden + 1 })
  })
  useEffect(() => {
    const element = list.current
    if (!element) return
    // 다시 재는 일은 다음 프레임으로 미룬다. 관찰 콜백 안에서 배치를 바꾸면 브라우저가 "ResizeObserver loop" 오류를 낸다.
    let frame = 0
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(frame)
      // 접은 것이 없어도 새로 잰다. 줄이 좁아져 처음으로 넘칠 때도 여기서만 알 수 있다.
      frame = requestAnimationFrame(() => setFit({ key: "", hidden: 0 }))
    })
    observer.observe(element)
    return () => { cancelAnimationFrame(frame); observer.disconnect() }
  }, [])
  const parent = crumbs[crumbs.length - 2]
  const last = crumbs[crumbs.length - 1]
  const children = useMemo(() => {
    const byParent = new Map<string, LibraryFolder[]>()
    for (const node of folders) byParent.set(node.parent, [...byParent.get(node.parent) ?? [], node])
    return byParent
  }, [folders])
  // 메뉴에서 고르면 누른 단추가 사라질 수 있다(길이 바뀐다). 그때는 초점을 지금 폴더 이름으로 옮긴다.
  const pick = (id: string) => { picked.current = true; onNavigate(id) }
  const afterPick = (event: Event) => {
    if (!picked.current) return
    picked.current = false
    event.preventDefault()
    holdFocus()
  }
  // crumbs[index] 뒤의 ›. 첫 데이터 전에는 폴더를 몰라 누를 수 없는 채로 자리만 지킨다.
  const listAfter = (index: number) => <Subfolders of={crumbs[index]} items={children.get(crumbs[index].id) ?? noFolders} onPath={crumbs[index + 1]?.id}
    disabled={disabled || !children.has(crumbs[index].id)} onPick={pick} onCloseAutoFocus={afterPick} />
  return <nav aria-label="폴더 위치" onFocus={event => { focused.current = event.target }} onBlur={event => { if (event.relatedTarget) focused.current = null }} className="flex h-8 shrink-0 items-center gap-1">
    <Button size="icon-sm" variant="ghost" aria-label="뒤로" title="뒤로 (Alt+←)" disabled={disabled || !canBack} onClick={onBack}><ArrowLeft /></Button>
    <Button size="icon-sm" variant="ghost" aria-label="앞으로" title="앞으로 (Alt+→)" disabled={disabled || !canForward} onClick={onForward}><ArrowRight /></Button>
    <Button size="icon-sm" variant="ghost" aria-label="상위 폴더" title="상위 폴더 (Alt+↑)" disabled={disabled || !parent} onClick={() => { if (parent) onNavigate(parent.id) }}><ArrowUp /></Button>
    <ol ref={list} className="ml-1 flex min-w-0 flex-1 items-center gap-0.5">
      {hidden > 0 && <li className="flex shrink-0 items-center gap-0.5">
        <DropdownMenu>
          <DropdownMenuTrigger asChild><Button size="icon-xs" variant="ghost" aria-label="접힌 상위 폴더" title="접힌 상위 폴더" disabled={disabled}><Ellipsis /></Button></DropdownMenuTrigger>
          <DropdownMenuContent align="start" onCloseAutoFocus={afterPick}>
            {crumbs.slice(0, hidden).map(crumb => <DropdownMenuItem key={crumb.id} title={crumb.path} onSelect={() => pick(crumb.id)}>{crumb.name}</DropdownMenuItem>)}
          </DropdownMenuContent>
        </DropdownMenu>
        {/* 접힌 마지막 폴더 뒤의 ›다. 바로 뒤에 보이는 폴더와 나란한 폴더들이 열린다. */}
        {listAfter(hidden - 1)}
      </li>}
      {crumbs.slice(hidden, -1).map((crumb, index) => <li key={crumb.id} className="flex shrink-0 items-center gap-0.5">
        <button type="button" title={crumb.path} disabled={disabled} onClick={() => { holdFocus(); onNavigate(crumb.id) }} className={crumbButton()}>{crumb.name}</button>
        {listAfter(hidden + index)}
      </li>)}
      <li className="flex min-w-0 items-center gap-0.5">
        <span ref={current} tabIndex={-1} aria-current="location" title={last.path} className="min-w-0 truncate rounded-sm px-2 text-label-strong">{last.name}</span>
        {children.has(last.id) && listAfter(crumbs.length - 1)}
      </li>
    </ol>
    {/* 켜면 하위 폴더의 영상까지 한데, 끄면 하위 폴더는 폴더 카드로 보인다. 잠긴 동안에도 초점은 받을 수 있게 aria-disabled로 잠근다. */}
    {subfolders && <div className="flex shrink-0 items-center gap-2 pl-2">
      {subfolders.searching && <>
        <span className="text-label text-muted-foreground">하위 폴더까지 찾는 중</span>
        {/* 누르면 이 단추가 사라지므로 초점을 풀린 "하위 폴더 포함"으로 옮긴다. */}
        <Button size="xs" variant="ghost" disabled={disabled} onClick={() => { toggle.current?.focus({ preventScroll: true }); onClearQuery?.() }}>검색어 지우기</Button>
      </>}
      <Switch ref={toggle} id="library-include-subfolders" checked={subfolders.searching || subfolders.included} disabled={disabled} aria-disabled={subfolders.searching || undefined}
        title={subfolders.searching ? "검색어가 있는 동안에는 하위 폴더까지 찾습니다" : undefined}
        onCheckedChange={included => { if (!subfolders.searching) onSubfolders?.(included) }} />
      <label htmlFor="library-include-subfolders" className="text-label whitespace-nowrap">하위 폴더 포함</label>
    </div>}
  </nav>
}

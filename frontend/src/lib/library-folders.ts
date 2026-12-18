import type { LibraryFolder } from "@/bridge-types"

/** 고른 폴더가 없는 상태(영상 전체)의 폴더 ID. */
export const ALL_VIDEOS = ""

/** 폴더 위치 줄과 뒤로·앞으로 기록의 한 칸. 그 폴더를 떠날 때 보던 자리와 고른 카드를 함께 적어 둔다. */
export interface FolderStop {
  folder: string
  top: number
  selectedId: number | null
}

/** 뒤로·앞으로 기록. 앱을 끄면 지워진다. 검색어·필터는 담지 않는다. */
export interface FolderHistory {
  stops: readonly FolderStop[]
  index: number
}

export const emptyFolderHistory: FolderHistory = { stops: [], index: -1 }

/** 기본 펼침은 감시 폴더(맨 위 폴더)만이다. toggled에 든 폴더는 그 반대다. */
export function isExpanded(node: Pick<LibraryFolder, "id" | "depth">, toggled: ReadonlySet<string>) {
  return (node.depth === 0) !== toggled.has(node.id)
}

/** 맨 위 폴더부터 그 폴더까지의 길. 영상 전체이거나 없는 폴더면 비어 있다. */
export function folderTrail(folders: readonly LibraryFolder[], id: string): LibraryFolder[] {
  const byId = new Map(folders.map(node => [node.id, node]))
  const trail: LibraryFolder[] = []
  for (let node = byId.get(id); node; node = node.parent ? byId.get(node.parent) : undefined) trail.unshift(node)
  return trail
}

/** 그 폴더가 트리에 보이도록 상위 폴더를 모두 펼친 toggled. 이미 보이면 받은 배열을 그대로 돌려준다. */
export function revealFolder(folders: readonly LibraryFolder[], toggled: readonly string[], id: string): string[] {
  const next = new Set(toggled)
  let changed = false
  for (const node of folderTrail(folders, id).slice(0, -1)) {
    if (isExpanded(node, next)) continue
    changed = true
    if (next.has(node.id)) next.delete(node.id)
    else next.add(node.id)
  }
  return changed ? [...next] : [...toggled]
}

/**
 * 기록에서 방향(-1 뒤로, 1 앞으로)으로 갈 수 있는 가장 가까운 칸. 사라진 폴더는 건너뛴다. 갈 곳이 없으면 -1이다.
 */
export function folderHistoryTarget(history: FolderHistory, direction: -1 | 1, known: ReadonlySet<string>) {
  for (let index = history.index + direction; index >= 0 && index < history.stops.length; index += direction) {
    const { folder } = history.stops[index]
    if (folder === ALL_VIDEOS || known.has(folder)) return index
  }
  return -1
}

/**
 * 다른 폴더로 옮길 때의 새 기록. 지금 칸에 보던 자리를 적고 앞으로 기록은 버린다.
 * replace면 새 칸을 쌓지 않고 지금 칸을 바꾼다(방향키로 연달아 옮긴 것은 한 칸으로 친다).
 */
export function pushFolderStop(history: FolderHistory, here: FolderStop, folder: string, replace: boolean): FolderHistory {
  const stops = history.stops.length ? history.stops.slice(0, history.index + 1) : [here]
  const next: FolderStop = { folder, top: 0, selectedId: null }
  if (replace && stops.length > 1) stops[stops.length - 1] = next
  else { stops[stops.length - 1] = here; stops.push(next) }
  return { stops, index: stops.length - 1 }
}

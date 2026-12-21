import { folderResumeKinds, type LibraryFolder, type LibraryFolderResume } from "@/bridge-types"

/** 고른 폴더가 없는 상태(영상 전체)의 폴더 ID. */
export const ALL_VIDEOS = ""

/** 격자의 카드 하나. 영상 카드는 영상 ID(수), 폴더 카드는 폴더 ID(문자열)다. */
export type CardKey = number | string

/** 격자에 놓이는 순서의 카드. 폴더 카드가 영상보다 앞이다. */
export const cardKeys = (folderCards: readonly { id: string }[], ids: readonly number[]): readonly CardKey[] =>
  folderCards.length ? [...folderCards.map(card => card.id), ...ids] : ids

type Shown = { visibleIds: readonly number[]; folderCards: readonly { id: string }[] }
type Selected = { selectedId: number | null; selectedFolder: string | null }
/** 고른 카드. 고른 것은 영상 하나이거나 폴더 카드 하나다. */
export const selectedCard = (view: Selected): CardKey | null => view.selectedFolder ?? view.selectedId
/** 그 카드를 고른 상태. 영상을 고르면 폴더 카드 선택이 풀리고 그 반대도 같다. */
export const withSelectedCard = (key: CardKey | null): Selected =>
  typeof key === "string" ? { selectedId: null, selectedFolder: key } : { selectedId: key, selectedFolder: null }
/** 그 카드가 이 결과에 있는가. */
export const showsCard = (view: Shown, key: CardKey) =>
  typeof key === "string" ? view.folderCards.some(card => card.id === key) : view.visibleIds.includes(key)

/** 폴더에서 바로 재생하는 동작의 이름("이어보기" 또는 "다음 화"). */
export const folderResumeLabel = (resume: Pick<LibraryFolderResume, "kind">) => folderResumeKinds[resume.kind as keyof typeof folderResumeKinds]

/** 폴더 위치 줄과 뒤로·앞으로 기록의 한 칸. 그 폴더를 떠날 때 보던 자리와 고른 카드를 함께 적어 둔다. */
export interface FolderStop {
  folder: string
  top: number
  selected: CardKey | null
  /** 고른 카드가 보이고 있었으면 그 줄 위쪽이 격자 위쪽에서 떨어져 있던 거리. 열 수가 달라져도 그 카드를 같은 높이에 되살린다. */
  offset: number | null
}

/** 그 폴더에 처음 들어설 때의 칸. 맨 위에서 시작하고 고른 카드는 코어가 정한다(첫 카드). */
export const freshStop = (folder: string): FolderStop => ({ folder, top: 0, selected: null, offset: null })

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
 * 그 폴더와 그 아래의 폴더를 모두 펴거나(expand) 모두 접은 toggled. id가 영상 전체면 트리 전체다.
 * 하위 폴더가 없는 폴더는 펼침이 없어 건드리지 않는다. folders는 폴더 패널의 순서(상위 폴더 바로 뒤에 그 하위 폴더)다.
 */
export function expandSubtree(folders: readonly LibraryFolder[], toggled: readonly string[], id: string, expand: boolean): string[] {
  const start = id === ALL_VIDEOS ? 0 : folders.findIndex(node => node.id === id)
  if (start < 0) return [...toggled]
  const depth = id === ALL_VIDEOS ? -1 : folders[start].depth
  const parents = new Set(folders.map(node => node.parent))
  const next = new Set(toggled)
  for (let index = start; index < folders.length; index++) {
    const node = folders[index]
    if (index > start && node.depth <= depth) break
    if (!parents.has(node.id) || isExpanded(node, next) === expand) continue
    if (next.has(node.id)) next.delete(node.id)
    else next.add(node.id)
  }
  return [...next]
}

/**
 * 기록에서 방향(-1 뒤로, 1 앞으로)으로 갈 수 있는 가장 가까운 칸. 갈 곳이 없으면 -1이다.
 * 사라진 폴더는 건너뛴다. 지금 보는 폴더(current)와 같은 칸도 건너뛴다. 가도 달라지는 것이 없기 때문이다
 * (방향키로 돌아다니다 제자리로 왔거나, 보던 폴더가 사라져 상위 폴더로 옮겨진 경우).
 */
export function folderHistoryTarget(history: FolderHistory, direction: -1 | 1, known: ReadonlySet<string>, current: string) {
  for (let index = history.index + direction; index >= 0 && index < history.stops.length; index += direction) {
    const { folder } = history.stops[index]
    if (folder !== current && (folder === ALL_VIDEOS || known.has(folder))) return index
  }
  return -1
}

/**
 * 다른 폴더로 옮길 때의 새 기록. 지금 칸에 보던 자리를 적고 앞으로 기록은 버린다.
 * replace면 새 칸을 쌓지 않고 지금 칸을 바꾼다(방향키로 연달아 옮긴 것은 한 칸으로 친다).
 */
export function pushFolderStop(history: FolderHistory, here: FolderStop, folder: string, replace: boolean): FolderHistory {
  const stops = history.stops.length ? history.stops.slice(0, history.index + 1) : [here]
  const next = freshStop(folder)
  if (replace && stops.length > 1) {
    stops[stops.length - 1] = next
    // 방향키로 돌아다니다 떠난 폴더로 돌아왔으면 같은 폴더 칸을 둘 두지 않는다.
    if (stops[stops.length - 2].folder === folder) stops.pop()
  } else { stops[stops.length - 1] = here; stops.push(next) }
  return { stops, index: stops.length - 1 }
}

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent } from "react"
import { cva } from "class-variance-authority"
import { ArrowDownWideNarrow, ArrowUpNarrowWide, PanelLeftClose, PanelLeftOpen } from "lucide-react"
import { Input } from "@/components/ui/input"
import { LibraryChoice, LibraryFilters, LibraryFilterChips, clearLibraryFilters } from "@/components/library-filters"
import { LibraryFolders, folderKeyRows } from "@/components/library-folders"
import { FolderLocation, locationKeyRows } from "@/components/folder-location"
import { Button } from "@/components/ui/button"
import { NoticeStack } from "@/components/ui/notice"
import { PendingStatus } from "@/components/ui/pending-status"
import { LibraryGrid, gridKeyRows, shownCardOffset, type FirstLoad, type ScrollRequest } from "@/components/library-grid"
import type { HighlightSnapshot } from "@/components/highlight-panel"
import { DetailPanel } from "@/components/detail-panel"
import { RandomPlayButton } from "@/components/random-play-button"
import { RandomTagDialog } from "@/components/random-tag-dialog"
import { SuggestionBanner } from "@/components/suggestion-banner"
import { VideoFoldersDialog, type VideoFoldersChoice } from "@/components/video-folders-dialog"
import { connectBridge, getSnapshot, getDetails, request, type LibraryBridge, type Action } from "@/bridge"
import { folderGroups, libraryViewDefaults, type LibraryData, type LibraryEntryData, type LibraryFolderAction, type LibraryVideosData, type DetailsData, type HighlightData, type LibraryKeyBindingsData, type SuggestionOfferData, type LibraryViewOptions, type TagCandidatesData, type VideoData, type VideoFoldersData } from "@/bridge-types"
import type { KeyGuideGroup } from "@/lib/key-guide"
import { useLayoutChange } from "@/lib/layout-change"
import { useGenerationGuard } from "@/lib/generation"
import { focusPage, modalOpen } from "@/lib/page-focus"
import { entryData, startTabShown } from "@/lib/entry"
import { markFirstList } from "@/lib/startup-timing"
import { ALL_VIDEOS, cardKeys, emptyFolderHistory, folderHistoryTarget, folderTrail, freshStop, pushFolderStop, revealFolder, selectedCard, showsCard, withSelectedCard, type CardKey, type FolderStop } from "@/lib/library-folders"

// 이 화면에서만 쓰는 키. pages/index.ts의 pageKeyGuides에 등록해 키 안내 '지금 화면'에 보인다.
export const keyGuide: readonly KeyGuideGroup[] = [
  { title: "영상 격자", rows: gridKeyRows },
  { title: "폴더 위치 줄", rows: locationKeyRows },
  { title: "폴더 패널 (열었을 때)", rows: folderKeyRows },
  { title: "상세 패널", rows: [
    { keys: ["↑ ↓", "Home", "End"], label: "하이라이트 선택" },
    { keys: ["Enter"], label: "선택한 하이라이트부터 재생" },
    { keys: ["F2"], label: "하이라이트 편집" },
    { keys: ["Enter", "메뉴 키"], label: "태그 칩 메뉴 (이 태그에서 무작위 재생)" },
  ] },
]

/** 목록 데이터만 새 전체 상태로 바꾸고 보기 조건(결과·선택·검색어·칩)은 지금 화면의 것을 남긴다.
 * 이미 반영한 더 새 보기 응답이 있거나, 마지막으로 보낸 보기 요청의 응답을 기다리는 중일 때 쓴다. */
const keepView = (next: LibraryData) => (previous: LibraryData | null) =>
  previous && { ...next, visibleIds: previous.visibleIds, folderCards: previous.folderCards, folderResumes: previous.folderResumes, selectedId: previous.selectedId, selectedFolder: previous.selectedFolder, options: previous.options, chips: previous.chips }

/** 보기 응답과 전체 상태가 함께 담는, 격자에 보일 결과와 고른 카드. 폴더 카드는 영상과 한 응답에 와서 새 폴더의 카드와 옛 폴더의 영상이 섞이지 않는다. */
type ShownView = Pick<LibraryData, "visibleIds" | "folderCards" | "folderResumes" | "selectedId" | "selectedFolder">
// 고른 카드를 코어에 알린다. 영상이면 영상 선택, 폴더 카드면 폴더 선택, 없으면 선택 비우기다.
const sendSelection = (api: LibraryBridge, key: CardKey | null) =>
  request(reply => key === null ? api.clearSelection(reply) : typeof key === "string" ? api.selectFolder(key, reply) : api.select(key, reply))
/** 고른 폴더의 하위 폴더를 폴더 카드로 보이는 보기인가(코어의 shows_folder_cards와 같은 판정). 영상 전체와 직접 추가·파일 없음에는 폴더 카드가 없다. */
const hasSubfolderToggle = (options: LibraryViewOptions) => options.folder !== ALL_VIDEOS && !(options.folder in folderGroups)
const showsFolderCards = (options: LibraryViewOptions) => hasSubfolderToggle(options) && !options.include_subfolders && !options.query.trim()

/** 폴더를 옮겨 도착하는 칸. reveal은 고를 카드를 정해 들어서는 이동("폴더에서 보기")으로, 그 카드가 첫 화면 밖이면 보이는 데까지 내린다. */
type Arrival = FolderStop & { reveal?: boolean }

const sameOptions = (a: LibraryViewOptions, b: LibraryViewOptions) =>
  (Object.keys({ ...a, ...b }) as (keyof LibraryViewOptions)[]).every(key => JSON.stringify(a[key]) === JSON.stringify(b[key]))

// 셸이 첫 렌더 전에 넣어 준 저장된 보기 조건(#267). 첫 데이터 전의 툴바·칩 줄·폴더 패널·격자 자리 표시를 이것으로 그려
// 데이터가 와도 열 수와 첫 줄 위치가 그대로다.
const entry = entryData<LibraryEntryData>("library")
// 여닫기·펼침·폭처럼 결과를 바꾸지 않는 보기 조건. 이것만 바꾼 요청은 응답이 와도 보던 자리를 지킨다.
const LAYOUT_OPTIONS: readonly string[] = ["folders_open", "toggled_folders", "folder_panel_width"]
// 카드의 순서만 바꾸는 보기 조건. 폴더 카드가 있어도 이것을 바꾸면 지금처럼 맨 위에서 다시 본다.
const ORDER_OPTIONS: readonly string[] = ["sort", "descending"]
// 격자 자리. 폴더 패널이 넓어져도 카드 한 열은 남도록 카드 크기에 맞는 최소 폭을 가진다(index.css의 library-grid-room).
const gridRoom = cva("library-grid-room relative mr-2 flex", {
  variants: { cardSize: { small: "library-grid-small", medium: "library-grid-medium", large: "library-grid-large" } },
})
// 화면을 그린 뒤 나머지 카드를 한 번에 받는 수. 받는 사이사이 입력과 그리기가 끼어들 수 있게 나눈다.
const CARD_CHUNK = 500

export default function LibraryPage() {
  const [bridge, setBridge] = useState<LibraryBridge | null>(null)
  const [data, setData] = useState<LibraryData | null>(null)
  // 배너는 보기 조건과 상관없어 따로 둔다. 미뤄 둔 전체 상태(deferredView)가 그 뒤에 온 배너를 옛것으로 되돌리지 않는다.
  const [suggestion, setSuggestion] = useState<SuggestionOfferData | null>(null)
  const [details, setDetails] = useState<DetailsData | null>(null)
  const [highlights, setHighlights] = useState<HighlightSnapshot | null>(null)
  const [detailTab, setDetailTab] = useState("info")
  const detailVideo = useRef<number | null>(null)
  const highlightReturn = useRef(false)
  const randomReturn = useRef(false)
  const [revealRequest, setRevealRequest] = useState(0)
  // 후보 없음 안내는 그때의 결과에 묶어, 결과가 바뀌면 함께 사라진다.
  const [randomNotice, setRandomNotice] = useState<{ message: string; scope: string } | null>(null)
  const [tagDialogOpen, setTagDialogOpen] = useState(false)
  // "폴더에서 보기"에서 영상이 여러 폴더에 있어 고르는 중인 것.
  const [folderChoice, setFolderChoice] = useState<VideoFoldersChoice | null>(null)
  const optionsRef = useRef<LibraryViewOptions | null>(null)
  const [error, setError] = useState("")
  // 첫 데이터 요청이 실패했는지. 오류 안내를 닫아도 실패는 그대로이고, 뒤에 데이터가 오면 ready가 된다.
  const [firstLoadFailed, setFirstLoadFailed] = useState(false)
  const [detailRevision, setDetailRevision] = useState(0)
  const savedScroll = useRef<{ grid: number; detail: number } | null>(null)
  const layoutPaused = useRef(false)
  const composing = useRef(false)
  // 빠른 검색 입력란의 초안. 입력란은 초안을 곧바로 그리고, 보기 조건(options.query)과 칩은 실제로 요청한 검색어를 따른다.
  // 글자는 입력할 때마다 곧바로 요청하고(5,000개에서 지연을 두면 결과만 늦었다, #266), 한글 조합 중인 초안은 조합을 마칠 때 요청한다.
  // 조합 중에 다른 조건을 바꾸면 그 요청에 초안을 함께 담는다.
  // 첫 데이터 전에는 저장된 검색어를 보인다(#267). 데이터가 오면 실제 보기 조건의 검색어로 맞춘다.
  const [draft, setDraft] = useState(entry?.options.query ?? "")
  const draftRef = useRef(entry?.options.query ?? "")
  const filterRevision = useRef(0)
  // 마지막으로 보낸 보기 요청의 응답을 기다리는지. 오래 기다리면 공용 기다림 표시를 보인다.
  const awaitingView = useRef(false)
  // 응답을 기다리는 동안 도착한, 마지막 요청과 다른 조건의 전체 상태 중 가장 새것. 그동안 화면은 목록 데이터만 바꾸고 보기 조건·결과는
  // 마지막 요청 기준으로 두며, 응답이 오면 둘 중 더 새 세대의 보기를 보인다. 앞선 조건으로 계산한 전체 상태가 방금 바꾼 정렬·필터를
  // 되돌리거나 중간 검색어의 결과를 보이지 않게 한다. 마지막 요청과 같은 조건이면 그 결과가 곧 마지막 조건의 결과이므로 바로 보인다.
  const deferredView = useRef<LibraryData | null>(null)
  // 응답을 기다리는 동안 화면에 남은 이전 결과에서 고른 카드. 새 결과에 있으면 그 선택을 지키고, 없으면 코어가 보낸 선택으로 바꾸어 코어에도 알린다.
  const pickedWhileWaiting = useRef<CardKey | null>(null)
  // 응답을 기다리는 폴더 이동이 도착할 기록 칸. 그 응답(또는 그 칸을 이어받은 요청의 응답)을 받으면 비운다.
  const pendingArrive = useRef<Arrival | null>(null)
  // 그 칸의 자리와 카드를 전체 상태에 되살리는 함수. 폴더 이동의 응답보다 같은 조건의 전체 상태가 먼저 오면 그 상태에 쓴다.
  const pendingLand = useRef<((view: LibraryData) => LibraryData) | null>(null)
  const [viewPending, setViewPending] = useState(false)
  // 결과가 바뀔 때 목록을 맨 위로 올리지 않고 보던 카드의 자리를 지킬지. 결과를 바꾸지 않는 조건(폴더 패널 여닫기·펼침·폭)만 자리를 지킨다.
  const [keepPlace, setKeepPlace] = useState(false)
  // 뒤로·앞으로 기록. 폴더를 옮길 때마다 한 칸씩 쌓이고 앱을 끄면 지워진다.
  const [folderHistory, setFolderHistory] = useState(emptyFolderHistory)
  // 지금 기록 칸이 폴더 패널의 방향키 이동으로 생겼는지. 연달아 옮기면 그 칸을 바꿔 한 칸으로 친다.
  const keyedStop = useRef(false)
  // 옮겨 간 폴더의 결과가 화면에 왔는가. 오기 전에 또 옮기면 화면의 스크롤·선택은 그 폴더의 것이 아니다.
  const folderSettled = useRef(true)
  const page = useRef<HTMLElement>(null)
  // 뒤로·앞으로로 돌아간 칸의 보던 자리. 격자가 그 결과를 그릴 때 한 번 되살린다.
  const [scrollRequest, setScrollRequest] = useState<ScrollRequest | null>(null)
  // 경계선을 끄는 동안의 폴더 패널 폭(rem). 놓으면 보기 조건에 저장하고 비운다.
  const [draggedWidth, setDraggedWidth] = useState<number | null>(null)
  // 받은 카드(#267). 전체 상태는 첫 화면이나 바뀐 카드만 담고, 나머지는 화면을 그린 뒤 결과 순서대로 나눠 받는다.
  // 보기 조건·결과(data)와 따로 두므로 #266의 보기 응답·미뤄 둔 전체 상태 처리와 상관없이 쌓인다.
  const [cards, setCards] = useState<ReadonlyMap<number, VideoData>>(() => new Map())
  // 카드마다 반영한 내용을 담은 메시지의 세대. 스냅숏·갱신·나머지 카드 응답은 한 세대 차례를 쓴다.
  const cardGenerations = useRef(new Map<number, number>())
  // 바뀌었다고 알려 온, 다시 받을 카드와 그 알림의 세대. 받을 때까지 이전 카드를 그대로 보인다.
  const staleCards = useRef(new Map<number, number>())
  // 요청했지만 라이브러리에 없어 돌아오지 않은 영상. 다음 전체 상태가 결과를 고칠 때까지 다시 요청하지 않는다.
  const goneCards = useRef(new Set<number>())
  // 받은 전체 상태 중 가장 새 세대. 이보다 오래된 응답의 누락은 그 뒤 되살린 영상일 수 있어 기록하지 않는다.
  const goneSince = useRef(-Infinity)
  const loadingCards = useRef(false)
  // 브라우저가 쉬는 틈이 와서 다음 나머지 카드를 요청할 차례인지.
  const idleTurn = useRef(false)
  // 격자가 지금 그린 칸의 영상. 이 칸과 선택한 영상의 카드를 먼저 받는다.
  const renderedIds = useRef<readonly number[]>([])
  const [cardTurn, setCardTurn] = useState(0)
  const nextCards = useCallback(() => setCardTurn(n => n + 1), [])
  // 격자 스크롤·썸네일 도착은 고정 조작 요소를 옮기지 않으므로 결과·선택·상세가 바뀔 때만 알린다.
  useLayoutChange(data?.options, data?.visibleIds, data?.folderCards, data?.selectedId, data?.selectedFolder, details, detailTab, error)
  const showError = useCallback((error: unknown) => setError(error instanceof Error ? error.message : String(error)), [])
  // 늦게 도착한 이전 세대가 지금 화면을 덮지 않게 한다. 전체 상태는 목록 데이터와 보기 조건을, 보기 응답은 보기 조건만
  // 담으므로 담은 상태마다 따로 비교한다. 더 새 보기 응답을 먼저 받았어도 늦게 온 전체 상태의 목록 데이터는 반영한다.
  const freshData = useGenerationGuard()
  const freshView = useGenerationGuard()
  const setDraftValue = useCallback((value: string) => { draftRef.current = value; setDraft(value) }, [])
  // 카드와 다시 받으라는 알림은 카드마다 이미 반영한 것보다 새 세대일 때만 반영한다. 늦게 도착한 스냅숏·나머지 카드 응답이나
  // 앞선 갱신이 더 새 카드(방금 붙인 태그 등)를 덮지 않는다. 메시지 전체가 아니라 카드마다 비교하므로, 늦게 온 갱신에만 든
  // 다른 카드의 변경은 반영한다. 알림보다 오래된 카드는 보이되 다시 받는다. 응답에서 빠진 카드(missing)도 같은 세대로 비교해,
  // 그 뒤의 전체 상태나 그 카드의 더 새 내용·알림이 있으면 없다고 기록하지 않고 다시 요청한다.
  const receiveCards = useCallback((generation: number, videos: readonly VideoData[], staleIds: readonly number[] = [], missing: readonly number[] = []) => {
    const older = (id: number) => (cardGenerations.current.get(id) ?? -Infinity) < generation
    for (const id of staleIds) if (older(id) && (staleCards.current.get(id) ?? -Infinity) < generation) staleCards.current.set(id, generation)
    if (generation > goneSince.current)
      for (const id of missing) if (older(id) && (staleCards.current.get(id) ?? -Infinity) < generation) goneCards.current.add(id)
    const fresh = videos.filter(video => older(video.id))
    for (const video of fresh) {
      cardGenerations.current.set(video.id, generation)
      if ((staleCards.current.get(video.id) ?? -Infinity) < generation) staleCards.current.delete(video.id)
    }
    if (fresh.length) setCards(previous => { const next = new Map(previous); for (const video of fresh) next.set(video.id, video); return next })
    else if (staleIds.length) nextCards()
  }, [nextCards])
  const awaitView = (value: boolean) => { awaitingView.current = value; setViewPending(value) }
  // 입력란에서 검색어를 고치는 중인지(조합·응답 대기). 그동안 밀어 보낸 상태의 검색어로 입력란을 덮지 않는다.
  // 덮으면 응답을 기다리는 사이 도착한 전체 목록(검사·썸네일 갱신 등)이 그보다 앞선 검색어로 입력란을 되돌려 이어 친 글자를 잃는다.
  const editingQuery = useCallback(() => composing.current || awaitingView.current, [])
  // 기다리는 동안 이전 결과에서 고른 영상이 새 결과에도 있으면 그 선택을 지킨다. 없으면 새 결과의 선택(코어가 정한 것)을 보인다.
  // 어느 쪽이든 화면과 코어가 같은 선택으로 끝나게 코어에 알린다. 고른 뒤 보낸 다른 요청(좁혔다 넓히기 등)이 코어의 선택을
  // 바꿨을 수 있고, 고른 영상은 코어가 들고 있을 수 있으며, 결과가 0개면 코어도 선택을 비워야 한다.
  const follow = useCallback(<View extends ShownView>(view: View, api: LibraryBridge): View => {
    const picked = pickedWhileWaiting.current
    pickedWhileWaiting.current = null
    if (picked === null) return view
    const shown = showsCard(view, picked) ? { ...view, ...withSelectedCard(picked) } : view
    if (selectedCard(view) !== picked) sendSelection(api, selectedCard(shown)).catch(showError)
    return shown
  }, [showError])
  // 전체 상태의 보기 조건·결과를 화면에 보인다. 자막·번역 완료나 숨어 있던 동안의 변경이 늦게 도착해도 그사이 고른 영상이
  // 결과에 남아 있으면 유지하고, 결과가 바뀌어도 맨 위로 올리지 않고 보던 자리를 지킨다.
  // 조건에서 빠진 영상이나 명시적인 선택 변경은 코어가 보낸 선택을 따른다.
  const showPushedView = useCallback((next: LibraryData) => {
    optionsRef.current = next.options
    if (!editingQuery()) setDraftValue(next.options.query)
    setData(previous => {
      const kept = previous ? selectedCard(previous) : null
      return next.preserveSelection && kept !== null && showsCard(next, kept) ? { ...next, ...withSelectedCard(kept) } : next
    })
    setKeepPlace(next.preserveSelection)
  }, [editingQuery, setDraftValue])

  useEffect(() => {
    let disposed = false
    let disconnect = () => {}
    connectBridge().then(async ({ library: api, shell }) => {
      if (disposed) return
      const changed = (json: string) => {
        const next: LibraryData = JSON.parse(json)
        setSuggestion(next.suggestion)
        goneCards.current.clear()
        goneSince.current = Math.max(goneSince.current, next.generation)
        receiveCards(next.generation, next.videos, next.staleIds)
        if (!freshData(next)) return
        const waiting = awaitingView.current
        if (waiting && !(optionsRef.current && sameOptions(next.options, optionsRef.current))) {
          if (!deferredView.current || next.generation > deferredView.current.generation) deferredView.current = next
          setData(keepView(next))
        } else if (freshView(next)) {
          // 폴더 이동의 응답보다 같은 조건의 전체 상태(자막·번역 완료 등)가 먼저 왔다. 이 상태가 이동의 결과를 보이고 응답은 오래된 것으로 버려지므로,
          // 도착할 칸의 자리와 카드를 여기서 되살린다.
          const land = waiting ? pendingLand.current : null
          if (land) { pendingLand.current = pendingArrive.current = null; folderSettled.current = true }
          showPushedView(land ? land(next) : waiting ? follow(next, api) : next)
        }
        else setData(keepView(next))
        setDetailRevision(n => n + 1)
      }
      const thumbnailsChanged = (json: string) => {
        const ids: number[] = JSON.parse(json)
        setCards(previous => {
          const next = new Map(previous)
          for (const id of ids) { const video = next.get(id); if (video) next.set(id, { ...video, thumbnail: `mvm-thumb://video/${id}?v=640` }) }
          return next
        })
      }
      const detailsChanged = () => setDetailRevision(n => n + 1)
      const keyBindingsChanged = (json: string) => { const keyBindings: LibraryKeyBindingsData = JSON.parse(json); setData(previous => previous && { ...previous, keyBindings }) }
      const suggestionChanged = (json: string) => setSuggestion(JSON.parse(json))
      const shellChanged = (json: string) => {
        if (JSON.parse(json).tab !== 'library' && !savedScroll.current) {
          layoutPaused.current = true
          savedScroll.current = {
            grid: document.getElementById('library-grid')?.scrollTop ?? 0,
            detail: document.getElementById('detail-scroll')?.scrollTop ?? 0,
          }
        }
      }
      // 초점 자리와 시점은 공용 규칙(focusPage)이 정한다. 여기서는 렌더 뒤 떠날 때 저장한 스크롤을 되살리고,
      // 하이라이트 재생에서 돌아오면 이번만 상세 패널을 먼저 고른다.
      const focus = (target: string) => focusPage("library", target, () => {
        const position = savedScroll.current
        const grid = document.getElementById('library-grid')
        const detail = document.getElementById('detail-scroll')
        if (position) {
          if (grid) grid.scrollTop = position.grid
          if (detail) detail.scrollTop = position.detail
          savedScroll.current = null
        }
        layoutPaused.current = false
        window.dispatchEvent(new Event('resize'))
        const highlight = highlightReturn.current
        highlightReturn.current = false
        // 무작위로 고른 영상은 화면 밖일 수 있어 복원한 스크롤에서 그 카드까지 보이게 한다.
        if (randomReturn.current) { randomReturn.current = false; setRevealRequest(n => n + 1) }
        return highlight ? detail : null
      })
      api.thumbnailsChanged.connect(thumbnailsChanged)
      api.libraryChanged.connect(changed)
      api.libraryDetailsChanged.connect(detailsChanged)
      api.libraryFocusRequested.connect(focus)
      api.libraryError.connect(showError)
      api.libraryKeyBindingsChanged.connect(keyBindingsChanged)
      api.librarySuggestionChanged.connect(suggestionChanged)
      shell.shellChanged.connect(shellChanged)
      disconnect = () => { api.thumbnailsChanged.disconnect(thumbnailsChanged); api.libraryChanged.disconnect(changed); api.libraryDetailsChanged.disconnect(detailsChanged); api.libraryFocusRequested.disconnect(focus); api.libraryError.disconnect(showError); api.libraryKeyBindingsChanged.disconnect(keyBindingsChanged); api.librarySuggestionChanged.disconnect(suggestionChanged); shell.shellChanged.disconnect(shellChanged) }
      // 첫 스냅숏이 실패해도 뒤에 libraryChanged로 온 데이터를 조작할 수 있게 브리지를 먼저 잡는다.
      setBridge(api)
      const initial = await getSnapshot(api)
      if (disposed) return
      receiveCards(initial.generation, initial.videos)
      const newView = freshView(initial)
      if (!freshData(initial)) return
      setSuggestion(initial.suggestion)
      if (!newView) {
        setData(keepView(initial))
        return
      }
      optionsRef.current = initial.options
      if (!editingQuery()) setDraftValue(initial.options.query)
      setData(initial)
    }).catch(error => {
      if (disposed) return
      setFirstLoadFailed(true)
      startTabShown("library")
      showError(error)
    })
    return () => { disposed = true; disconnect() }
  }, [showError, freshData, freshView, setDraftValue, editingQuery, showPushedView, follow, receiveCards])

  // effect는 첫 데이터의 격자가 DOM에 반영된 뒤 실행된다.
  const loaded = data !== null
  const firstLoad: FirstLoad = loaded ? "ready" : firstLoadFailed ? "failed" : "pending"
  // 첫 화면의 카드로 그리면 바로 준비를 알리고(시작 검사 예약은 그 뒤다), 그다음 숨은 탭이 첫 데이터를 요청하게 놓아 준다(#267).
  useEffect(() => {
    if (!bridge || !loaded) return
    request(reply => bridge.ready(reply)).catch(showError)
    startTabShown("library")
    markFirstList()
  }, [bridge, loaded, showError])

  // 나머지 카드를 받는다. 그린 칸과 선택한 영상 중 없는 카드는 바로 받는다. 그 밖의 결과는 결과 순서대로 나눠
  // 브라우저가 쉬는 틈마다 하나씩 받아, 첫 화면 직후나 입력 중의 그리기를 막지 않는다. 한 번에 요청 하나만 보낸다.
  const visibleIds = data?.visibleIds
  const selectedId = data?.selectedId
  useEffect(() => {
    if (!bridge || !visibleIds || loadingCards.current) return
    const wanted = (id: number) => (!cards.has(id) || staleCards.current.has(id)) && !goneCards.current.has(id)
    const ids = new Set([...renderedIds.current, ...(selectedId != null ? [selectedId] : [])].filter(wanted))
    if (!ids.size) {
      for (const id of visibleIds) { if (ids.size >= CARD_CHUNK) break; if (wanted(id)) ids.add(id) }
      if (!ids.size) return
      if (!idleTurn.current) {
        const handle = requestIdleCallback(() => { idleTurn.current = true; nextCards() })
        return () => cancelIdleCallback(handle)
      }
    }
    idleTurn.current = false
    const requested = [...ids]
    loadingCards.current = true
    request<LibraryVideosData>(reply => bridge.videos(JSON.stringify(requested), reply)).then(result => {
      const returned = new Set(result.videos.map(video => video.id))
      receiveCards(result.generation, result.videos, [], requested.filter(id => !returned.has(id)))
    }).catch(error => {
      for (const id of requested) goneCards.current.add(id)
      showError(error)
    }).finally(() => {
      loadingCards.current = false
      nextCards()
    })
  }, [bridge, visibleIds, selectedId, cards, cardTurn, receiveCards, nextCards, showError])
  // 그린 칸이 바뀔 때(스크롤 등) 그 칸에 받을 카드가 있을 때만 요청을 깨운다. 다 받은 뒤의 스크롤은 페이지를 다시 그리지 않는다.
  const shownCards = useRef(cards)
  useEffect(() => { shownCards.current = cards }, [cards])
  const rangeChanged = useCallback((ids: readonly number[]) => {
    renderedIds.current = ids
    if (ids.some(id => (!shownCards.current.has(id) || staleCards.current.has(id)) && !goneCards.current.has(id))) nextCards()
  }, [nextCards])

  useEffect(() => {
    let current = true
    if (detailVideo.current !== data?.selectedId) {
      setDetails(null)
      setHighlights(null)
      detailVideo.current = data?.selectedId ?? null
    }
    if (bridge && data?.selectedId != null) getDetails(bridge, data.selectedId).then(value => { if (current) setDetails(value) }).catch(error => { if (current) showError(error) })
    return () => { current = false }
  }, [bridge, data?.selectedId, detailRevision, showError])

  useEffect(() => {
    let current = true
    const videoId = data?.selectedId
    if (bridge && videoId != null && detailTab === "highlights") request<HighlightData[]>(reply => bridge.highlights(videoId, reply)).then(value => { if (current) setHighlights({ videoId, revision: detailRevision, items: value }) }).catch(error => { if (current) showError(error) })
    return () => { current = false }
  }, [bridge, data?.selectedId, detailRevision, detailTab, showError])

  // 첫 데이터 전에는 셸이 넣어 준 저장된 보기 조건으로, 그마저 없으면 기본 보기 조건으로 툴바를 같은 자리·같은 크기에 그린다.
  const options = data?.options ?? entry?.options ?? libraryViewDefaults
  const foldersOpen = options.folders_open
  const folders = useMemo(() => data?.folders ?? [], [data?.folders])
  // 첫 데이터 전에는 셸이 넣어 준 길을 보여, 저장된 폴더가 있을 때 폴더 위치 줄 글자가 "영상 전체"에서 바뀌어 보이지 않게 한다.
  const trail = useMemo(() => data ? folderTrail(folders, options.folder) : entry?.trail ?? [], [data, folders, options.folder])
  const folderIds = useMemo(() => new Set(folders.map(folder => folder.id)), [folders])
  const backTarget = folderHistoryTarget(folderHistory, -1, folderIds, options.folder)
  const forwardTarget = folderHistoryTarget(folderHistory, 1, folderIds, options.folder)
  const folderCards = useMemo(() => data?.folderCards ?? [], [data?.folderCards])
  // 폴더 카드만 있는 폴더끼리는 영상 결과가 똑같이 비어 있으므로 폴더 카드도 함께 본다.
  const resultScope = useMemo(() => cardKeys(folderCards, data?.visibleIds ?? []).join(","), [folderCards, data?.visibleIds])
  const selectedFolderCard = data?.selectedFolder != null ? folderCards.find(card => card.id === data.selectedFolder) : undefined
  const folderResumes = useMemo(() => new Map((data?.folderResumes ?? []).map(resume => [resume.folder, resume])), [data?.folderResumes])

  // 빈 상태의 다음 동작. 폴더 관리 탭으로 가거나(영상 0개), 걸린 조건을 모두 지운다(결과 0개).
  // 조건을 지우면 단추가 사라지므로 초점을 격자로 옮긴다.
  function openFolders() {
    connectBridge().then(({ shell }) => request(reply => shell.navigate("folders", reply))).catch(showError)
  }
  function clearFilters() {
    if (!optionsRef.current) return
    filter(clearLibraryFilters(optionsRef.current))
    document.getElementById("library-grid")?.focus({ preventScroll: true })
  }
  // 요청에는 늘 입력란 초안을 담는다. 칩의 X나 모두 지우기처럼 검색어를 바꾸는 조건은 입력란 초안도 함께 바꾼다.
  // arrive는 폴더를 옮길 때 도착하는 칸이다. 응답의 결과를 보일 때 그 칸의 자리로 간다.
  // 새로 들어서는 폴더는 맨 위와 코어가 고른 첫 카드이고, 뒤로·앞으로는 그 칸에 적어 둔 카드와 보던 자리다.
  // undo는 요청이 실패해 보기 조건을 되돌릴 때 함께 되돌릴 것(쌓아 둔 기록)이다.
  function filter(patch: Partial<LibraryViewOptions>, arriving?: Arrival, undo?: () => void) {
    if (!bridge || !optionsRef.current) return
    // 폴더를 옮긴 응답을 기다리는 동안 자리만 바꾸는 요청(패널 여닫기·폭·펼침)을 보내면 앞선 응답은 버려지고 이 요청의 응답이 결과를 보인다.
    // 그 응답이 도착하는 칸을 이어받아야 기록해 둔 자리와 카드가 되살아난다.
    const arrive = arriving ?? (Object.keys(patch).every(key => LAYOUT_OPTIONS.includes(key)) ? pendingArrive.current ?? undefined : undefined)
    pendingArrive.current = arrive ?? null
    if (patch.query !== undefined) setDraftValue(patch.query)
    const previous = optionsRef.current
    const next = { ...previous, query: draftRef.current, ...patch }
    optionsRef.current = next
    if (next.folder !== previous.folder) folderSettled.current = false
    setData(data => data && { ...data, options: next })
    const revision = ++filterRevision.current
    awaitView(true)
    // 요청 번호는 입력 중인 보기 조건보다 먼저 보낸 요청의 응답을, 보기 세대는 그 뒤 도착한 새 전체 상태보다 오래된 응답을 버린다.
    // 기다리는 동안 미뤄 둔 전체 상태가 이 응답보다 새것이면(코어가 이 요청을 받은 뒤 보낸 것) 그 보기가 마지막 조건의 최신 결과다.
    // 기록해 둔 카드가 결과에 없으면(그사이 검색어나 필터가 달라짐) 코어가 고른 첫 카드를 두고 그 카드가 보이게 맨 위로 간다.
    const restore = <View extends ShownView>(view: View): View => {
      if (!arrive) return view
      const id = arrive.selected
      if (id === null) {
        setScrollRequest({ top: arrive.top })
        // 맨 위에서 시작할 때 코어가 고른 카드가 첫 화면 밖이면(상위 폴더로 올라와 방금 있던 폴더의 카드를 골랐을 때) 그 카드까지 보이게 한다.
        if (!arrive.top) setRevealRequest(n => n + 1)
        return view
      }
      if (!showsCard(view, id)) {
        // 기록해 둔 카드가 지금은 없다. 코어는 상위 폴더로 옮겨 올 때 방금 있던 폴더의 카드를 고르지만, 뒤로·앞으로는 첫 카드에서 다시 시작한다.
        setScrollRequest({ top: 0 })
        const first = cardKeys(view.folderCards, view.visibleIds)[0] ?? null
        if (first === selectedCard(view)) return view
        sendSelection(bridge, first).catch(showError)
        return { ...view, ...withSelectedCard(first) }
      }
      setScrollRequest({ top: arrive.top, anchor: arrive.offset === null ? null : { id, offset: arrive.offset } })
      if (arrive.reveal) setRevealRequest(n => n + 1)
      if (id === selectedCard(view)) return view
      sendSelection(bridge, id).catch(showError)
      return { ...view, ...withSelectedCard(id) }
    }
    // 기다리는 동안 고른 카드가 도착한 결과에 있으면 그 선택이 기록보다 앞선다. 기록한 자리 대신 고른 카드가 보이게 한다.
    // 되살리기는 한 번만 한다(전체 상태가 먼저 와 되살린 뒤 응답이 또 와도 다시 옮기지 않는다).
    let landed = false
    const land = <View extends ShownView>(view: View): View => {
      const picked = pickedWhileWaiting.current
      const followed = follow(view, bridge)
      if (!arrive || landed) return followed
      landed = true
      if (picked === null || selectedCard(followed) !== picked) return restore(followed)
      setRevealRequest(request => request + 1)
      return followed
    }
    // 전체 상태는 화면의 선택을 지키라고 할 수 있다(preserveSelection). 폴더를 옮겨 도착할 때는 기록해 둔 카드가 그보다 앞선다.
    const landPushed = (view: LibraryData): LibraryData => arrive ? { ...land(view), preserveSelection: false } : land(view)
    pendingLand.current = arrive ? landPushed : null
    // 폴더가 그대로인데 폴더 카드 줄이 생기거나 사라지는 변경("하위 폴더 포함" 켜고 끄기, 검색어 지우기, 필터 바꾸기)은
    // 맨 위로 올리지 않고 보던 카드를 같은 세로 위치에 둔다(#263). 검색어를 넣어 폴더 카드가 사라질 때와 정렬은 지금처럼 맨 위에서 다시 본다.
    // 칩의 X나 "모두 지우기"는 보기 조건 전체를 patch로 넘기므로, 넘긴 키가 아니라 실제로 값이 달라진 조건으로 가린다.
    const changed = (Object.keys(next) as (keyof LibraryViewOptions)[]).filter(key => JSON.stringify(next[key]) !== JSON.stringify(previous[key]))
    const hadFolderCards = (data?.folderCards.length ?? 0) > 0
    const selectedBefore = data ? selectedCard(data) : null
    const typedQuery = changed.includes("query") && next.query.trim() !== ""
    const keeps = (view: ShownView) => Object.keys(patch).every(key => LAYOUT_OPTIONS.includes(key))
      || (next.folder === previous.folder && !changed.some(key => ORDER_OPTIONS.includes(key)) && !typedQuery
        && (changed.includes("include_subfolders") || hadFolderCards || view.folderCards.length > 0))
    request<ShownView & Pick<LibraryData, "options" | "chips" | "generation">>(reply => bridge.view(JSON.stringify(next), reply)).then(result => {
      if (revision !== filterRevision.current) return
      folderSettled.current = true
      pendingArrive.current = pendingLand.current = null
      const pushed = settleView()
      if (pushed && pushed.generation > result.generation) { if (freshView(pushed)) showPushedView(landPushed(pushed)) }
      else if (freshView(result)) { optionsRef.current = result.options; const shown = land(result); setData(data => data && { ...data, ...shown }); const kept = !arrive && keeps(shown); setKeepPlace(kept)
        // 자리를 지켰는데 고른 카드가 결과에서 빠져 다른 카드로 바뀌었으면("하위 폴더 포함"을 꺼서 고른 영상이 폴더 카드 안으로 들어갔을 때) 그 카드까지 보이게 한다.
        if (kept && selectedCard(shown) !== selectedBefore) setRevealRequest(n => n + 1) }
      // 응답이 이미 보인 더 새 상태보다 오래돼 버려졌으면 기다리는 동안의 선택은 화면 그대로 코어에도 있다.
      pickedWhileWaiting.current = null
    }).catch(error => {
      if (revision !== filterRevision.current) return
      folderSettled.current = true
      pendingArrive.current = pendingLand.current = null
      const pushed = settleView()
      if (pushed && freshView(pushed)) showPushedView(landPushed(pushed))
      else { optionsRef.current = previous; setData(data => data && { ...data, options: previous }); undo?.() }
      pickedWhileWaiting.current = null
      showError(error)
    })
  }
  // 지금 폴더에서 보던 자리와 고른 카드. 다른 폴더로 옮기기 전에 기록 칸에 적는다.
  // 옮겨 간 폴더의 결과가 아직 오지 않았으면 화면은 이전 폴더의 것이라, 그 폴더의 칸은 기록에 있는 그대로 둔다.
  // 새로 들어선 폴더면 맨 위이고, 뒤로·앞으로 가던 폴더면 아직 되살리지 못한 자리와 카드다(연달아 뒤로 갈 때 지우지 않는다).
  function folderStop(): FolderStop {
    const folder = optionsRef.current?.folder ?? ALL_VIDEOS
    if (!folderSettled.current) {
      const kept = folderHistory.stops[folderHistory.index]
      return kept?.folder === folder ? kept : freshStop(folder)
    }
    const grid = document.getElementById("library-grid")
    const selected = data ? selectedCard(data) : null
    return { folder, top: grid?.scrollTop ?? 0, selected, offset: shownCardOffset(grid, data ? cardKeys(data.folderCards, data.visibleIds) : [], selected) }
  }
  // 폴더 패널·폴더 위치 줄에서 다른 폴더로 옮긴다. 기록에 한 칸 쌓고, 그 폴더가 트리에 보이게 상위 폴더를 펼친다.
  // keys는 폴더 패널의 방향키·글자로 찾기 이동이다. 연달아 옮긴 것은 기록에서 한 칸으로 친다.
  // select를 주면 맨 위의 첫 카드 대신 그 카드를 고른 채 도착한다("폴더에서 보기"). 그 카드가 결과에 없으면 첫 카드다.
  function navigate(folder: string, via: "click" | "keys" = "click", toggled?: string[], select?: CardKey) {
    const current = optionsRef.current
    if (!bridge || !current) return
    const toggled_folders = revealFolder(folders, toggled ?? current.toggled_folders, folder)
    if (folder === current.folder) {
      if (toggled) filter({ toggled_folders })
      return
    }
    const before = folderHistory
    const next = pushFolderStop(before, folderStop(), folder, via === "keys" && keyedStop.current)
    setFolderHistory(next)
    // 연달아 옮기다 떠난 폴더로 돌아와 칸이 합쳐졌으면(칸이 줄었다) 거기서 끊는다. 다음 이동은 그 폴더에서 떠나는 새 칸이다.
    keyedStop.current = via === "keys" && next.index >= before.index
    // 결과가 이전 폴더와 같아도(하위 폴더가 하나뿐인 폴더 등) 새 폴더는 맨 위에서 시작한다.
    filter({ folder, toggled_folders }, select === undefined ? freshStop(folder) : { ...freshStop(folder), selected: select, reveal: true }, () => setFolderHistory(before))
  }
  // 영상 메뉴의 "폴더에서 보기". 그 영상이 바로 든 폴더로 가서 그 영상을 고른 채 도착하고, 뒤로·앞으로 기록에 한 칸 쌓는다.
  // 검색어나 필터 때문에 그 영상이 걸러지면 폴더만 옮긴다. 직접 추가한 영상은 직접 추가로, 파일이 없는 영상은 파일 없음으로 간다.
  // 같은 영상이 여러 폴더에 있으면 어느 폴더인지 묻는다.
  function showInFolder(videoId: number) {
    if (!bridge) return
    request<VideoFoldersData>(reply => bridge.videoFolders(videoId, reply)).then(({ folders: holding }) => {
      if (holding.length > 1) setFolderChoice({ videoId, title: cards.get(videoId)?.title ?? "", folders: holding })
      else if (holding.length) showVideoIn(holding[0].id, videoId)
    }).catch(showError)
  }
  function showVideoIn(folder: string, videoId: number) {
    setFolderChoice(null)
    if (folder !== optionsRef.current?.folder) navigate(folder, "click", undefined, videoId)
    // 이미 그 폴더를 보고 있으면 그 영상을 고르고 보이는 데까지만 옮긴다.
    else if (data?.visibleIds.includes(videoId)) { select(videoId); setRevealRequest(n => n + 1) }
  }
  function folderAction(name: LibraryFolderAction, folder: string) {
    if (bridge) request(reply => bridge.folderAction(name, folder, reply)).catch(showError)
  }
  // 뒤로·앞으로. 기록의 그 칸으로 가서 그때 보던 자리와 고른 카드를 되살린다. 사라진 폴더의 칸은 건너뛴다.
  function travel(target: number) {
    const current = optionsRef.current
    const stop = folderHistory.stops[target]
    if (!bridge || !current || !stop) return
    const before = folderHistory
    const stops = before.stops.slice()
    stops[before.index] = folderStop()
    setFolderHistory({ stops, index: target })
    keyedStop.current = false
    filter({ folder: stop.folder, toggled_folders: revealFolder(folders, current.toggled_folders, stop.folder) }, stop, () => setFolderHistory(before))
  }
  // 상세 패널의 "들어가기". 들어간 폴더의 첫 카드가 영상이면 단추가 사라지므로 초점을 격자로 옮겨 방향키가 이어지게 한다.
  function enterFromDetail(folder: string) {
    navigate(folder)
    document.getElementById("library-grid")?.focus({ preventScroll: true })
  }
  function goUp() {
    if (trail.length) navigate(trail[trail.length - 2]?.id ?? ALL_VIDEOS)
  }
  // 라이브러리가 보이는 동안 초점이 어디에 있든(초점이 없어 문서에 있을 때도) Alt+←·→·↑로 뒤로·앞으로·상위 폴더로 간다.
  // 대화상자·메뉴·선택 목록 안에서는 받지 않는다. 문서에서 듣는 까닭: 누른 단추가 사라지거나 꺼지면 초점이 페이지 밖으로 떨어진다.
  const pageKeys = useRef<(event: globalThis.KeyboardEvent) => void>(() => {})
  useEffect(() => {
    pageKeys.current = event => {
      if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.isComposing) return
      if (!["ArrowLeft", "ArrowRight", "ArrowUp"].includes(event.key)) return
      // 다른 탭이 보이는 동안에는 이 페이지가 hidden이다.
      if (!page.current || page.current.offsetParent === null) return
      if (modalOpen()) return
      if (event.target instanceof Element && event.target.closest('[role="menu"], [role="listbox"], [role="combobox"]')) return
      event.preventDefault()
      if (event.repeat) return
      if (event.key === "ArrowUp") goUp()
      else travel(event.key === "ArrowLeft" ? backTarget : forwardTarget)
    }
  })
  useEffect(() => {
    const listener = (event: globalThis.KeyboardEvent) => pageKeys.current(event)
    document.addEventListener("keydown", listener)
    return () => document.removeEventListener("keydown", listener)
  }, [])
  // 마우스 옆 단추(뒤로·앞으로)도 같은 기록을 오간다. 누를 때 초점이 포인터 아래 카드로 옮겨 가지 않게 한다.
  // 이 페이지 위에 뜬 대화상자·팝오버·메뉴(문서의 다른 자리에 그려진다) 위에서 누른 것은 받지 않는다.
  const onPage = (event: MouseEvent<HTMLElement>) => (event.button === 3 || event.button === 4) && event.currentTarget.contains(event.target as Node)
  function pageMouseDown(event: MouseEvent<HTMLElement>) {
    if (onPage(event)) event.preventDefault()
  }
  function pageMouseUp(event: MouseEvent<HTMLElement>) {
    if (!onPage(event)) return
    event.preventDefault()
    travel(event.button === 3 ? backTarget : forwardTarget)
  }
  // 초점을 가진 조작 요소가 화면에서 빠지면(폴더를 옮겨 "하위 폴더 포함"이 사라지거나 상세 패널이 영상과 폴더 사이에서 바뀔 때)
  // 초점이 문서로 떨어져 Tab 자리와 방향키가 끊긴다. 그때는 격자로 옮긴다. 렌더할 때는 아직 화면을 바꾸기 전이라
  // 이번에 사라질 요소가 초점을 갖고 있다(초점 이벤트는 창이 뒤에 있으면 오지 않아 쓰지 않는다).
  const focused = document.activeElement?.closest('main[aria-label="라이브러리"]') ? document.activeElement : null
  useLayoutEffect(() => {
    if (!focused || focused.isConnected || document.activeElement !== document.body) return
    if (page.current?.offsetParent != null) document.getElementById("library-grid")?.focus({ preventScroll: true })
  })
  function resizeFolders(width: number, commit: boolean) {
    setDraggedWidth(commit ? null : width)
    if (commit && width !== optionsRef.current?.folder_panel_width) filter({ folder_panel_width: width })
  }
  // 마지막 요청의 응답(또는 실패)을 받았다. 기다림을 끝내고 그동안 미뤄 둔 전체 상태를 돌려준다.
  function settleView() {
    awaitView(false)
    const pushed = deferredView.current
    deferredView.current = null
    return pushed
  }
  // 응답을 기다리는 동안에도 화면에 남은 이전 결과의 카드를 고를 수 있다(코어는 라이브러리에 있는 영상·폴더면 받는다).
  function pick(key: CardKey) {
    if (awaitingView.current) pickedWhileWaiting.current = key
    setData(previous => previous && { ...previous, ...withSelectedCard(key) })
  }
  function select(key: CardKey) {
    if (!bridge) return
    pick(key)
    sendSelection(bridge, key).catch(showError)
  }
  // mpv 전환 중 숨은 웹 뷰의 폭이 바뀌어도 열 수와 스크롤을 유지한다.
  // 복귀 focus 신호에서 resize를 재측정하고 두 프레임 뒤 저장한 위치를 복원한다.
  function holdLayout() {
    layoutPaused.current = true
    savedScroll.current = {
      grid: document.getElementById('library-grid')?.scrollTop ?? 0,
      detail: document.getElementById('detail-scroll')?.scrollTop ?? 0,
    }
  }
  function releaseLayout() {
    layoutPaused.current = false
    savedScroll.current = null
    window.dispatchEvent(new Event('resize'))
  }
  function action(name: Action, id: number) {
    if (name === 'play' || name === 'review') holdLayout()
    if (bridge) request(reply => bridge.action(name, id, reply)).catch(error => {
      releaseLayout()
      showError(error)
    })
  }
  function resumeFolder(folder: string) {
    const shown = folderResumes.get(folder)
    if (!bridge || !shown) return
    holdLayout()
    request<{ selectedFolder: string | null }>(reply => bridge.resumeFolder(folder, shown.video, shown.kind, reply)).then(({ selectedFolder }) => {
      if (selectedFolder !== null) pick(selectedFolder)
    }).catch(error => {
      releaseLayout()
      showError(error)
    })
  }
  const loadTagCandidates = useCallback(() => bridge
    ? request<{ tags: TagCandidatesData[] }>(reply => bridge.randomTagCandidates(reply)).then(result => result.tags)
    : Promise.resolve([]), [bridge])
  // 폴더 카드를 보이는 폴더 안에서는 무작위 재생의 첫 범위가 "이 폴더에서"다. 코어가 하위 폴더까지 합친 영상 중 조건에 맞는 것에서 고른다.
  const inFolder = showsFolderCards(options)
  // 범위가 없으면 현재 결과에서(폴더 카드를 보이는 폴더 안에서는 이 폴더에서), "all"이면 검색 조건과 상관없이 영상 전체에서, 태그 목록이면 그 태그 중 하나라도 붙은 영상에서 고른다.
  // 재생·복귀·안내는 같은 경로다.
  function randomPlay(range?: number[] | "all") {
    if (!bridge) return
    const scope = resultScope
    holdLayout()
    request<{ videoId: number | null; message?: string }>(reply => range === "all" ? bridge.randomPlayAll(reply) : range ? bridge.randomPlayTags(JSON.stringify(range), reply) : bridge.randomPlay(reply)).then(({ videoId, message }) => {
      if (videoId === null) {
        releaseLayout()
        setRandomNotice({ message: message ?? "", scope })
        return
      }
      setRandomNotice(null)
      randomReturn.current = true
      pick(videoId)
    }).catch(error => {
      releaseLayout()
      showError(error)
    })
  }
  function highlightAction(videoId: number, highlightId: number, edit: boolean) {
    if (!bridge) return
    if (!edit) {
      highlightReturn.current = true
      holdLayout()
    }
    request(reply => edit ? bridge.editHighlight(videoId, highlightId, reply) : bridge.playHighlight(videoId, highlightId, reply)).catch(error => {
      highlightReturn.current = false
      releaseLayout()
      showError(error)
    })
  }
  function suggestSimilar(tag: number) {
    if (bridge) request(reply => bridge.suggestSimilar(tag, reply)).catch(showError)
  }
  function closeSuggestion(tag: number) {
    if (bridge) request(reply => bridge.closeSuggestion(tag, reply)).catch(showError)
  }
  return <main aria-label="라이브러리" ref={page} className="flex h-full flex-col gap-2 p-2" onMouseDown={pageMouseDown} onMouseUp={pageMouseUp}>
    {/* 툴바는 첫 데이터 전에도 같은 자리에 그리고, 데이터가 올 때까지 누를 수 없다.
        테두리 조작은 검색·보기 선택·필터·무작위 재생만 두고, 폴더 패널과 정렬 방향은 테두리 없는 아이콘 단추다. */}
    <div className="flex shrink-0 items-center gap-2">
      {/* 폴더 패널 단추는 툴바 맨 앞에 두어 격자 왼쪽에 빈 기둥을 남기지 않는다. 여닫기는 자리만 바꾸고 고른 폴더(folder)는 그대로 적용된다. */}
      <Button size="icon-sm" variant={foldersOpen ? "secondary" : "ghost"} aria-label="폴더 패널" aria-expanded={foldersOpen} aria-controls={foldersOpen ? "library-folder-panel" : undefined} disabled={!data}
        title={foldersOpen ? "폴더 패널 닫기" : "폴더 패널 열기"} onClick={() => filter({ folders_open: !foldersOpen })}>{foldersOpen ? <PanelLeftClose /> : <PanelLeftOpen />}</Button>
      <div className="max-w-md min-w-24 flex-1"><Input aria-label="영상 제목 빠른 검색" placeholder="제목 검색" value={draft} disabled={!data}
        onCompositionStart={() => { composing.current = true }} onCompositionEnd={event => { composing.current = false; filter({ query: event.currentTarget.value }) }}
        onChange={event => { const query = event.target.value; if (composing.current) setDraftValue(query); else filter({ query }) }} /></div>
      <LibraryChoice name="card_size" label="카드 크기" options={options} disabled={!data} onChange={filter} />
      {/* 정렬 방향은 정렬 선택 바로 옆의 아이콘 단추다. 읽기 이름과 title은 지금 방향을 글자로 알린다. */}
      <div className="flex items-center gap-0.5">
        <LibraryChoice name="sort" label="정렬" options={options} disabled={!data} onChange={filter} />
        <Button size="icon-sm" variant="ghost" aria-label="정렬 방향" title={options.descending ? "내림차순 (누르면 오름차순)" : "오름차순 (누르면 내림차순)"} disabled={!data} onClick={() => filter({ descending: !options.descending })}>
          {options.descending ? <ArrowDownWideNarrow aria-hidden="true" /> : <ArrowUpNarrowWide aria-hidden="true" />}<span className="sr-only">{options.descending ? "내림차순 ↓" : "오름차순 ↑"}</span>
        </Button>
      </div>
      <LibraryFilters options={options} tags={data?.tags ?? []} disabled={!data} onChange={filter} />
      {/* 개수 자리는 폴더 수까지 적은 9,999개가 들어가는 폭을 잡아 두어 첫 데이터가 오거나 폴더를 옮겨도 옆 컨트롤이 밀리지 않는다. 그 전에는 "0개" 대신 기다림 표시를 둔다. */}
      {/* 표시 개수는 영상만 센다. 폴더 카드가 있으면 폴더 수를 따로 적어, 폴더 카드만 있는 폴더가 "표시 0개"로 보이지 않게 한다. */}
      {data ? <p aria-label="라이브러리 등록·표시 개수" className="min-w-60 shrink-0 text-label text-muted-foreground tabular-nums">등록 영상 {data.videoCount}개 · 표시 {folderCards.length ? `폴더 ${folderCards.length}개 · 영상 ${data.visibleIds.length}개` : `${data.visibleIds.length}개`}</p>
        : <PendingStatus pending={firstLoad === "pending"} className="min-w-60 shrink-0" />}
      {/* 검색 칸이 최대 폭에서 멈춘 뒤에도(넓은 창) 무작위 재생은 기본 창에서처럼 오른쪽 끝에 둔다. */}
      <div className="ml-auto shrink-0"><RandomPlayButton disabled={!data} scopes={[
        { key: "results", label: inFolder ? "이 폴더에서" : "현재 결과에서", onSelect: () => randomPlay() },
        { key: "all", label: "영상 전체에서", onSelect: () => randomPlay("all"), shortcut: data?.keyBindings.randomPlay },
        { key: "tags", label: "태그에서…", onSelect: () => setTagDialogOpen(true), opensDialog: true },
      ]} /></div>
      {data && <RandomTagDialog open={tagDialogOpen} onOpenChange={setTagDialogOpen} tags={data.tags} load={loadTagCandidates}
        onPlay={randomPlay} />}
      <VideoFoldersDialog choice={folderChoice} onChoose={showVideoIn} onClose={() => setFolderChoice(null)} />
    </div>
    {/* 칩 줄은 칩이 없거나 첫 데이터 전에도 같은 높이를 차지해 아래 목록이 밀리지 않는다. */}
    <div className="flex shrink-0 gap-2">
      <LibraryFilterChips options={options} chips={data?.chips ?? entry?.chips ?? []} onChange={filter} pending={viewPending} onSuggest={data ? suggestSimilar : undefined} />
      {suggestion && <SuggestionBanner key={suggestion.tag} offer={suggestion} onOpen={() => suggestSimilar(suggestion.tag)} onClose={() => closeSuggestion(suggestion.tag)} />}
    </div>
    {/* 폴더 위치 줄은 폴더를 고르지 않아도, 패널을 닫아도, 첫 데이터 전에도 같은 높이를 차지해 아래 목록이 밀리지 않는다. */}
    <FolderLocation trail={trail} folders={folders} disabled={!data} canBack={backTarget >= 0} canForward={forwardTarget >= 0}
      onBack={() => travel(backTarget)} onForward={() => travel(forwardTarget)} onNavigate={navigate}
      subfolders={hasSubfolderToggle(options) ? { included: options.include_subfolders, searching: options.query.trim() !== "" } : null}
      onSubfolders={include_subfolders => filter({ include_subfolders })} onClearQuery={() => filter({ query: "" })} />
    <div className="flex min-h-40 flex-1 gap-2">
      {foldersOpen && <LibraryFolders folders={folders} total={data ? data.videoCount : null} selected={options.folder} toggledIds={options.toggled_folders} width={draggedWidth ?? options.folder_panel_width} scanning={data?.scanning ?? false}
        resumes={folderResumes} onNavigate={navigate} onFolderAction={folderAction} onResumeFolder={resumeFolder} onToggle={toggled_folders => filter({ toggled_folders })} onKeysEnd={() => { keyedStop.current = false }} onResize={resizeFolders} />}
      {/* 페이지 안내는 격자 위쪽에 떠 있는 띠라 생기고 사라져도 격자의 자리·열 수·스크롤이 그대로다. 툴바·칩 줄·상세 패널은 덮지 않는다.
          격자 스크롤바와 상세 패널 테두리(그 안의 스크롤바) 사이는 1rem을 띄워 두 스크롤 영역이 한 띠로 붙어 보이지 않게 한다(#413). */}
      <div className={gridRoom({ cardSize: options.card_size as "small" | "medium" | "large" })}>
        <LibraryGrid cardSize={options.card_size} load={firstLoad} ids={data?.visibleIds ?? []} folders={folderCards} cards={cards} selectedId={data?.selectedId ?? null} selectedFolder={data?.selectedFolder ?? null} scanning={data?.scanning ?? false} total={data?.videoCount ?? 0} onSelect={select} onEnter={navigate} onAction={action} onShowInFolder={showInFolder} onFolderAction={folderAction} resumes={folderResumes} onResumeFolder={resumeFolder} onRange={rangeChanged} layoutPaused={layoutPaused} revealRequest={revealRequest} keepPlace={keepPlace} scrollRequest={scrollRequest}
          emptyAction={!data ? undefined : data.videoCount === 0 ? <Button variant="outline" onClick={openFolders}>폴더 관리 열기</Button>
            : data.chips.length > 0 ? <Button variant="outline" onClick={clearFilters}>조건 모두 지우기</Button> : undefined} />
        <NoticeStack layout="band" aria-label="라이브러리 안내" items={[
          error && { tone: "error", message: error, onDismiss: () => setError("") },
          randomNotice?.scope === resultScope && { tone: "info", message: randomNotice.message, onDismiss: () => setRandomNotice(null) },
        ]} />
      </div>
      {/* 고른 영상의 카드를 아직 받지 못했으면 받을 때까지 상세 자리 표시를 둔다. */}
      <DetailPanel variant={!data ? (firstLoad === "failed" ? "failed" : "loading") : selectedFolderCard ? "folder" : data.selectedId == null ? "empty" : cards.has(data.selectedId) ? "selected" : "loading"} video={cards.get(data?.selectedId ?? -1)} folder={selectedFolderCard} folderResume={selectedFolderCard && folderResumes.get(selectedFolderCard.id)} onEnterFolder={enterFromDetail} onResumeFolder={resumeFolder} details={details} highlights={highlights} revision={detailRevision} tab={detailTab} onTabChange={setDetailTab} scanning={data?.scanning ?? false} onAction={action} onShowInFolder={showInFolder} onHighlight={highlightAction} highlightGuidance={data?.keyBindings.highlightGuidance ?? ""} onRandomTag={tagId => randomPlay([tagId])} />
    </div>
  </main>
}

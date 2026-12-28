import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { connectBridge, request } from "@/bridge"
import type { SearchBridge, SearchData } from "@/bridge-types"
import { EmptyState, PageHeader, StatusBadge } from "@/components/page-parts"
import { Button } from "@/components/ui/button"
import { KeyHints } from "@/components/key-hints"
import { NoticeStack } from "@/components/ui/notice"
import { PendingStatus } from "@/components/ui/pending-status"
import { MatchedText, ResultRow, SearchInput, focusList, listKey, listKeyRows, restoreListFocus, timestamp } from "@/components/reel-search-parts"
import { SearchPreviewFrame, useSearchPreview } from "@/components/search-preview"
import type { KeyGuideGroup } from "@/lib/key-guide"
import { useLayoutChange } from "@/lib/layout-change"
import { useGenerationGuard } from "@/lib/generation"
import { firstData } from "@/lib/entry"

// 이 화면에서만 쓰는 키. pages/index.ts의 pageKeyGuides에 등록해 키 안내 '지금 화면'에 보인다.
export const keyGuide: readonly KeyGuideGroup[] = [
  { title: "검색 칸", rows: [{ keys: ["↓", "Enter"], label: "결과 목록으로 이동" }] },
  { title: "검색 결과", rows: [...listKeyRows, { keys: ["Space"], label: "누르는 동안 미리보기" }, { keys: ["H"], label: "미리보기 중 하이라이트 저장" }] },
]

const searchHints = [{ keys: ["↓"], label: "결과 선택" }, { keys: ["Enter"], label: "또는 클릭으로 재생" }, { keys: ["Space"], label: "누르는 동안 미리보기" }, { keys: ["H"], label: "미리보기 중 하이라이트" }] as const

export default function SearchPage() {
  const [bridge, setBridge] = useState<SearchBridge | null>(null)
  const [data, setData] = useState<SearchData | null>(null)
  const [query, setQuery] = useState("")
  // pending: 검색어가 바뀌어 새 결과를 기다린다. 그동안 이전 결과는 흐리게 보이기만 하고 선택·재생 입력을 받지 않는다
  // (백엔드 목록은 이미 새 검색으로 바뀌어 이 결과들이 없을 수 있다).
  // searching: 검색 요청을 보내고 결과를 기다린다. 기다림 표시는 이것이 유예보다 오래 이어질 때만 보인다.
  const [pending, setPending] = useState(false)
  const [searching, setSearching] = useState(false)
  const [error, setError] = useState("")
  useLayoutChange(data, error)
  const composing = useRef(false)
  const draft = useRef("")
  const edited = useRef(false)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const scroll = useRef(0)
  const focusAfterSearch = useRef(false)
  // 새 검색어의 결과를 기다리는지. 기다리지 않을 때 같은 검색어로 온 결과는 숨어 있던 동안 바뀐 내용을 다시 찾은 것이다.
  const awaiting = useRef(false)
  awaiting.current = pending
  const showError = useCallback((error: unknown) => setError(error instanceof Error ? error.message : String(error)), [])
  const fresh = useGenerationGuard()
  useEffect(() => {
    let disposed = false
    let disconnect = () => {}
    connectBridge().then(async ({ search: api }) => {
      if (disposed) return
      // 첫 상태를 받기 전에는 화면의 검색어가 아직 정해지지 않았다. 웹 셸을 다시 불러오면 첫 응답보다 더 새 결과가
      // 먼저 올 수 있으므로, 첫 응답이든 먼저 온 결과든 더 새 쪽이 검색어와 결과를 함께 정한다.
      let started = false
      const start = (initial: SearchData) => {
        started = true
        setData(initial)
        // 첫 응답 전에도 검색 칸은 입력을 받는다. 늦은 초기 상태가 사용자의 초안을 덮지 않는다.
        if (!edited.current) { setQuery(initial.query); draft.current = initial.query }
      }
      const changed = (json: string) => {
        const next: SearchData = JSON.parse(json)
        if (!started) { if (fresh(next)) start(next); return }
        if (!composing.current && next.query === draft.current && fresh(next)) {
          // 새 검색 결과는 첫 항목을 고른 채 오므로 이전 결과를 내렸던 스크롤도 처음으로 돌린다.
          // 같은 검색어를 다시 찾은 결과는 코어가 고르던 결과를 지켜 보내므로 보던 자리를 그대로 둔다.
          if (awaiting.current) document.getElementById("search-results")?.scrollTo(0, 0)
          setData(next); setPending(false); setSearching(false)
          const mayStillGetResults = next.state === "preparing" || (next.scenes.preparing && !next.results.length)
          if (focusAfterSearch.current && !mayStillGetResults) {
            focusAfterSearch.current = false
            if (next.results.length && document.activeElement?.id === "search-query") focusList("search-results")
          }
        }
      }
      const focus = (target: string) => restoreListFocus("search", "search-results", scroll.current, target)
      api.changed.connect(changed); api.focusRequested.connect(focus); api.error.connect(showError)
      disconnect = () => { api.changed.disconnect(changed); api.focusRequested.disconnect(focus); api.error.disconnect(showError) }
      const initial = await firstData("search", () => request<SearchData>(reply => api.snapshot(reply)))
      if (disposed) return
      if (fresh(initial)) start(initial)
      setBridge(api)
    }).catch(showError)
    return () => { disposed = true; disconnect(); clearTimeout(timer.current) }
  }, [showError, fresh])
  const find = useCallback((value: string) => {
    clearTimeout(timer.current)
    if (!bridge || composing.current) return
    setSearching(true)
    request(reply => bridge.find(value, reply)).catch((error: unknown) => {
      if (value !== draft.current) return
      // 요청이 실패하면 흐린 이전 결과를 지우고 검색 실패와 같은 오류 표시를 쓴다.
      setPending(false); setSearching(false)
      setData(previous => previous && { ...previous, query: value, results: [], selectedIndex: -1, truncated: false, state: "error", error: error instanceof Error ? error.message : String(error) })
    })
  }, [bridge])
  useEffect(() => {
    if (!bridge) return
    request(reply => bridge.ready(reply)).catch(showError)
    // 초기 응답을 기다리는 동안 예약된 검색은 bridge가 없었다. 연결 뒤 최신 초안만 검색한다.
    if (edited.current) find(draft.current)
  }, [bridge, find, showError])
  function change(value: string) {
    edited.current = true
    setQuery(value); draft.current = value; setPending(true); setError(""); scroll.current = 0; focusAfterSearch.current = false
    clearTimeout(timer.current)
    if (!composing.current) timer.current = setTimeout(() => find(value), 200)
  }
  const results = useMemo(() => data?.results ?? [], [data?.results])
  const selectedIndex = data?.selectedIndex
  const chosen = useRef("")
  const { box: previewBox, onKeyDown: previewKey, stop: stopPreview, leave: leavePreview } = useSearchPreview(bridge, showError)
  const select = useCallback((index: number) => {
    const result = results[index]
    if (!result) return
    leavePreview(result.key)
    chosen.current = result.key
    setData(previous => previous && { ...previous, selectedIndex: index })
    // 선택을 알리는 사이에 이전 선택을 담은 목록이 올 수 있다. 답을 받으면 마지막으로 고른 결과로 맞춘다.
    if (bridge) request(reply => bridge.select(result.key, reply)).then(() => setData(previous => {
      const kept = previous?.results.findIndex(listed => listed.key === chosen.current) ?? -1
      return previous && chosen.current === result.key && kept >= 0 && kept !== previous.selectedIndex ? { ...previous, selectedIndex: kept } : previous
    })).catch(showError)
    document.getElementById(`search-result-${index}`)?.scrollIntoView({ block: "nearest" })
  }, [bridge, results, leavePreview, showError])
  const play = useCallback((index: number) => {
    const result = results[index]
    stopPreview()
    if (bridge && result) { setError(""); request(reply => bridge.play(result.key, reply)).catch(showError) }
  }, [bridge, results, stopPreview, showError])
  const stopScenes = useCallback(() => {
    if (bridge) request(reply => bridge.stopScenes(reply)).catch(showError)
  }, [bridge, showError])
  // 장면 결과는 글자 결과 뒤에 따로 모은다. 첫 장면 결과 앞에 묶음 이름을 둔다.
  const firstScene = useMemo(() => results.findIndex(result => result.group === "scene"), [results])
  const sceneCount = firstScene < 0 ? 0 : results.length - firstScene
  const rows = useMemo(() => results.map((result, index) => [index === firstScene && <div key="scene-heading" role="presentation" className="px-1 pt-3 pb-1 text-label-strong text-muted-foreground">장면 · 색인한 영상에서 검색어와 닮은 장면</div>, <ResultRow key={result.key} id={`search-result-${index}`} selected={index === selectedIndex} stale={pending} onClick={() => { if (pending) return; select(index); document.getElementById("search-results")?.focus({ preventScroll: true }); play(index) }}>
    <div className="min-w-0 flex-1 space-y-1"><p title={result.title.map(part => part.text).join("")} className="line-clamp-2 wrap-anywhere text-body-strong"><MatchedText parts={result.title} /></p>
      <div className="flex flex-wrap items-center gap-3"><StatusBadge variant={result.languageLabel !== null ? "outline" : undefined}>{result.source}</StatusBadge>{result.languageLabel !== null && <StatusBadge variant="outline">{result.languageLabel}</StatusBadge>}{result.start !== null && <span className="text-label-strong text-foreground tabular-nums">{timestamp(result.start)}</span>}{result.missing && <span className="text-label text-muted-foreground">파일 없음</span>}</div>
      {result.group !== "scene" && <p className="whitespace-pre-wrap wrap-anywhere text-body"><MatchedText parts={result.text} /></p>}</div>
  </ResultRow>]), [results, selectedIndex, pending, select, play, firstScene])
  const state = data?.state ?? "empty"
  const scenesPending = !pending && (data?.scenes.preparing ?? false)
  const quiet = (pending || scenesPending) && !results.length
  const empty = state === "preparing" ? ["검색 색인을 준비하고 있습니다", "처음 한 번만 걸립니다. 준비가 끝나면 입력한 검색어로 바로 찾습니다."]
    : state === "no-results" ? ["검색 결과가 없습니다", "다른 낱말로 찾거나 더 짧게 입력해 보세요."]
    : state === "error" ? ["검색하지 못했습니다", data?.error ?? ""]
    : ["찾을 내용을 입력하세요", "제목, 파일 이름, 태그, 메모, 원어·번역·다듬은·외부 자막을 한 번에 찾습니다. 장면을 색인한 영상은 '바닷가를 걷는 사람'처럼 장면을 말로 써서 찾을 수 있습니다."]
  return <main aria-label="검색" className="flex h-full max-w-content flex-col gap-3 p-4">
    <PageHeader title="검색" />
    <SearchInput id="search-query" aria-label="검색어" placeholder="제목 · 파일 이름 · 태그 · 메모 · 자막 내용 · 장면" value={query}
      onCompositionStart={() => { composing.current = true; clearTimeout(timer.current); setPending(true) }}
      onCompositionEnd={event => { composing.current = false; change(event.currentTarget.value) }}
      onChange={event => change(event.target.value)}
      onKeyDown={event => {
        if (composing.current || event.nativeEvent.isComposing || event.keyCode === 229 || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return
        if (event.key === "ArrowDown" || event.key === "Enter") {
          event.preventDefault()
          if (pending) { focusAfterSearch.current = true; find(query) }
          else if (results.length) document.getElementById("search-results")?.focus()
          else if (scenesPending) focusAfterSearch.current = true
        }
      }} />
    <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1"><p className="text-label text-muted-foreground">띄어쓰기와 대소문자를 구분하지 않습니다.</p><KeyHints label="검색 결과 키" items={searchHints} /></div>
    {/* 재생 요청 실패와 검색 실패를 같은 자리에 쌓는다. 아래 상태 줄에는 실패 문구를 되풀이하지 않는다. */}
    <NoticeStack layout="yield" items={[
      error && { tone: "error", message: error, onDismiss: () => setError("") },
      !pending && state === "error" && { tone: "error", message: `검색 실패: ${data?.error}` },
    ]} />
    {/* 목록 안쪽 여백(p-1)은 선택 테두리·초점 윤곽선 자리다. 같은 폭의 음수 여백으로 행 가장자리를 머리글에 맞춘다. */}
    <div id="search-results" role="listbox" aria-label="검색 결과" aria-busy={pending || scenesPending || state === "preparing"} aria-activedescendant={results.length ? `search-result-${selectedIndex}` : undefined} tabIndex={0}
      onScroll={event => { if (event.currentTarget.offsetParent) scroll.current = event.currentTarget.scrollTop }}
      onBlur={stopPreview}
      onKeyDown={event => previewKey(event, pending ? undefined : results[selectedIndex ?? -1]?.key) || listKey(event, pending ? 0 : results.length, selectedIndex ?? 0, select, () => play(selectedIndex ?? -1))}
      className="-mx-1 min-h-32 flex-1 space-y-1.5 overflow-y-auto rounded-lg p-1">
      {results.length ? rows : !quiet && <EmptyState variant="page" title={empty[0]} description={empty[1]} />}
    </div>
    <SearchPreviewFrame box={previewBox} />
    {/* 상태 줄은 비어도 한 줄 높이를 지킨다. 기다림 표시는 앞 문구가 있을 때만 띄워 놓는다. */}
    <div className="flex min-h-line-body flex-wrap items-center text-body text-muted-foreground">
      {(pending || state !== "error") && <p role="status">{quiet ? "" : state === "preparing" ? "검색 색인 준비 중…" : state === "empty" ? "검색어를 입력하세요." : `검색 결과 ${results.length}개${sceneCount ? ` (장면 ${sceneCount}개)` : ""}`}{!quiet && data?.truncated && ` · 글자 결과는 최대 ${data.limit}개까지 표시합니다. 결과가 많습니다. 더 길게 입력하세요.`}{!quiet && data?.scenes.truncated && ` · 장면은 한 번에 가장 닮은 ${data.scenes.limit}개까지 찾습니다.`}</p>}
      <PendingStatus pending={searching || scenesPending} label={searching ? "검색 중…" : "장면 찾는 중…"} size="sm" className={quiet ? undefined : "ms-3"} />
    </div>
    {/* 장면 색인 진행·모델 준비 한 줄. 색인 중이면 멈출 수 있다. 저장한 장면은 남아 다음에 이어서 색인한다. */}
    {data?.scenes.line && <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-label text-muted-foreground">
      <p role="status" className="min-w-0 wrap-anywhere">{data.scenes.line}</p>
      {data.scenes.device && <StatusBadge variant="outline">{data.scenes.device}</StatusBadge>}
      {data.scenes.deviceNotice && <p role="status" className="min-w-0 wrap-anywhere">{data.scenes.deviceNotice}</p>}
      {data.scenes.running && <Button size="xs" variant="outline" onClick={stopScenes}>색인 멈추기</Button>}
    </div>}
    {data?.scenes.failure && <p role="status" className="min-w-0 wrap-anywhere text-label text-muted-foreground">{data.scenes.failure}</p>}
  </main>
}

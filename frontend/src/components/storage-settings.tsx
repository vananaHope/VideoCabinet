import { useCallback, useEffect, useRef, useState } from "react"
import { request } from "@/bridge"
import type {
  SettingsBridge,
  StorageCategory,
  StorageCategorySummaryData,
  StorageData,
  StorageKindResultData,
} from "@/bridge-types"
import { ConfirmDialog, StatusBadge } from "@/components/page-parts"
import { SettingsCard, SettingsSection } from "@/components/settings-parts"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Notice, NoticeStack } from "@/components/ui/notice"
import { useGenerationGuard } from "@/lib/generation"
import { useLayoutChange } from "@/lib/layout-change"

const operationMessages: Record<string, string> = {
  clean: "선택한 항목을 정리하는 중…",
  refresh: "정리 가능한 용량을 계산하는 중…",
}

function isStorageCategory(value: string): value is StorageCategory {
  return value === "excluded" || value === "orphan" || value === "missing"
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function formatBytes(bytes: number): string {
  const value = Number.isFinite(bytes) && bytes > 0 ? bytes : 0
  if (value < 1024) return `${Math.round(value).toLocaleString("ko-KR")} B`
  const kb = value / 1024
  if (kb < 1024) return `${kb.toLocaleString("ko-KR", { minimumFractionDigits: 1, maximumFractionDigits: 1 })} KB`
  const mb = kb / 1024
  if (mb < 1024) return `${mb.toLocaleString("ko-KR", { minimumFractionDigits: 1, maximumFractionDigits: 1 })} MB`
  const gb = mb / 1024
  return `${gb.toLocaleString("ko-KR", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} GB`
}

function targetCountLabel(category: StorageCategorySummaryData): string {
  const count = category.targetCount.toLocaleString("ko-KR")
  return category.category === "orphan" ? `항목 ${count}개` : `영상 ${count}편`
}

function kindResultText(result: StorageKindResultData): string {
  const parts = [`정리 ${result.cleaned.toLocaleString("ko-KR")}건`]
  if (result.skipped > 0) parts.push(`건너뜀 ${result.skipped.toLocaleString("ko-KR")}건`)
  if (result.failed > 0) parts.push(`실패 ${result.failed.toLocaleString("ko-KR")}건`)
  parts.push(formatBytes(result.reclaimedBytes))
  return parts.join(" · ")
}

export function StorageSettings({ bridge, active, pageVisible }: { bridge: SettingsBridge; active: boolean; pageVisible: boolean }) {
  const [data, setData] = useState<StorageData | null>(null)
  const [selected, setSelected] = useState<Record<StorageCategory, boolean> | null>(null)
  const [confirm, setConfirm] = useState(false)
  const [error, setError] = useState("")
  const [dismissed, setDismissed] = useState<string[]>([])
  const [sending, setSending] = useState(false)
  const fresh = useGenerationGuard()
  const section = useRef<HTMLElement>(null)
  const lastOperation = useRef("")
  const cleanRequested = useRef(false)
  const returnFocus = useRef<HTMLElement | null>(null)
  const visible = active && pageVisible

  useLayoutChange(active, data, error, dismissed)

  const received = useCallback((next: StorageData) => {
    if (!fresh(next)) return
    if (next.busy) {
      lastOperation.current = next.operation
    } else if (cleanRequested.current && (next.lastResult || next.error)) {
      lastOperation.current = "clean"
      cleanRequested.current = false
    } else if (lastOperation.current === "clean") {
      cleanRequested.current = false
    }
    setSelected(previous => {
      if (previous !== null) return previous
      const initial: Record<StorageCategory, boolean> = { excluded: false, orphan: false, missing: false }
      for (const item of next.categories) {
        if (isStorageCategory(item.category)) initial[item.category] = item.defaultSelected
      }
      return initial
    })
    setData(next)
  }, [fresh])

  useEffect(() => {
    let disposed = false
    const handle = (next: StorageData) => { if (!disposed) received(next) }
    const changed = (json: string) => handle(JSON.parse(json))
    bridge.storageChanged.connect(changed)
    bridge.storageSnapshot(json => {
      if (disposed) return
      try {
        const parsed = JSON.parse(json) as Partial<StorageData>
        if (typeof parsed.generation === "number") handle(parsed as StorageData)
        else if (parsed.error) setError(parsed.error)
      } catch (err) {
        setError(messageOf(err))
      }
    })
    return () => { disposed = true; bridge.storageChanged.disconnect(changed) }
  }, [bridge, received])

  useEffect(() => {
    if (!visible) return
    let disposed = false
    request<unknown>(reply => bridge.storageRefresh(reply))
      .then(result => {
        if (disposed) return
        if (result && typeof result === "object" && "generation" in result) received(result as StorageData)
      })
      .catch(err => { if (!disposed) setError(messageOf(err)) })
    return () => { disposed = true }
  }, [bridge, visible, received])

  useEffect(() => {
    if (data?.busy) return
    const operation = lastOperation.current
    lastOperation.current = ""
    if (!visible || operation !== "clean") return
    const resultHeading = !data?.error && data?.lastResult
      ? section.current?.querySelector<HTMLElement>("[data-storage-result]")
      : null
    const trigger = returnFocus.current?.isConnected
      ? returnFocus.current
      : section.current?.querySelector<HTMLElement>("[data-storage-clean]")
    const target = resultHeading ?? trigger
    requestAnimationFrame(() => {
      if (target?.isConnected) {
        target.focus()
        target.scrollIntoView({ block: "nearest" })
      }
    })
  }, [data, active])

  function toggleCategory(category: StorageCategory, checked: boolean) {
    setSelected(previous => ({
      excluded: previous?.excluded ?? false,
      orphan: previous?.orphan ?? false,
      missing: previous?.missing ?? false,
      [category]: checked,
    }))
  }

  async function refresh() {
    setError("")
    setDismissed([])
    setSending(true)
    try {
      const result = await request<unknown>(reply => bridge.storageRefresh(reply))
      if (result && typeof result === "object" && "generation" in result) received(result as StorageData)
    } catch (err) {
      setError(messageOf(err))
    } finally {
      setSending(false)
    }
  }

  async function clean(categoriesToClean: StorageCategory[]) {
    if (categoriesToClean.length === 0) return
    setError("")
    setDismissed([])
    setSending(true)
    cleanRequested.current = true
    try {
      const result = await request<unknown>(reply => bridge.storageClean(JSON.stringify(categoriesToClean), reply))
      if (result && typeof result === "object" && "generation" in result) received(result as StorageData)
    } catch (err) {
      cleanRequested.current = false
      setError(messageOf(err))
      const trigger = returnFocus.current?.isConnected
        ? returnFocus.current
        : section.current?.querySelector<HTMLElement>("[data-storage-clean]")
      requestAnimationFrame(() => { if (trigger?.isConnected) trigger.focus() })
    } finally {
      setSending(false)
    }
  }

  if (!data || !selected) {
    return error
      ? <Notice hidden={!active} tone="error">{error}</Notice>
      : <p hidden={!active} role="status" className="text-body text-muted-foreground">저장 공간 정보를 불러오는 중…</p>
  }

  const busy = data.busy || sending
  const cleaning = (data.busy && data.operation === "clean") || sending
  const totalCategoryCount = data.categories.reduce((sum, item) => sum + item.totalCount, 0)
  const selectedItems = data.categories.filter(item => isStorageCategory(item.category) && selected[item.category])
  const selectedCategories = selectedItems.map(item => item.category).filter(isStorageCategory)
  const selectedTotalCount = selectedItems.reduce((sum, item) => sum + item.totalCount, 0)
  const selectedTotalBytes = selectedItems.reduce((sum, item) => sum + item.totalBytes, 0)
  const selectedLabels = selectedItems.map(item => item.label)
  const cleanDisabled = busy || Boolean(data.lockReason) || selectedCategories.length === 0 || selectedTotalCount === 0

  const labelByCategory = new Map<string, string>(data.categories.map(item => [item.category, item.label]))
  const lastResult = data.lastResult
  const resultHasWarning = lastResult
    ? (lastResult.sceneIndex.failed + lastResult.thumbnails.failed + lastResult.previews.failed > 0
      || lastResult.sceneIndex.skipped + lastResult.thumbnails.skipped + lastResult.previews.skipped > 0
      || Boolean(lastResult.compactionWarning))
    : false
  const cleanedCategoryLabels = lastResult
    ? lastResult.categories.map(cat => labelByCategory.get(cat) ?? cat)
    : []

  const confirmDescription = `선택한 분류(${selectedLabels.join(", ")})의 캐시와 장면 색인을 정리합니다(예상 확보 용량 ${formatBytes(selectedTotalBytes)}). 태그·하이라이트·시청 기록·자막·번역·시리즈와 원본 영상 파일은 그대로 남습니다.${selected.missing ? " 파일 없음 영상의 라이브러리 카드 썸네일은 빈 썸네일로 바뀝니다." : ""}`

  return (
    <SettingsSection
      ref={section}
      hidden={!active}
      aria-label="저장 공간 설정"
      className="mb-4"
      title="저장 공간"
      description="다시 만들 수 있는 캐시(썸네일·미리보기 장면)와 장면 색인만 직접 정리합니다. 사용자 기록과 원본 영상 파일은 건드리지 않습니다."
    >
      <NoticeStack items={[
        data.busy && { tone: "info", message: operationMessages[data.operation] ?? "처리 중…" },
        error && { tone: "error", message: error, onDismiss: () => setError("") },
        !error && data.error && !dismissed.includes(data.error) && {
          tone: "error",
          message: data.error,
          onDismiss: () => setDismissed(list => [...list, data.error]),
        },
        data.warning && { tone: "warning", message: data.warning },
        data.lockReason && { tone: "warning", message: data.lockReason },
      ]} />

      <SettingsCard
        aria-label="정리 가능 용량 요약"
        title="정리 가능한 캐시와 장면 색인"
        badge={<>
          <StatusBadge variant="muted">
            <span className="tabular-nums">{data.loaded ? formatBytes(data.totalBytes) : "계산 중…"}</span>
          </StatusBadge>
          {data.lockReason && <StatusBadge variant="warning">작업 진행 중 잠금</StatusBadge>}
        </>}
        description={!data.loaded
          ? "정리 가능한 용량을 계산하는 중입니다."
          : data.totalBytes === 0 && totalCategoryCount === 0
            ? "정리할 캐시나 장면 색인이 없습니다."
            : <span className="tabular-nums">예상 확보 용량 {formatBytes(data.totalBytes)}</span>}
        control={
          <Button variant="outline" data-storage-refresh disabled={busy} onClick={() => void refresh()}>
            새로고침
          </Button>
        }
      />

      {data.categories.map(cat => {
        if (!isStorageCategory(cat.category)) return null
        const category = cat.category
        const checkboxId = `storage-category-${category}`
        const descriptionId = `storage-category-desc-${category}`
        return (
          <SettingsCard
            key={category}
            data-storage-category={category}
            icon={
              <Checkbox
                id={checkboxId}
                className="mt-1 self-start"
                checked={selected[category]}
                disabled={cleaning}
                aria-describedby={descriptionId}
                onCheckedChange={checked => toggleCategory(category, checked === true)}
              />
            }
            labelFor={checkboxId}
            title={cat.label}
            badge={<>
              <StatusBadge variant="muted">
                <span className="tabular-nums">{targetCountLabel(cat)}</span>
              </StatusBadge>
              <StatusBadge variant={cat.totalBytes > 0 ? "outline" : "muted"}>
                <span className="tabular-nums">{formatBytes(cat.totalBytes)}</span>
              </StatusBadge>
            </>}
            description={cat.description}
            descriptionId={descriptionId}
          >
            {cat.warning && <Notice tone="warning" role="note" clamp={false}>{cat.warning}</Notice>}
            <dl className="grid grid-cols-1 gap-x-4 gap-y-1 text-body sm:grid-cols-3">
              <div className="min-w-0">
                <dt className="text-label text-muted-foreground">장면 색인</dt>
                <dd className="tabular-nums">{cat.sceneIndex.count.toLocaleString("ko-KR")}건 · {formatBytes(cat.sceneIndex.bytes)}</dd>
              </div>
              <div className="min-w-0">
                <dt className="text-label text-muted-foreground">썸네일</dt>
                <dd className="tabular-nums">{cat.thumbnails.count.toLocaleString("ko-KR")}건 · {formatBytes(cat.thumbnails.bytes)}</dd>
              </div>
              <div className="min-w-0">
                <dt className="text-label text-muted-foreground">미리보기 장면</dt>
                <dd className="tabular-nums">{cat.previews.count.toLocaleString("ko-KR")}건 · {formatBytes(cat.previews.bytes)}</dd>
              </div>
            </dl>
          </SettingsCard>
        )
      })}

      <SettingsCard
        aria-label="선택 항목 정리"
        title="선택 항목 정리"
        description={selectedCategories.length === 0
          ? "정리할 분류를 하나 이상 선택하세요."
          : <span className="tabular-nums">
            선택한 분류 {selectedCategories.length}개 · 정리 대상 {selectedTotalCount.toLocaleString("ko-KR")}건 · 예상 확보 용량 {formatBytes(selectedTotalBytes)}
          </span>}
        control={
          <Button
            variant="destructive-outline"
            data-storage-clean
            disabled={cleanDisabled}
            onClick={() => {
              returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
              setConfirm(true)
            }}
          >
            선택 항목 정리
          </Button>
        }
        note="사용자 기록(태그·하이라이트·시청 기록·자막·번역·시리즈)과 원본 영상 파일은 건드리지 않습니다."
      />

      {lastResult && (
        <SettingsCard
          aria-label="정리 결과 요약"
          title="정리 완료"
          titleProps={{ tabIndex: -1, "data-storage-result": true }}
          badge={
            <StatusBadge variant={resultHasWarning ? "warning" : "success"}>
              <span className="tabular-nums">실제 회수 {formatBytes(lastResult.reclaimedBytes)}</span>
            </StatusBadge>
          }
          description={cleanedCategoryLabels.length > 0 ? `정리한 분류: ${cleanedCategoryLabels.join(", ")}` : undefined}
          note='정리한 영상의 장면 색인은 저절로 다시 만들지 않습니다. 필요할 때 영상 메뉴의 "장면 색인 만들기"로 다시 색인하세요. 썸네일은 제외 해제·파일 다시 연결 시, 미리보기 장면은 다시 재생할 때 자동으로 다시 만들어집니다.'
        >
          <dl className="grid grid-cols-1 gap-x-4 gap-y-1 text-body sm:grid-cols-3">
            <div className="min-w-0">
              <dt className="text-label text-muted-foreground">장면 색인</dt>
              <dd className="tabular-nums">{kindResultText(lastResult.sceneIndex)}</dd>
            </div>
            <div className="min-w-0">
              <dt className="text-label text-muted-foreground">썸네일</dt>
              <dd className="tabular-nums">{kindResultText(lastResult.thumbnails)}</dd>
            </div>
            <div className="min-w-0">
              <dt className="text-label text-muted-foreground">미리보기 장면</dt>
              <dd className="tabular-nums">{kindResultText(lastResult.previews)}</dd>
            </div>
          </dl>
          {lastResult.compactionWarning && (
            <Notice tone="warning" role="note" clamp={false}>{lastResult.compactionWarning}</Notice>
          )}
        </SettingsCard>
      )}

      <ConfirmDialog
        open={confirm}
        onOpenChange={setConfirm}
        title="선택한 캐시와 장면 색인을 정리할까요?"
        description={confirmDescription}
        confirmLabel="정리 실행"
        variant="destructive"
        confirmDisabled={cleanDisabled}
        onConfirm={() => void clean(selectedCategories)}
      />
    </SettingsSection>
  )
}

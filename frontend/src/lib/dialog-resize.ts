type Size = readonly [width: number, height: number]

const expectedSizes: Size[] = []
let lastAutoSize: Size | null = null
let pendingBeforeContainer: Size | null = null
let ignoringContainerResize = false
let clearIgnoreTimer: number | null = null

function pushExpected(width: number, height: number) {
  const last = expectedSizes[expectedSizes.length - 1]
  if (last && last[0] === width && last[1] === height) return
  expectedSizes.push([width, height])
}

function clampToMax(value: number, property: string) {
  const max = Number.parseFloat(document.documentElement.style.getPropertyValue(property))
  const clamped = Number.isFinite(max) && max > 0 ? Math.min(value, max) : value
  return Math.max(1, clamped)
}

function absorbAutoSize() {
  const raw = document.documentElement.dataset.dialogAutoSize
  if (raw) {
    delete document.documentElement.dataset.dialogAutoSize
    const match = /^(\d+)x(\d+)$/.exec(raw)
    if (match) pushExpected(Number(match[1]), Number(match[2]))
  }
  if (pendingBeforeContainer) {
    const [width, height] = pendingBeforeContainer
    pendingBeforeContainer = null
    pushExpected(clampToMax(width, '--dialog-max-width'), clampToMax(height, '--dialog-max-height'))
  }
}

function clearIgnoring() {
  ignoringContainerResize = false
  if (clearIgnoreTimer !== null) {
    window.clearTimeout(clearIgnoreTimer)
    clearIgnoreTimer = null
  }
}

function markIgnoring() {
  // 브라우저는 네이티브 resize의 각 리스너 사이에 마이크로태스크 체크포인트를 실행하므로
  // queueMicrotask 대신 다음 태스크에서 해제하고, 그 전 사용자 입력·window.blur가 오면 즉시 해제한다.
  ignoringContainerResize = true
  if (clearIgnoreTimer !== null) window.clearTimeout(clearIgnoreTimer)
  clearIgnoreTimer = window.setTimeout(() => {
    clearIgnoreTimer = null
    ignoringContainerResize = false
  }, 0)
}

export function expectContainerResize(width: number, height: number) {
  if (document.documentElement.dataset.dialogContainer !== 'true') {
    pendingBeforeContainer = [width, height]
    return
  }
  absorbAutoSize()
  const targetWidth = clampToMax(width, '--dialog-max-width')
  const targetHeight = clampToMax(height, '--dialog-max-height')
  if (expectedSizes.length === 0 && window.innerWidth === targetWidth && window.innerHeight === targetHeight) return
  pushExpected(targetWidth, targetHeight)
}

export function resetExpectedContainerResizes() {
  expectedSizes.length = 0
  lastAutoSize = null
  pendingBeforeContainer = null
  clearIgnoring()
}

export function isContainerAutoResizing() {
  return ignoringContainerResize
}

if (typeof window !== 'undefined') {
  // 재생 중 DialogContainer 자동 크기 조정이 일으키는 window.resize만 식별해 열린 Select가 닫히지 않게 한다.
  window.addEventListener('resize', () => {
    if (document.documentElement.dataset.dialogContainer !== 'true') {
      resetExpectedContainerResizes()
      return
    }
    absorbAutoSize()
    const width = window.innerWidth
    const height = window.innerHeight
    const matched = expectedSizes.findIndex(([w, h]) => Math.abs(w - width) <= 1 && Math.abs(h - height) <= 1)
    if (matched >= 0) {
      markIgnoring()
      lastAutoSize = [width, height]
      if (matched === expectedSizes.length - 1) expectedSizes.length = 0
      else expectedSizes.splice(0, matched + 1)
      return
    }
    if (lastAutoSize && lastAutoSize[0] === width && lastAutoSize[1] === height) {
      markIgnoring()
      return
    }
    resetExpectedContainerResizes()
  }, true)
  window.addEventListener('blur', event => { if (event.target === window) clearIgnoring() }, true)
  window.addEventListener('keydown', clearIgnoring, true)
  window.addEventListener('pointerdown', clearIgnoring, true)
  window.addEventListener('pointerup', clearIgnoring, true)
  window.addEventListener('click', clearIgnoring, true)
}

import { useLayoutEffect, useRef } from 'react'
import { request, type ShellBridge } from '@/bridge'
import type { DialogSnapshot, HighlightUndoData } from '@/bridge-types'
import { Button } from '@/components/ui/button'
import { Notice } from '@/components/ui/notice'
import { useDialogs } from '@/dialogs/use-dialogs'
import { focusPage } from '@/lib/page-focus'

/** 방금 한 일의 되돌리기 안내. 셸이 8초 뒤나 다음 일을 했을 때 거둔다. compact는 대화상자 단추 줄용 크기다. */
export function UndoNotice({ label, message, compact, onUndo }: { label: string; message: string; compact?: boolean; onUndo: () => void }) {
  return <Notice tone="success" size={compact ? 'compact' : 'default'} className={compact ? 'items-center' : undefined} aria-label={label}
    action={<Button size="xs" variant="outline" onClick={onUndo}>되돌리기</Button>}>{message}</Notice>
}

/** 일괄 태그 부착의 되돌리기. 대화상자를 닫은 뒤 남은 시간 동안 셸 안내에 이어 보인다. */
export function ShellTagUndo({ page, onError }: { page: string; onError: (error: string) => void }) {
  const { bridge, state } = useDialogs()
  const undo = state.tag_undo
  if (!bridge || state.dialog || !undo) return null
  return <ShellUndo key={undo.id} label="태그 붙이기 되돌리기" message={undo.message} page={page} onError={onError}
    undo={() => request<DialogSnapshot>(reply => bridge.undoTags(undo.id, reply))} />
}

/** 검색 미리보기에서 저장한 하이라이트의 되돌리기. */
export function ShellHighlightUndo({ bridge, undo, page, onError }: { bridge: ShellBridge | null; undo: HighlightUndoData | null; page: string; onError: (error: string) => void }) {
  if (!bridge || !undo) return null
  return <ShellUndo key={undo.id} label="하이라이트 저장 되돌리기" message={undo.message} page={page} onError={onError}
    undo={() => request(reply => bridge.undoHighlight(undo.id, reply))} />
}

function ShellUndo({ label, message, page, undo, onError }: { label: string; message: string; page: string; undo: () => Promise<unknown>; onError: (error: string) => void }) {
  const busy = useRef(false)
  const section = useRef<HTMLElement>(null)
  // 단추에 초점이 있는 채 안내가 사라지면 초점을 지금 탭으로 돌려 body로 빠지지 않게 한다. 정리 함수는 요소가 문서에서 빠지기 전에 돈다.
  useLayoutEffect(() => {
    const element = section.current
    return () => { if (element?.contains(document.activeElement)) focusPage(page, 'resume') }
  }, [page])
  async function send() {
    if (busy.current) return
    busy.current = true
    try { await undo() }
    catch (error) { onError(String(error)) }
    finally { busy.current = false }
  }
  return <section ref={section}><UndoNotice label={label} message={message} onUndo={() => void send()} /></section>
}

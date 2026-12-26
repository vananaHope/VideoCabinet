import { useRef } from 'react'
import { request } from '@/bridge'
import type { DialogSnapshot, DialogsBridge, TagUndoData } from '@/bridge-types'
import { Button } from '@/components/ui/button'
import { Notice } from '@/components/ui/notice'
import { useDialogs } from '@/dialogs/use-dialogs'
import { useFocusReturn } from '@/lib/page-focus'

/** 방금 한 일괄 태그 부착의 되돌리기 안내. 셸이 8초 뒤나 다음 일괄 부착 때 거둔다. compact는 대화상자 단추 줄용 크기다. */
export function TagUndoNotice({ undo, compact, onUndo }: { undo: TagUndoData; compact?: boolean; onUndo: () => void }) {
  return <Notice tone="success" size={compact ? 'compact' : 'default'} className={compact ? 'items-center' : undefined} aria-label="태그 붙이기 되돌리기"
    action={<Button size="xs" variant="outline" onClick={onUndo}>되돌리기</Button>}>{undo.message}</Notice>
}

/** 대화상자를 닫은 뒤 남은 시간 동안 셸 안내에 이어 보인다. */
export function ShellTagUndo({ page, onError }: { page: string; onError: (error: string) => void }) {
  const { bridge, state } = useDialogs()
  if (!bridge || state.dialog || !state.tag_undo) return null
  return <ShellNotice key={state.tag_undo.id} bridge={bridge} undo={state.tag_undo} page={page} onError={onError} />
}

function ShellNotice({ bridge, undo, page, onError }: { bridge: DialogsBridge; undo: TagUndoData; page: string; onError: (error: string) => void }) {
  const busy = useRef(false)
  const section = useRef<HTMLElement>(null)
  useFocusReturn(section, page)
  async function send() {
    if (busy.current) return
    busy.current = true
    try { await request<DialogSnapshot>(reply => bridge.undoTags(undo.id, reply)) }
    catch (error) { onError(String(error)) }
    finally { busy.current = false }
  }
  return <section ref={section}><TagUndoNotice undo={undo} onUndo={() => void send()} /></section>
}

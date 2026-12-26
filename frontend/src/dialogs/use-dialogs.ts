import { useEffect, useState } from 'react'
import { connectBridge, request } from '@/bridge'
import type { DialogSnapshot, DialogsBridge } from '@/bridge-types'

/** 대화상자 층의 상태. 대화상자와 셸 안내(태그 되돌리기)가 함께 쓴다. bridge는 첫 상태를 받은 뒤에 있다. */
export function useDialogs() {
  const [bridge, setBridge] = useState<DialogsBridge | null>(null)
  const [state, setState] = useState<DialogSnapshot>({ dialog: null, tag_undo: null })
  useEffect(() => {
    let live = true
    let disconnect = () => {}
    connectBridge().then(async ({ dialogs }) => {
      if (!live) return
      const changed = (json: string) => setState(JSON.parse(json))
      dialogs.dialogsChanged.connect(changed)
      disconnect = () => dialogs.dialogsChanged.disconnect(changed)
      const initial = await request<DialogSnapshot>(reply => dialogs.snapshot(reply))
      if (live) { setBridge(dialogs); setState(initial) }
    })
    return () => { live = false; disconnect() }
  }, [])
  return { bridge, state }
}

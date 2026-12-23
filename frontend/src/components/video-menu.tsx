import { Fragment, type ReactNode } from "react"
import { ContextMenu, ContextMenuTrigger, ContextMenuContent, ContextMenuItem } from "@/components/ui/context-menu"
import { actions, lockedDuringScan, type Action } from "@/bridge"

/** 그 영상이 든 폴더로 가는 메뉴 항목. 코어의 작업이 아니라 화면의 이동이라 작업 목록(actions)에 없고, 메뉴에서는 이 작업 바로 뒤에 놓인다. */
export const SHOW_IN_FOLDER = { label: "폴더에서 보기", after: "play" as Action }

export function VideoMenu({ id, scanning, onAction, onShowInFolder, children }: { id: number; scanning: boolean; onAction: (action: Action, id: number) => void; onShowInFolder: (id: number) => void; children: ReactNode }) {
  return <ContextMenu>
    <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
    <ContextMenuContent>
      {actions.map(([name, title]) => <Fragment key={name}>
        <ContextMenuItem variant={name === "exclude" ? "destructive" : "default"} disabled={scanning && lockedDuringScan(name)} onSelect={() => onAction(name, id)}>{title}</ContextMenuItem>
        {name === SHOW_IN_FOLDER.after && <ContextMenuItem onSelect={() => onShowInFolder(id)}>{SHOW_IN_FOLDER.label}</ContextMenuItem>}
      </Fragment>)}
    </ContextMenuContent>
  </ContextMenu>
}

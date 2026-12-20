import type { ReactNode } from "react"
import { ContextMenu, ContextMenuContent, ContextMenuItem, ContextMenuSeparator, ContextMenuTrigger } from "@/components/ui/context-menu"
import { libraryFolderActions, type LibraryFolderAction } from "@/bridge-types"

const title = (name: LibraryFolderAction) => libraryFolderActions.find(([action]) => action === name)?.[1] ?? name

/**
 * 폴더 메뉴의 항목. 폴더 패널의 행과 격자의 폴더 카드가 같은 항목을 같은 순서로 쓴다.
 * - 위치로 만든 폴더(disk)에만 Windows 탐색기에서 열기·위치 복사·이 폴더 다시 검사가 있다. 영상 전체와 직접 추가·파일 없음은 디스크의 폴더가 아니다.
 * - 하위 폴더 모두 펴기·접기는 폴더 패널에만 있다(onExpandAll). 격자에는 펼침이 없다.
 * 보일 항목이 하나도 없는 폴더는 메뉴를 열지 않는다(hasFolderMenu).
 */
export function FolderMenuItems({ folder, disk, scanning, onAction, onExpandAll }: {
  folder: string
  disk: boolean
  scanning: boolean
  onAction: (name: LibraryFolderAction, folder: string) => void
  onExpandAll?: (expand: boolean) => void
}) {
  return <>
    {disk && (["open", "copy"] as const).map(name => <ContextMenuItem key={name} onSelect={() => onAction(name, folder)}>{title(name)}</ContextMenuItem>)}
    {disk && onExpandAll && <ContextMenuSeparator />}
    {onExpandAll && <>
      <ContextMenuItem onSelect={() => onExpandAll(true)}>하위 폴더 모두 펴기</ContextMenuItem>
      <ContextMenuItem onSelect={() => onExpandAll(false)}>하위 폴더 모두 접기</ContextMenuItem>
    </>}
    {disk && <>
      <ContextMenuSeparator />
      {/* 검사는 한 번에 하나만 돈다. 검사 중에는 고를 수 없다. */}
      <ContextMenuItem disabled={scanning} onSelect={() => onAction("rescan", folder)}>{title("rescan")}</ContextMenuItem>
    </>}
  </>
}

/** 격자의 폴더 카드에 붙는 메뉴. 폴더 카드는 늘 위치로 만든 폴더다. */
export function FolderMenu({ folder, scanning, onAction, children }: {
  folder: string; scanning: boolean; onAction: (name: LibraryFolderAction, folder: string) => void; children: ReactNode
}) {
  return <ContextMenu>
    <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
    <ContextMenuContent><FolderMenuItems folder={folder} disk scanning={scanning} onAction={onAction} /></ContextMenuContent>
  </ContextMenu>
}

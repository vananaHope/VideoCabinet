import type { KeyboardEvent } from "react"
import { Button } from "@/components/ui/button"
import { Dialog, DialogBody, DialogClose, DialogContent, DialogFooter, DialogHeader } from "@/components/ui/dialog"
import { listFrame, listRow } from "@/components/ui/list"
import type { LibraryFolder } from "@/bridge-types"

/** "폴더에서 보기"에서 고를 것. 같은 영상이 여러 폴더에 있을 때만 묻는다. */
export type VideoFoldersChoice = { videoId: number; title: string; folders: readonly LibraryFolder[] }

/** 여러 위치에 있는 영상을 어느 폴더에서 볼지 고르는 창. 폴더는 폴더 패널과 같은 순서다. */
export function VideoFoldersDialog({ choice, onChoose, onClose }: {
  choice: VideoFoldersChoice | null
  onChoose: (folder: string, videoId: number) => void
  onClose: () => void
}) {
  // 행은 단추라 Tab으로도 옮겨 다닌다. 목록처럼 ↑/↓로도 옮긴다.
  function keyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return
    event.preventDefault()
    const rows = Array.from(event.currentTarget.querySelectorAll<HTMLElement>("button"))
    const index = rows.indexOf(document.activeElement as HTMLElement)
    rows[Math.max(0, Math.min(rows.length - 1, index + (event.key === "ArrowDown" ? 1 : -1)))]?.focus()
  }
  return <Dialog open={choice !== null} onOpenChange={open => { if (!open) onClose() }}>
    {choice && <DialogContent size="compact">
      <DialogHeader title="폴더에서 보기" description={`${choice.title ? `"${choice.title}"은(는)` : "이 영상은"} 여러 위치에 있습니다. 볼 폴더를 고르세요.`} />
      <DialogBody>
        <div role="group" aria-label="이 영상이 든 폴더" className={listFrame()} onKeyDown={keyDown}>
          {choice.folders.map(folder => <button key={folder.id} type="button" className={listRow({ selected: false, layout: "stacked" })} onClick={() => onChoose(folder.id, choice.videoId)}>
            <span className="truncate">{folder.name}</span>
            {/* 직접 추가·파일 없음은 위치로 만든 폴더가 아니라 이름뿐이다. */}
            {folder.kind === "folder" && <span className="text-label text-muted-foreground wrap-anywhere">{folder.path}</span>}
          </button>)}
        </div>
      </DialogBody>
      <DialogFooter><DialogClose asChild><Button variant="outline">취소</Button></DialogClose></DialogFooter>
    </DialogContent>}
  </Dialog>
}

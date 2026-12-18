import type { ComponentProps } from "react"
import type { VariantProps } from "class-variance-authority"
import { Folder } from "lucide-react"
import { cardVariants } from "@/components/video-card"
import type { LibraryFolderCard } from "@/bridge-types"
import { formatDate } from "@/lib/dates"

type Props = Omit<ComponentProps<"button">, "className"> & VariantProps<typeof cardVariants> & { folder: LibraryFolderCard }
/**
 * 격자에 영상 카드와 나란히 놓이는 하위 폴더. 영상 카드와 같은 크기·면·선택 모양이고, 썸네일 자리는 muted 면에 폴더 아이콘이다.
 * 정보 칸은 영상 카드처럼 네 줄이 늘 차 있다: 이름, 영상 수, 하위 폴더 수, 가장 최근에 추가한 날.
 * 영상 수는 하위 폴더까지 합친 수이고, 필터가 걸려 있으면 그중 맞는 영상 수다.
 */
export function FolderCard({ folder, variant, ...props }: Props) {
  return <button {...props} className={cardVariants({ variant })} title={folder.path}>
    <div className="flex aspect-video w-full shrink-0 items-center justify-center bg-muted">
      <Folder aria-hidden="true" className="size-10 text-muted-foreground" />
    </div>
    <div className="flex h-card-info w-full shrink-0 flex-col gap-1 p-2">
      <span className="flex h-line-body min-w-0 shrink-0 items-center gap-1">
        <Folder aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" /><span className="sr-only">폴더</span>
        <span className="min-w-0 flex-1 truncate text-body-strong">{folder.name}</span>
      </span>
      <span className="flex h-badge min-w-0 items-center text-label text-muted-foreground tabular-nums">영상 {folder.count}개</span>
      <span className="flex h-line-label min-w-0 items-center text-label text-muted-foreground tabular-nums">{folder.folders ? `하위 폴더 ${folder.folders}개` : "하위 폴더 없음"}</span>
      <span className="flex h-badge min-w-0 items-center text-label text-muted-foreground tabular-nums"><span className="truncate">최근 추가 {folder.added ? formatDate(folder.added) : "알 수 없음"}</span></span>
    </div>
  </button>
}

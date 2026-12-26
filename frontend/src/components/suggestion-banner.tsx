import { useRef } from "react"
import { Sparkles, X } from "lucide-react"
import type { SuggestionOfferData } from "@/bridge-types"
import { Button } from "@/components/ui/button"
import { useLayoutPresence } from "@/lib/layout-change"
import { useFocusReturn } from "@/lib/page-focus"

/**
 * 태그를 붙인 뒤 칩 줄 오른쪽 끝에 뜨는 비슷한 영상 제안 한 줄. 늘 있는 칩 줄의 높이 안에 놓여 격자를 밀거나 덮지 않는다.
 * 긴 태그 이름만 줄고 편수와 단추는 늘 보인다. data-slot=notice라 셸 안내 묶음이 이 자리를 피한다.
 */
export function SuggestionBanner({ offer, onOpen, onClose }: { offer: SuggestionOfferData; onOpen: () => void; onClose: () => void }) {
  const section = useRef<HTMLElement>(null)
  useLayoutPresence()
  useFocusReturn(section, "library")
  return <section ref={section} data-slot="notice" aria-label="비슷한 영상 제안 알림" className="flex h-6 max-w-1/2 shrink-0 animate-fade-enter items-center gap-1 text-label">
    <Sparkles aria-hidden="true" className="size-3 shrink-0 text-muted-foreground" />
    <p role="status" className="flex min-w-0 whitespace-nowrap" title={`#${offer.name}`}><span className="truncate">#{offer.name}</span><span className="shrink-0 whitespace-pre tabular-nums"> 태그와 비슷한 영상 {offer.count}편 제안</span></p>
    <Button size="xs" variant="outline" className="ml-1" onClick={onOpen}>보기</Button>
    <Button size="icon-xs" variant="ghost" aria-label="비슷한 영상 제안 알림 닫기" title="닫기 · 이 태그를 새 영상에 붙이면 다시 알립니다" onClick={onClose}><X aria-hidden="true" /></Button>
  </section>
}

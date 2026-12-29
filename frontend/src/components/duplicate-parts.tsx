import { cva, type VariantProps } from "class-variance-authority"
import type { ComparedVideoData, DuplicateCodecData } from "@/bridge-types"
import { InlineNotice, Notice } from "@/components/ui/notice"
import { PendingStatus } from "@/components/ui/pending-status"
import { duration } from "@/components/video-card"
import { bitRate, fileSize } from "@/lib/file-size"

export type Codecs = Record<string, DuplicateCodecData>

const pathList = cva("overflow-y-auto rounded-md border p-2 text-label wrap-anywhere", { variants: { size: { default: "max-h-32", short: "max-h-20" } }, defaultVariants: { size: "default" } })

const name = (path: string) => path.split(/[\\/]/).pop() ?? path

export function PathList({ label, paths, size }: { label: string; paths: string[] } & VariantProps<typeof pathList>) {
  return <ul tabIndex={0} aria-label={label} className={pathList({ size })}>{paths.map(path => <li key={path}>{path}</li>)}</ul>
}

export function DisconnectNotice({ paths }: { paths: string[] }) {
  return paths.length > 0 && <Notice tone="warning" clamp={false} title="외부 자막 연결이 끊깁니다">자막 파일은 그대로 두지만 이 영상과의 연결이 끊깁니다: {paths.map(name).join(", ")}</Notice>
}

export const sizeOf = (size: number | null) => size === null ? "용량 모름" : fileSize(size)

export function factsOf(video: ComparedVideoData) {
  return {
    resolution: video.width && video.height ? `${video.width}×${video.height}` : "해상도 모름",
    bitrate: video.bitrate === null ? "비트레이트 모름" : `평균 ${bitRate(video.bitrate)}`,
    format: video.format,
    length: duration(video.duration),
  }
}

export function recordsOf(video: ComparedVideoData) {
  return [
    video.tagCount ? `태그 ${video.tagCount}개` : "태그 없음", video.highlightCount ? `하이라이트 ${video.highlightCount}개` : "하이라이트 없음",
    video.hasSubtitles ? "자막 있음" : "자막 없음", video.hasTranslation ? "번역 있음" : "번역 없음",
    video.finished ? "다 봄" : video.abandoned ? "보다 만 영상" : "아직 안 봄",
  ].join(" · ")
}

export function totalSize(files: { size: number | null }[]) {
  const known = files.filter(file => file.size !== null)
  if (!known.length) return files.length ? "용량 모름" : "0 B"
  const total = fileSize(known.reduce((sum, file) => sum + (file.size ?? 0), 0))
  return known.length < files.length ? `${total} 이상` : total
}

export function keepUnchanged<T>(previous: T[] | null | undefined, next: T[], keyOf: (group: T) => string | number) {
  const known = new Map(previous?.map(group => [keyOf(group), group]))
  return next.map(group => {
    const old = known.get(keyOf(group))
    return old && JSON.stringify(old) === JSON.stringify(group) ? old : group
  })
}

export function CodecText({ codec }: { codec?: DuplicateCodecData }) {
  if (!codec) return <PendingStatus pending label="코덱 읽는 중…" />
  if (codec.state === "missing") return <InlineNotice tone="error" text="파일 없음" />
  if (codec.state === "failed") return <InlineNotice tone="warning" text={`코덱을 읽지 못함: ${codec.message}`} />
  return <span>{codec.video} · {codec.audio || "소리 없음"}</span>
}

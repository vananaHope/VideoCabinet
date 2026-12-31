import { useEffect, useState } from "react"
import { request } from "@/bridge"
import type { CleanupVideoData, FoldersBridge, NearCleanupAnswerData, NearCleanupChoiceData, NearCleanupPreviewData, NearCleanupRequestData, NearDuplicateVideoData } from "@/bridge-types"
import { DisconnectNotice, PathList, totalSize } from "@/components/duplicate-parts"
import { ConfirmDialog } from "@/components/page-parts"
import { Notice } from "@/components/ui/notice"
import { PendingStatus } from "@/components/ui/pending-status"
import { Placeholder, Skeleton } from "@/components/ui/skeleton"
import { IssueList } from "@/components/scan-report"

const counted = (parts: [string, number, string][]) => parts.filter(([, count]) => count).map(([label, count, unit]) => `${label}${count}${unit}`).join(" · ") || "없음"

function MergedRecords({ preview }: { preview: NearCleanupPreviewData }) {
  const rows: [string, string][] = [
    ["태그", counted([["", preview.tags, "개"]])],
    ["하이라이트", counted([["새로 ", preview.newHighlights, "개"], ["기존에 보강 ", preview.enrichedHighlights, "개"]])],
    ["시청 기록", counted([["", preview.viewings, "개"]])],
    ["자막", counted(preview.subtitles.map(copied => [`${copied.kind} `, copied.lines, "줄"]))],
    ["번역", counted(preview.subtitles.map(copied => [`${copied.kind} `, copied.translated, "줄"]))],
    ...(preview.series ? [["시리즈", `${preview.series.name} (${preview.series.episode}화 자리)`] satisfies [string, string]] : []),
  ]
  return <section className="space-y-1"><h3 className="text-body-strong">원본에 합칠 기록</h3>
    <dl aria-label="원본에 합칠 기록" className="text-body tabular-nums">{rows.map(([label, value]) => <div key={label} className="flex min-w-0 gap-3"><dt className="w-24 shrink-0 text-muted-foreground">{label}</dt><dd className="min-w-0 wrap-anywhere">{value}</dd></div>)}</dl>
    <p className="text-label text-muted-foreground">원본에 이미 있는 것은 빼고 셉니다. 자막과 번역은 원본에 그 종류의 자막이 없을 때만 옮깁니다.</p>
  </section>
}

function Summary({ kept, preview }: { kept: NearDuplicateVideoData; preview: NearCleanupPreviewData }) {
  return <>
    <section className="space-y-1"><h3 className="text-body-strong">남길 영상</h3>
      <p className="text-body wrap-anywhere">{kept.title}</p>
      <PathList label="남길 파일" size="short" paths={kept.locations.map(location => location.path)} /></section>
    <section className="space-y-1"><h3 className="text-body-strong">휴지통으로 옮길 파일 {preview.files.length}개 · 예상 확보 용량 {totalSize(preview.files)}</h3>
      <PathList label="휴지통으로 옮길 파일" paths={preview.files.map(file => file.path)} /></section>
    <MergedRecords preview={preview} />
    {preview.lengthsDiffer && <Notice tone="warning" clamp={false}>재생 길이 차이로 병합된 하이라이트 시각이 미세하게 어긋날 수 있습니다</Notice>}
    <DisconnectNotice paths={preview.disconnects} />
  </>
}

export type NearCleanupTarget = { videos: NearDuplicateVideoData[]; keep: number }
type Answer = Pick<NearCleanupAnswerData, "preview" | "error">
type Props = { bridge: FoldersBridge; target: NearCleanupTarget | null; outdated: boolean; libraryChange: number; onClose: () => void; onError: (error: string) => void }

export function NearCleanupDialog({ bridge, target, outdated, libraryChange, onClose, onError }: Props) {
  const [answer, setAnswer] = useState<Answer | null>(null)
  const choice: NearCleanupChoiceData | null = target && { videoIds: target.videos.map(video => video.videoId), keep: target.keep }
  const asked = choice && JSON.stringify(choice)
  useEffect(() => {
    if (!asked) return
    const receive = (json: string) => {
      const { videoIds, keep, preview, error }: NearCleanupAnswerData = JSON.parse(json)
      if (JSON.stringify({ videoIds, keep }) === asked) setAnswer({ preview, error })
    }
    bridge.foldersNearCleanupPreviewed.connect(receive)
    request(reply => bridge.previewNearCleanup(asked, reply)).catch(error => setAnswer({ preview: null, error: String(error) }))
    return () => {
      bridge.foldersNearCleanupPreviewed.disconnect(receive)
      void request(reply => bridge.stopNearCleanupPreview(reply))
      setAnswer(null)
    }
  }, [bridge, asked, libraryChange])

  const preview = outdated ? null : answer?.preview
  const kept = target?.videos.find(video => video.videoId === target.keep)
  function clean() {
    if (!choice || !preview) return
    const confirmed: NearCleanupRequestData = { ...choice, token: preview.token }
    request(reply => bridge.cleanNearDuplicates(JSON.stringify(confirmed), reply)).catch(error => onError(String(error)))
  }
  return <ConfirmDialog open={target !== null} onOpenChange={next => { if (!next) onClose() }} size="default" variant="destructive"
    title="원본만 남기고 정리할까요?" description="나머지 영상의 파일은 휴지통으로 옮기고 기록은 원본에 합칩니다. 휴지통에서 파일을 되돌려도 합친 기록은 원본에 남고, 되돌린 영상은 제외 목록에서도 되돌려야 다시 보입니다."
    confirmLabel="휴지통으로 옮기고 합치기" confirmDisabled={!preview} onConfirm={clean}>
    {outdated ? <Notice tone="warning" clamp={false} title="확인하는 동안 이 그룹이 바뀌었습니다">옮길 파일이나 합칠 기록이 달라졌을 수 있습니다. 취소한 뒤 목록에서 다시 확인하세요.</Notice>
      : preview && kept ? <Summary kept={kept} preview={preview} />
      : answer?.error ? <Notice tone="error" clamp={false} title="정리할 내용을 확인하지 못했습니다">{answer.error}</Notice>
      : <Placeholder label="정리할 내용을 확인하는 중" layout="stack"><PendingStatus pending label="정리할 내용을 확인하는 중…" /><Skeleton shape="block" className="h-24" /><Skeleton shape="block" className="h-24" /></Placeholder>}
  </ConfirmDialog>
}

export function CleanupVideos({ videos }: { videos: CleanupVideoData[] }) {
  return <ul className="space-y-2" aria-label="확인할 영상">{videos.map((video, index) => <li key={index} className="space-y-1">
    <p className="text-body-strong wrap-anywhere">{video.title}</p>
    <p>{video.message}</p>
    {video.failures.length > 0 && <><p className="text-label text-muted-foreground">옮기지 못한 파일 {video.failures.length}개</p><IssueList label={`옮기지 못한 파일: ${video.title}`} issues={video.failures} size="tall" /></>}
    {video.unrecorded.length > 0 && <><p className="text-label text-muted-foreground">옮겼지만 라이브러리에 기록하지 못한 파일 {video.unrecorded.length}개 · 다시 검사하면 맞춰집니다</p><IssueList label={`기록하지 못한 파일: ${video.title}`} issues={video.unrecorded} /></>}
    {video.moved.length > 0 && <><p className="text-label text-muted-foreground">휴지통으로 옮긴 파일 {video.moved.length}개</p><PathList label={`휴지통으로 옮긴 파일: ${video.title}`} size="short" paths={video.moved} /></>}
  </li>)}</ul>
}

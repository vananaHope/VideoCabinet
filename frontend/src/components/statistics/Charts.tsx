import { lazy } from "react"
import type { DailyViewingStatistics } from "@/bridge-types"
import { Skeleton } from "@/components/ui/skeleton"
import type { Metric } from "./DailyChart"

export type { Metric } from "./DailyChart"

// 시작할 때는 숨은 통계 탭도 그린다. 첫 계산 결과가 왔을 때만 그래프의 코드와 Recharts를 읽는다.
const DailyBars = lazy(() => import("./DailyChart").catch(chartUnavailable))
const ActivityBars = lazy(() => import("./ActivityChart").catch(chartUnavailable))

function chartUnavailable(error: unknown) {
  console.error(error)
  return { default: () => <p role="alert" className="h-48 text-body text-muted-foreground">차트를 불러오지 못했습니다.</p> }
}

export function duration(seconds: number): string {
  const total = Math.round(seconds)
  if (total >= 3600) return `${Math.floor(total / 3600).toLocaleString()}시간 ${Math.floor(total % 3600 / 60)}분`
  if (total >= 60) return `${Math.floor(total / 60)}분 ${total % 60}초`
  return `${seconds.toLocaleString("ko-KR", { maximumFractionDigits: 1 })}초`
}

/** 차트 자료가 오기 전의 자리. ChartContainer와 같은 높이(h-48)를 잡는다. */
function ChartPlaceholder() {
  return <Skeleton shape="block" data-chart-placeholder className="h-48 w-full" />
}

export function DailyChart({ daily, metric }: { daily?: DailyViewingStatistics[]; metric: Metric }) {
  if (!daily) return <div className="space-y-2"><Skeleton shape="text" className="w-40" /><ChartPlaceholder /></div>
  return <DailyBars daily={daily} metric={metric} />
}

export function ActivityChart({ values, labels, title, tickStep = 1 }: { values?: number[]; labels: string[]; title: string; tickStep?: number }) {
  return <section className="min-w-0 space-y-3 rounded-xl border bg-card p-5"><h2 className="text-section-title">{title}</h2>
    {values ? <ActivityBars values={values} labels={labels} title={title} tickStep={tickStep} /> : <><Skeleton shape="text" className="w-48" /><ChartPlaceholder /></>}
  </section>
}

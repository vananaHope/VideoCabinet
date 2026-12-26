import { useEffect, useLayoutEffect, useRef } from 'react'
import type { TranslationCliData } from '@/bridge-types'
import { StatusBadge } from '@/components/page-parts'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Notice, type NoticeTone } from '@/components/ui/notice'
import { Progress } from '@/components/ui/progress'

/** 구독 CLI의 로그인 상태, 새 버전, 최소 버전 미만. 번역 대화상자와 설정의 번역 카드가 같은 배지를 쓴다. */
export function CliBadges({ cli }: { cli: TranslationCliData }) {
  return <>
    {cli.login_label && <StatusBadge variant={cli.login === 'logged_in' ? 'success' : cli.login === 'logged_out' ? 'warning' : 'muted'}>{cli.login_label}</StatusBadge>}
    {cli.support === 'outdated_unsupported' && <StatusBadge variant="warning">지원하지 않는 버전</StatusBadge>}
    {cli.new_version && <StatusBadge variant="info">새 버전 {cli.new_version}</StatusBadge>}
  </>
}

export const cliSource = (cli: TranslationCliData) => [cli.source_label, cli.version].filter(Boolean).join(' · ')

/**
 * 번역 대화상자의 구독 CLI 설치·로그인·업데이트. 누를 수 있는 단추와 문구는 Python이 상태에서 정한다.
 * 결과를 보이면 onSeen으로 알려 닫은 뒤 다시 보이지 않게 한다.
 * 작업이 시작되거나 끝나면 단추가 바뀐다. 초점이 있던 단추가 사라지면 늘 있는 새로고침 단추로 옮기고, 취소는 두 번 누름에 걸리지 않게 오른쪽 끝에 둔다.
 */
export function CliSetup({ cli, onSeen, onCommand }: { cli: TranslationCliData; onSeen: () => void; onCommand: (command: string, enabled?: boolean) => void }) {
  const refresh = useRef<HTMLButtonElement>(null)
  const focused = useRef<HTMLElement>(null)
  const locked = !!cli.task?.locked
  const running = cli.task && !cli.task.locked ? cli.task : null
  useLayoutEffect(() => {
    // 초점이 있던 단추가 사라지면 초점은 body나 대화상자 자체로 간다. 그사이 다른 칸으로 옮겼으면 그대로 둔다.
    if (focused.current && !focused.current.isConnected && refresh.current && document.activeElement?.contains(refresh.current)) refresh.current.focus()
  })
  const notice = cli.notice?.message
  useEffect(() => { if (notice) onSeen() }, [notice])
  const buttons = cli.actions.map(action => <Button key={action.id} variant={action.destructive ? 'destructive-outline' : 'outline'} size="sm"
    aria-disabled={locked || undefined} onClick={() => { if (!locked) onCommand(action.id) }}>{action.label}</Button>)
  return <div className="space-y-2 border-t pt-3" role="group" aria-label="CLI 설치와 로그인" data-cli={cli.id} onFocus={event => { focused.current = event.target }}>
    <div className="flex items-center gap-2">
      <p className="text-body-strong">CLI</p>
      <CliBadges cli={cli} />
      <Button ref={refresh} variant="outline" size="sm" className="ml-auto" aria-disabled={!!cli.task || undefined}
        onClick={() => { if (!cli.task) onCommand('refresh') }}>{locked ? cli.task!.label : '상태 새로고침'}</Button>
    </div>
    <p className="text-body wrap-anywhere">{cliSource(cli)}</p>
    {cli.warning && <Notice tone="warning" role="note" clamp={false}>{cli.warning}</Notice>}
    {!running && cli.hint && <p className="text-label text-muted-foreground">{cli.hint}</p>}
    {running
      ? <div className="space-y-2">
          <div className="flex items-center gap-2">
            <div className="min-w-0 flex-1"><p className="text-body tabular-nums">{running.label}</p><p className="text-label text-muted-foreground">이 창을 닫아도 계속합니다.</p></div>
            {buttons}
          </div>
          {running.percent !== null && <Progress value={running.percent} aria-label="CLI 내려받기 진행률" />}
        </div>
      : buttons.length > 0 && <div className="flex flex-wrap items-center gap-2">{buttons}</div>}
    {cli.source === 'managed' && <label className="flex items-center gap-2 text-body"><Checkbox checked={cli.auto_update} onCheckedChange={checked => onCommand('auto-update', checked === true)} />유휴 시 자동 업데이트
      <span className="text-label text-muted-foreground">번역 대기열이 쉴 때 새 버전으로 바꿉니다.</span></label>}
    {cli.notice && <Notice tone={cli.notice.tone as NoticeTone} clamp={false}>{cli.notice.message}</Notice>}
  </div>
}

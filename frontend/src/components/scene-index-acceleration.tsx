import { useState } from "react"
import type { SceneIndexAcceleration as Acceleration } from "@/bridge-types"
import { Notice } from "@/components/ui/notice"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import { SettingsCard } from "@/components/settings-parts"

const options: readonly { value: Acceleration; label: string; description: string }[] = [
  { value: "auto", label: "자동 (GPU 우선, 실패 시 CPU)", description: "그래픽 카드로 빠르게 색인합니다. 쓸 수 없으면 CPU로 색인합니다." },
  { value: "cpu", label: "CPU만 사용", description: "느리지만 그래픽 카드를 쓰지 않습니다. 게임이나 다른 GPU 작업을 함께 할 때 고르세요." },
]

export function SceneIndexAcceleration({ value, onChange }: { value: string; onChange: (value: Acceleration) => Promise<void> }) {
  const [error, setError] = useState("")
  async function change(next: string) {
    const option = options.find(option => option.value === next)
    if (!option) return
    setError("")
    try { await onChange(option.value) }
    catch (error) { setError(String(error)) }
  }
  return <SettingsCard aria-labelledby="settings-scene-acceleration" titleId="settings-scene-acceleration" title="장면 색인 가속"
    description="영상의 장면을 색인할 때 쓸 장치를 고릅니다."
    note="기본값 자동 · 색인하는 중에 바꾸면 다음 영상이나 다음에 이어서 색인할 때부터 적용합니다. 이미 색인한 장면은 그대로 씁니다.">
    <RadioGroup id="settings-scene-acceleration-options" aria-labelledby="settings-scene-acceleration" value={value} onValueChange={next => void change(next)}>
      {options.map(option => <label key={option.value} className="flex items-start gap-2 text-body">
        <RadioGroupItem value={option.value} aria-describedby={`settings-scene-acceleration-${option.value}`} className="mt-0.5" />
        <span className="min-w-0"><span className="block">{option.label}</span><span id={`settings-scene-acceleration-${option.value}`} className="block text-label text-muted-foreground">{option.description}</span></span>
      </label>)}
    </RadioGroup>
    {error && <Notice tone="error">{error}</Notice>}
  </SettingsCard>
}

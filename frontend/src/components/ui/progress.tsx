import type { ComponentProps } from 'react'
import { cva, type VariantProps } from 'class-variance-authority'

const progressVariants = cva("w-full bg-background", {
  // edge: 카드의 썸네일 자리 아래 가장자리에 붙는 가는 막대.
  variants: { variant: { default: "h-2 rounded-full border border-border", edge: "h-1" } },
  defaultVariants: { variant: "default" },
})

export function Progress({ value, variant, ...props }: ComponentProps<'svg'> & VariantProps<typeof progressVariants> & { value: number | null }) {
  return <svg {...props} viewBox="0 0 100 8" preserveAspectRatio="none" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={value ?? undefined} className={progressVariants({ variant })}><rect width={value ?? 0} height={8} className="fill-primary" /></svg>
}

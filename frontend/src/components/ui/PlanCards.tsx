// 定价页和设置页共用套餐信息，结账仍使用支付渠道提供的原始报价。
import { ArrowRightIcon, CheckIcon } from '@heroicons/react/24/outline'
import { useTranslations } from 'next-intl'
import type { BillingPlan } from '@/lib/api'

type Props = {
  quote: BillingPlan | null
  currentPlan?: 'free' | 'plus'
  priceFailed: boolean
  reloadPrice: () => void
  upgradeDisabled: boolean
  onUpgrade: () => void
  onFree?: () => void
  freeLabel: string
}

// 两个入口的标题层级和点击行为不同，价格、权益与额度说明保持一致。
export default function PlanCards({
  quote, currentPlan, priceFailed, reloadPrice, upgradeDisabled, onUpgrade, onFree, freeLabel,
}: Props) {
  const t = useTranslations('dashboard')
  const common = useTranslations('common')
  const Heading = onFree ? 'h2' : 'h3'
  const plusPrice = quote ? '$' + quote.price.replace(/\.00?$/, '') : '—'

  return (
    <div className="mt-8">
      <div className="grid gap-5 lg:grid-cols-2">
        {(['free', 'plus'] as const).map(id => {
          const plus = id === 'plus'
          const current = currentPlan === id
          const features = t.raw(`pricing.plans.${id}.features`) as string[]
          const label = plus ? t('pricing.upgrade') : freeLabel
          const disabled = current || (plus ? !quote || upgradeDisabled : !onFree)
          return (
            <section key={id} aria-labelledby={`plan-${id}`}
              className={`grid content-start gap-6 rounded-3xl bg-white p-5 text-[#0a0b0d] sm:p-8 lg:row-span-4 lg:grid-rows-subgrid ${plus ? 'border-2 border-[#0052ff]' : 'border border-[#5b616e]/20'}`}>
              <div>
                <Heading id={`plan-${id}`} className="text-[32px] font-semibold leading-tight">
                  {plus ? 'Plus' : t('pricing.free')}
                </Heading>
                <p className="mt-2 text-balance text-base leading-6 text-[#5b616e]">{t(`pricing.plans.${id}.tagline`)}</p>
              </div>
              <div>
                <div className="flex items-baseline gap-2">
                  <span className="text-5xl font-semibold leading-none tracking-tight sm:text-[56px]">{plus ? plusPrice : '$0'}</span>
                  {(!plus || quote) && <span className="font-medium text-[#5b616e]">{t('pricing.period')}</span>}
                </div>
                {plus && quote && <p className="mt-3 text-balance text-sm leading-5 text-[#5b616e]">{t('renewal')}</p>}
                {plus && priceFailed && <button type="button" className="mt-3 text-blue-700 underline" onClick={reloadPrice}>{t('priceRetry')}</button>}
              </div>
              <button type="button" disabled={disabled} onClick={plus ? onUpgrade : onFree}
                className={`flex w-full items-center justify-center gap-2 rounded-full border px-5 py-3 text-base font-semibold transition-colors focus-visible:ring-2 focus-visible:ring-black focus-visible:ring-offset-2 disabled:cursor-not-allowed ${plus ? 'border-[#0052ff] bg-[#0052ff] text-white enabled:hover:bg-blue-700 disabled:opacity-70' : 'border-[#5b616e]/25 enabled:hover:bg-gray-50'}`}>
                {current ? common('status.currentPlan') : label}
                {!disabled && <ArrowRightIcon className="h-4 w-4" />}
              </button>
              <ul className="space-y-3">
                {features.map(feature => (
                  <li key={feature} className="flex items-start gap-3 text-base leading-6">
                    <CheckIcon className="mt-1 h-4 w-4 shrink-0" />
                    {feature}
                  </li>
                ))}
              </ul>
            </section>
          )
        })}
      </div>
      <p className="mt-5 text-balance text-sm leading-6 text-[#5b616e] lg:text-center">{t('pricing.messageUsage')}</p>
    </div>
  )
}

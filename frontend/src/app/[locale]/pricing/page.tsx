'use client'
// 用于提供 app/[locale]/pricing/page.tsx 模块。

import { RightsLinks } from '@/components/rights/RightsPage'
import { Link } from '@/i18n/navigation'
import { useRouter } from '@/i18n/navigation'
import { useEffect, useState } from 'react'
import toast from 'react-hot-toast'
import {
  ArrowRightIcon,
  CheckIcon,
} from '@heroicons/react/24/outline'
import Logo from '@/components/ui/Logo'
import { useAuth } from '@/lib/auth'
import { useEntitlements, usePlanCards } from '@/hooks/useEntitlements'
import { billingApi, type PayPalPlan } from '@/lib/api'
import LocaleSwitcher from '@/components/i18n/LocaleSwitcher'
import { useTranslations } from 'next-intl'

// 独立定价页，修复直接访问 /pricing 时的 404。
export default function PricingPage() {
  const router = useRouter()
  const { user, isLoading: authLoading } = useAuth()
  const [isBillingLoading, setIsBillingLoading] = useState(false)
  const { plan: currentPlan, failed, retry } = useEntitlements()
  const [paypalPlan, setPayPalPlan] = useState<PayPalPlan | null>(null)
  const t = useTranslations('dashboard')
  const common = useTranslations('common')
  const renderedPlans = usePlanCards(paypalPlan)

  useEffect(() => {
    if (!user || authLoading) return
    billingApi.getPayPalPlan()
      .then(setPayPalPlan)
      .catch(() => setPayPalPlan(null))
  }, [user, authLoading])

  // 用于处理chooseplus。
  const handleChoosePlus = async () => {
    if (!user) {
      router.push('/login?next=/pricing')
      return
    }

    setIsBillingLoading(true)
    try {
      const checkout = await billingApi.createPayPalSubscription()
      window.location.href = checkout.approval_url
    } catch (error) {
      toast.error(error instanceof Error ? error.message : common('errors.network'))
    } finally {
      setIsBillingLoading(false)
    }
  }

  return (
    <div className="min-h-screen" style={{ backgroundColor: '#ffffff', color: '#0a0b0d' }}>
      <header className="sticky top-0 z-50 bg-white" style={{ borderBottom: '1px solid rgba(91,97,110,0.12)' }}>
        <div className="mx-auto flex h-16 max-w-7xl items-center justify-between px-6">
          <Logo size="sm" />
          <div className="flex items-center gap-3">
            <LocaleSwitcher compact />
            <Link
              href={user ? '/resumes' : '/login'}
              className="px-4 py-2 text-sm font-semibold transition-colors"
              style={{ borderRadius: '56px', color: '#0a0b0d' }}
            >
              {user ? common('nav.enterApp') : common('nav.login')}
            </Link>
            <Link
              href={user ? '/settings' : '/register'}
              className="px-5 py-2 text-sm font-semibold text-white transition-colors"
              style={{ borderRadius: '56px', backgroundColor: '#0052ff', border: '1px solid #0052ff' }}
            >
              {user ? common('nav.accountSettings') : common('nav.register')}
            </Link>
          </div>
        </div>
      </header>

      <main>
        <section className="mx-auto max-w-7xl px-6 py-8 md:py-10">
          <div className="max-w-3xl">
            <h1 className="text-[52px] font-semibold md:text-[72px]" style={{ color: '#0a0b0d', lineHeight: '1.00' }}>
              {t('pricing.title')}
            </h1>
            <p className="mt-4 max-w-2xl text-lg" style={{ color: '#5b616e', lineHeight: '1.56' }}>
              {t('pricing.subtitle')}
            </p>
          </div>

          {failed && <button type="button" className="text-sm text-blue-700 underline" onClick={retry}>{common('errors.planRetry')}</button>}
          <div className="mt-8 grid grid-cols-1 gap-5 lg:grid-cols-2">
            {renderedPlans.map(plan => {
              const isCurrent = user && currentPlan === plan.id
              const isPayable = plan.name === 'Plus'
              const hasUsdPrice = plan.price.startsWith('$')
              const buttonLabel = isCurrent
                ? common('status.currentPlan')
                : isPayable
                  ? (isBillingLoading ? common('actions.loading') : 'Plus')
                  : user
                      ? common('status.free')
                      : common('nav.register')

              return (
                <section
                  key={plan.id}
                  className="flex min-h-[500px] flex-col p-8"
                  style={{
                    border: plan.name === 'Plus' ? '2px solid #0052ff' : '1px solid rgba(91,97,110,0.2)',
                    borderRadius: '24px',
                    backgroundColor: '#ffffff',
                  }}
                >
                  <div className="flex items-start justify-between gap-4">
                    <div>
                      <h2 className="text-[32px] font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.13' }}>
                        {plan.name}
                      </h2>
                      <p className="mt-3 text-sm font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.5' }}>
                        {plan.tagline}
                      </p>
                    </div>
                    {plan.name === 'Plus' && (
                      <span className="rounded-full px-2.5 py-1 text-xs font-semibold leading-none" style={{ backgroundColor: '#eef0f3', color: '#0052ff' }}>
                        Plus
                      </span>
                    )}
                  </div>

                  <div className="mt-9 flex items-end gap-2">
                    {hasUsdPrice ? (
                      <>
                        <span className="mb-2 text-base" style={{ color: '#5b616e' }}>$</span>
                        <span className="text-[64px] font-semibold leading-none" style={{ color: '#0a0b0d' }}>
                          {plan.price.replace('$', '')}
                        </span>
                        <span className="mb-2 text-sm font-semibold" style={{ color: '#5b616e' }}>
                          USD / mo
                        </span>
                      </>
                    ) : (
                      <span className="text-[32px] font-semibold leading-tight" style={{ color: '#0a0b0d' }}>
                        {plan.price}
                      </span>
                    )}
                  </div>

                  <button
                    type="button"
                    disabled={Boolean(isCurrent || (isPayable && (authLoading || (user && !currentPlan))) || isBillingLoading)}
                    onClick={isPayable ? handleChoosePlus : () => router.push(user ? '/resumes' : '/register')}
                    className="mt-8 flex w-full items-center justify-center gap-2 px-5 py-3 text-base font-semibold transition-colors focus:outline-none focus:ring-2 focus:ring-black disabled:cursor-not-allowed disabled:opacity-70"
                    style={{
                      borderRadius: '56px',
                      border: isPayable ? '1px solid #0052ff' : '1px solid rgba(91,97,110,0.2)',
                      backgroundColor: isPayable ? '#0052ff' : '#ffffff',
                      color: isPayable ? '#ffffff' : '#0a0b0d',
                    }}
                  >
                    {buttonLabel}
                    {!isCurrent && <ArrowRightIcon className="h-4 w-4" />}
                  </button>

                  <div className="mt-8 space-y-4">
                    {plan.features.map(feature => (
                      <div key={feature} className="flex items-start gap-3 text-base" style={{ color: '#0a0b0d', lineHeight: '1.5' }}>
                        <CheckIcon className="mt-1 h-4 w-4 flex-shrink-0" />
                        <span>{feature}</span>
                      </div>
                    ))}
                  </div>
                </section>
              )
            })}
          </div>
        </section>
        <RightsLinks />
      </main>
    </div>
  )
}

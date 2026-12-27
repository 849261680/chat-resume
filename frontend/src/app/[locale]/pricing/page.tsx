'use client'
// 用于提供 app/[locale]/pricing/page.tsx 模块。

import { RightsLinks } from '@/components/rights/RightsPage'
import { Link, useRouter } from '@/i18n/navigation'
import Logo from '@/components/ui/Logo'
import { useAuth } from '@/lib/auth'
import { useState } from 'react'
import CheckoutDialog from '@/components/ui/CheckoutDialog'
import PlanCards from '@/components/ui/PlanCards'
import { useEntitlements, usePrice } from '@/hooks/useEntitlements'
import LocaleSwitcher from '@/components/i18n/LocaleSwitcher'
import { useTranslations } from 'next-intl'

// 独立定价页，修复直接访问 /pricing 时的 404。
export default function PricingPage() {
  const router = useRouter()
  const { user, isLoading: authLoading } = useAuth()
  const [checkout, setCheckout] = useState(false)
  const membership = useEntitlements(checkout)
  const { plan: currentPlan, failed, retry } = membership
  const prices = usePrice()
  const { plan: quote, priceFailed, reloadPrice } = prices
  const t = useTranslations('dashboard')
  const common = useTranslations('common')

  // Confirmation is always shown before opening the payment provider.
  const handleChoosePlus = () => {
    if (!user) router.push('/login?next=/pricing')
    else setCheckout(true)
  }

  return (
    <div className="min-h-screen" style={{ backgroundColor: '#ffffff', color: '#0a0b0d' }}>
      <header className="sticky top-0 z-50 bg-white" style={{ borderBottom: '1px solid rgba(91,97,110,0.12)' }}>
        <div className="mx-auto flex h-16 max-w-7xl items-center justify-between px-3 sm:px-6 max-sm:[&>a>span]:sr-only">
          <Logo size="sm" />
          <div className="flex items-center gap-1 sm:gap-3">
            <LocaleSwitcher compact />
            <Link
              href={user ? '/resumes' : '/login'}
              className="px-2 py-2 text-sm sm:px-4 font-semibold transition-colors"
              style={{ borderRadius: '56px', color: '#0a0b0d' }}
            >
              {user ? common('nav.enterApp') : common('nav.login')}
            </Link>
            <Link
              href={user ? '/settings' : '/register'}
              className="px-3 py-2 text-sm sm:px-5 font-semibold text-white transition-colors"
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
            <h1 className="text-4xl font-semibold sm:text-[52px] md:text-[72px]" style={{ color: '#0a0b0d', lineHeight: '1.00' }}>
              {t('pricing.title')}
            </h1>
            <p className="mt-4 max-w-2xl text-balance text-lg" style={{ color: '#5b616e', lineHeight: '1.56' }}>
              {t('pricing.subtitle')}
            </p>
          </div>

          {failed && <button type="button" className="text-sm text-blue-700 underline" onClick={retry}>{common('errors.planRetry')}</button>}
          <PlanCards
            quote={quote}
            priceFailed={priceFailed}
            reloadPrice={reloadPrice}
            currentPlan={user ? currentPlan : undefined}
            upgradeDisabled={authLoading || Boolean(user && !currentPlan)}
            onUpgrade={handleChoosePlus}
            onFree={() => router.push(user ? '/resumes' : '/register')}
            freeLabel={user ? t('pricing.free') : common('nav.register')}
          />
        </section>
        {checkout && user && (
          <CheckoutDialog key={user.id} membership={membership} prices={prices} email={user.email}
            onClose={() => setCheckout(false)} />
        )}
        <RightsLinks />
      </main>
    </div>
  )
}

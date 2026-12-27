'use client'
// 用于提供 app/[locale]/settings/page.tsx 模块。

import SupportForm from '@/components/rights/SupportForm'
import DeleteAccount from '@/components/rights/DeleteAccount'
import { RightsLinks } from '@/components/rights/RightsPage'
import { useState, useEffect } from 'react'
import { useAuth, type User } from '@/lib/auth'
import { Link, useRouter } from '@/i18n/navigation'
import {
  ArrowLeftIcon,
  CheckIcon,
  KeyIcon,
  XMarkIcon,
} from '@heroicons/react/24/outline'
import toast from 'react-hot-toast'
import { useEntitlements, usePlanCards, usePrice } from '@/hooks/useEntitlements'
import { billingApi, type BillingPlan } from '@/lib/api'
import { apiFetch, handleApiResponse } from '@/lib/httpClient'
import { useLocale, useTranslations } from 'next-intl'

// 用于格式化结账金额。
function formatCheckoutAmount(plan: BillingPlan | null): string {
  if (!plan) return '—'
  if (plan.currency_code === 'USD') return `US$${plan.price}`
  return `${plan.price} ${plan.currency_code}`
}

// 设置页，Coinbase 风格
export default function SettingsPage() {
  const { user, isLoading } = useAuth()
  if (isLoading || !user) {
    return (
      <div className="min-h-screen flex items-center justify-center" style={{ backgroundColor: '#ffffff' }}>
        <div
          className="w-10 h-10 rounded-full border-2 border-transparent animate-spin"
          style={{ borderTopColor: '#0052ff', borderRightColor: '#0052ff' }}
        />
      </div>
    )
  }

  return <AccountSettings key={user.id} user={user} />
}

// 按账号隔离姓名、密码和结账状态，同一账号刷新会话时保留草稿。
function AccountSettings({ user }: { user: User }) {
  const { refreshUser } = useAuth()
  const router = useRouter()
  const [isLoading, setIsLoading] = useState(false)
  const [isPasswordSaving, setIsPasswordSaving] = useState(false)
  const [isBillingLoading, setIsBillingLoading] = useState(false)
  const { plan: currentPlan, provider, subscriptionStatus, subscriptionId, entitlements, failed, syncFailed, retry } = useEntitlements(true)
  const locale = useLocale()
  const { plan: quote, paypal, creem, priceFailed, reloadPrice } = usePrice()
  const review = subscriptionStatus === 'PAYPAL_REVIEW'
  const pending = review || subscriptionStatus === 'APPROVAL_PENDING'
  const [isPlanPickerOpen, setIsPlanPickerOpen] = useState(false)
  const [planPickerStep, setPlanPickerStep] = useState<'plans' | 'checkout'>('plans')
  const [openedFromUpgradeLink, setOpenedFromUpgradeLink] = useState(false)
  const [fullName, setFullName] = useState(user.full_name || '')
  const [passwordSettings, setPasswordSettings] = useState({
    currentPassword: '',
    newPassword: '',
    confirmPassword: '',
  })
  const t = useTranslations('dashboard')
  const common = useTranslations('common')
  const auth = useTranslations('auth')
  const renderedPlans = usePlanCards(quote)

  useEffect(() => {
    if (pending) {
      setIsPlanPickerOpen(false)
      if (new URLSearchParams(window.location.search).has('upgrade')) router.replace('/settings')
      return
    }
    if (subscriptionStatus === 'REFUNDED') return
    if (currentPlan && new URLSearchParams(window.location.search).get('upgrade') === '1') {
      setOpenedFromUpgradeLink(true)
      const plus = new URLSearchParams(window.location.search).get('checkout') === 'plus'
      setPlanPickerStep(plus && currentPlan === 'free' ? 'checkout' : 'plans')
      setIsPlanPickerOpen(true)
    }
  }, [currentPlan, subscriptionStatus, pending, router])

  // 取消会立即终止权益，确认后再提交并重新读取账户。
  const cancelSubscription = async () => {
    if (!subscriptionId || isBillingLoading || !window.confirm(t('settings.confirmCancel'))) return
    setIsBillingLoading(true)
    try {
      if (provider === 'creem') await billingApi.updateCreemSubscription(subscriptionId, 'cancel')
      else await billingApi.cancelPayPalSubscription(subscriptionId)
      retry()
    } catch {
      toast.error(t('settings.cancelFailed'))
    } finally {
      setIsBillingLoading(false)
    }
  }

  // 用于关闭套餐picker。
  const closePlanPicker = () => {
    setIsPlanPickerOpen(false)
    setPlanPickerStep('plans')
    if (openedFromUpgradeLink) {
      setOpenedFromUpgradeLink(false)
      router.replace('/settings')
    }
  }

  // 用于处理保存settings。
  const handleSaveSettings = async () => {
    if (!fullName.trim()) {
      toast.error(t('settings.nameRequired'))
      return
    }
    setIsLoading(true)
    try {
      const response = await apiFetch('/api/auth/me', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_user_id: user.id, full_name: fullName.trim() })
      })
      if (response.status === 409) {
        toast.error(t('settings.accountChanged'))
        await refreshUser()
        return
      }
      const updated = await handleApiResponse<User>(response, t('settings.saveFallback'))
      setFullName(updated.full_name || '')
      await refreshUser()
      toast.success(t('settings.saveSuccess'))
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t('settings.saveError'))
    } finally {
      setIsLoading(false)
    }
  }

  // 用于处理已登录用户修改密码。
  const handleChangePassword = async () => {
    if (passwordSettings.newPassword.length < 6) {
      toast.error(auth('validation.passwordMin'))
      return
    }
    if (passwordSettings.newPassword !== passwordSettings.confirmPassword) {
      toast.error(auth('validation.passwordMismatch'))
      return
    }
    setIsPasswordSaving(true)
    try {
      const response = await apiFetch('/api/auth/change-password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          current_password: passwordSettings.currentPassword,
          new_password: passwordSettings.newPassword,
        })
      })
      await handleApiResponse(response, t('settings.passwordSaveFallback'))
      setPasswordSettings({ currentPassword: '', newPassword: '', confirmPassword: '' })
      toast.success(t('settings.passwordSaveSuccess'))
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t('settings.passwordSaveError'))
    } finally {
      setIsPasswordSaving(false)
    }
  }

  const blocked = syncFailed || isBillingLoading || currentPlan !== 'free'
  // Use the selected provider's verified quote, never an amount from the return URL.
  const startCheckout = async (method: 'paypal' | 'creem') => {
    const selected = method === 'creem' ? creem : paypal
    if (!selected || blocked) return
    setIsBillingLoading(true)
    try {
      const checkout = method === 'creem'
        ? await billingApi.createCreemSubscription(selected, locale)
        : await billingApi.createPayPalSubscription(selected)
      window.location.href = checkout.approval_url
    } catch (error) {
      reloadPrice()
      retry()
      toast.error(t('checkoutRetry'))
    } finally {
      setIsBillingLoading(false)
    }
  }

  const checkoutAmount = formatCheckoutAmount(quote)
  const canChangePassword = user.has_password !== false

  return (
    <div className="min-h-screen" style={{ backgroundColor: '#ffffff' }}>
      {/* Header */}
      <header
        className="bg-white"
        style={{ borderBottom: '1px solid rgba(91,97,110,0.15)' }}
      >
        <div className="max-w-7xl mx-auto px-6">
          <div className="flex items-center justify-between h-16">
            <button
              onClick={() => router.back()}
              className="flex items-center gap-2 text-sm font-semibold transition-colors"
              style={{ color: '#0a0b0d' }}
            >
              <ArrowLeftIcon className="w-4 h-4" />
              {t('settings.back')}
            </button>
            <button
              onClick={handleSaveSettings}
              disabled={isLoading}
              className="btn-primary btn-sm"
            >
              {isLoading ? common('actions.saving') : common('actions.save')}
            </button>
          </div>
        </div>
      </header>

      {/* Content */}
      <main className="mx-auto w-full max-w-3xl px-6 py-10">
        <section className="mb-6 flex flex-wrap items-center justify-between gap-4 rounded-3xl border bg-white p-6">
          <div>
            <span>{common('status.currentPlan')} · {currentPlan ? common('status.' + currentPlan) : failed ? '—' : common('actions.loading')}</span>
            {entitlements?.monthly_ai && (
              <p className="mt-1 text-sm text-gray-600">
                {t('quota.usage', { used: entitlements.monthly_ai.used, limit: entitlements.monthly_ai.limit ?? 0 })}
              </p>
            )}
            {syncFailed && <p role="alert">{t('syncFailed')} <Link href="/support" className="underline">{t('supportPayment')}</Link></p>}
            {pending && <button onClick={retry} className="text-blue-700 underline">{t('checkPending')}</button>}
            {subscriptionStatus && t.has('settings.subscription.' + subscriptionStatus) && (
              <p className="mt-1 text-sm text-gray-600">{t('settings.subscription.' + subscriptionStatus)}</p>
            )}
          </div>
          {pending && subscriptionId && (
            <div className="w-full min-w-0 space-y-2 text-sm text-gray-700">
              <p>{t(review ? 'settings.reviewHelp' : 'settings.pendingHelp')}</p>
              <p className="break-all">{t('settings.checkoutReference', { id: subscriptionId })}</p>
              <details>
                <summary className="cursor-pointer text-blue-700 underline">{t('supportPayment')}</summary>
                <SupportForm refund={false} initialMessage={t('settings.pendingRequest', { id: subscriptionId })} />
              </details>
            </div>
          )}
          {failed && <button type="button" className="text-sm text-blue-700 underline" onClick={retry}>{common('errors.planRetry')}</button>}
          <div className="flex flex-wrap gap-4">
            {subscriptionId && !pending && ['APPROVED', 'ACTIVE', 'PAYMENT_FAILED', 'REFUNDED', 'SUSPENDED'].includes(subscriptionStatus ?? '') && (
              <button type="button" className="text-red-700 disabled:opacity-50"
                disabled={isBillingLoading} onClick={cancelSubscription}>
                {t('settings.cancelSubscription')}
              </button>
            )}
            {pending && <Link href="/resumes" className="text-blue-700 underline">{t('settings.leaveCheckout')}</Link>}
            {pending && !review && provider && <button disabled={!(provider === 'paypal' ? paypal : creem) || blocked}
              onClick={() => startCheckout(provider)}
              className="text-blue-700 underline disabled:opacity-50">{t(provider === 'paypal' ? 'settings.resumePayPal' : 'settings.resumeCheckout')}</button>}
            {!pending && !['REFUNDED', 'SUSPENDED'].includes(subscriptionStatus ?? '') && (
              <button type="button" className="text-blue-700" onClick={() => setIsPlanPickerOpen(true)}>
                {t('settings.choosePlan')}
              </button>
            )}
          </div>
        </section>
        <section
          className="p-8"
          style={{
            border: '1px solid rgba(91,97,110,0.2)',
            borderRadius: '24px',
            backgroundColor: '#ffffff',
          }}
        >
          <div className="mb-8">
            <h2 className="text-[32px] font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.13' }}>
              {t('settings.profileTitle')}
            </h2>
            <p className="mt-2 text-base" style={{ color: '#5b616e', lineHeight: '1.5' }}>
              {t('settings.profileSubtitle')}
            </p>
          </div>

          <div className="space-y-6">
            <div>
              <label className="label">{auth('fields.name')}</label>
              <input
                type="text"
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                className="input"
                placeholder={auth('placeholders.name')}
              />
            </div>
            <div>
              <label className="label">{auth('fields.email')}</label>
              <input
                type="email"
                value={user.email}
                readOnly
                className="input"
                style={{ backgroundColor: '#eef0f3', cursor: 'not-allowed', color: '#5b616e' }}
              />
            </div>
          </div>
        </section>

        {canChangePassword && (
          <section
            className="mt-8 p-8"
            style={{
              border: '1px solid rgba(91,97,110,0.2)',
              borderRadius: '24px',
              backgroundColor: '#ffffff',
            }}
          >
            <div className="mb-8 flex items-start gap-3">
              <KeyIcon className="mt-1 h-6 w-6 flex-shrink-0" style={{ color: '#0052ff' }} />
              <div>
                <h2 className="text-[32px] font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.13' }}>
                  {t('settings.passwordTitle')}
                </h2>
                <p className="mt-2 text-base" style={{ color: '#5b616e', lineHeight: '1.5' }}>
                  {t('settings.passwordSubtitle')}
                </p>
              </div>
            </div>

            <div className="space-y-6">
              <div>
                <label className="label">{t('settings.currentPassword')}</label>
                <input
                  type="password"
                  autoComplete="current-password"
                  value={passwordSettings.currentPassword}
                  onChange={(e) => setPasswordSettings(prev => ({ ...prev, currentPassword: e.target.value }))}
                  className="input"
                  placeholder={auth('placeholders.password')}
                />
              </div>
              <div>
                <label className="label">{t('settings.newPassword')}</label>
                <input
                  type="password"
                  autoComplete="new-password"
                  value={passwordSettings.newPassword}
                  onChange={(e) => setPasswordSettings(prev => ({ ...prev, newPassword: e.target.value }))}
                  className="input"
                  placeholder={auth('placeholders.newPassword')}
                />
              </div>
              <div>
                <label className="label">{auth('fields.confirmPassword')}</label>
                <input
                  type="password"
                  autoComplete="new-password"
                  value={passwordSettings.confirmPassword}
                  onChange={(e) => setPasswordSettings(prev => ({ ...prev, confirmPassword: e.target.value }))}
                  className="input"
                  placeholder={auth('placeholders.confirmPassword')}
                />
              </div>
              <button
                type="button"
                onClick={handleChangePassword}
                disabled={isPasswordSaving}
                className="btn-primary btn-sm"
              >
                {isPasswordSaving ? common('actions.saving') : t('settings.passwordSave')}
              </button>
            </div>
          </section>
        )}

        <DeleteAccount hasPassword={canChangePassword} />
        <RightsLinks />
      </main>

      {isPlanPickerOpen && (
        <div className="fixed inset-0 z-50 overflow-y-auto px-5 pb-6 pt-16" style={{ backgroundColor: '#ffffff' }}>
          {planPickerStep === 'plans' ? (
            <div className="mx-auto max-w-7xl">
              <div className="flex items-start justify-between gap-6">
                <div>
                  <h2 className="text-[52px] font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.00' }}>
                    {t('settings.choosePlan')}
                  </h2>
                </div>
                <button
                  type="button"
                  onClick={closePlanPicker}
                  className="flex h-10 w-10 flex-shrink-0 items-center justify-center rounded-full transition-colors"
                  style={{ color: '#5b616e' }}
                  onMouseEnter={e => (e.currentTarget.style.backgroundColor = '#eef0f3')}
                  onMouseLeave={e => (e.currentTarget.style.backgroundColor = 'transparent')}
                  aria-label={common('actions.close')}
                >
                  <XMarkIcon className="h-5 w-5" />
                </button>
              </div>

              {failed && <button type="button" className="text-sm text-blue-700 underline" onClick={retry}>{common('errors.planRetry')}</button>}
              <div className="mt-10 grid grid-cols-1 gap-5 lg:grid-cols-2">
                {renderedPlans.map(plan => {
                  const isCurrent = currentPlan === plan.id
                  const isPayable = plan.name === 'Plus'
                  const hasUsdPrice = plan.price.startsWith('$')
                  const buttonLabel = isCurrent
                    ? common('status.currentPlan')
                    : isPayable
                      ? 'Plus'
                      : common('status.free')

                  return (
                    <section
                      key={plan.id}
                      className="flex min-h-[500px] flex-col p-8"
                      style={{
                        border: isCurrent ? '2px solid #0a0b0d' : '1px solid rgba(91,97,110,0.2)',
                        borderRadius: '24px',
                        backgroundColor: '#ffffff',
                      }}
                    >
                      <div className="flex items-start justify-between gap-4">
                        <div>
                          <h3 className="text-[32px] font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.13' }}>
                            {plan.name}
                          </h3>
                          <p className="mt-3 text-sm font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.5' }}>
                            {plan.tagline}
                          </p>
                        </div>
                        {isCurrent && (
                          <span className="rounded-full px-2.5 py-1 text-xs font-semibold leading-none" style={{ backgroundColor: '#eef0f3', color: '#5b616e' }}>
                            {t('settings.current')}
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

                       {priceFailed && <button type="button" className="text-blue-700 underline" onClick={reloadPrice}>{t('priceRetry')}</button>}
                    <button
                        type="button"
                        disabled={!quote || !isPayable || isCurrent || !currentPlan}
                        onClick={isPayable ? () => setPlanPickerStep('checkout') : undefined}
                        className="mt-8 w-full px-5 py-3 text-base font-semibold transition-colors focus:outline-none focus:ring-2 focus:ring-black disabled:cursor-not-allowed"
                        style={{
                          borderRadius: '56px',
                          border: isCurrent ? '1px solid #0052ff' : isPayable ? '1px solid #0052ff' : '1px solid rgba(91,97,110,0.2)',
                          backgroundColor: isCurrent ? '#0052ff' : isPayable ? '#0052ff' : '#ffffff',
                          color: isCurrent ? '#ffffff' : isPayable ? '#ffffff' : '#0a0b0d',
                        }}
                        onMouseEnter={(event) => {
                          if (event.currentTarget.disabled || !isPayable) return
                          event.currentTarget.style.backgroundColor = '#578bfa'
                          event.currentTarget.style.borderColor = '#578bfa'
                        }}
                        onMouseLeave={(event) => {
                          if (!isPayable) return
                          event.currentTarget.style.backgroundColor = '#0052ff'
                          event.currentTarget.style.borderColor = '#0052ff'
                        }}
                      >
                        {buttonLabel}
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
            </div>
          ) : (
            <div className="mx-auto max-w-5xl">
              <div className="mb-8 flex items-center justify-between gap-6">
                <button
                  type="button"
                  onClick={() => setPlanPickerStep('plans')}
                  className="flex items-center gap-3 text-sm font-semibold transition-colors"
                  style={{ color: '#0a0b0d' }}
                >
                  <ArrowLeftIcon className="h-5 w-5" />
                  {t('settings.backToPlans')}
                </button>
                <button
                  type="button"
                  onClick={closePlanPicker}
                  className="flex h-10 w-10 items-center justify-center rounded-full transition-colors"
                  style={{ color: '#5b616e' }}
                  onMouseEnter={e => (e.currentTarget.style.backgroundColor = '#eef0f3')}
                  onMouseLeave={e => (e.currentTarget.style.backgroundColor = 'transparent')}
                  aria-label={common('actions.close')}
                >
                  <XMarkIcon className="h-5 w-5" />
                </button>
              </div>

              <div
                className="grid overflow-hidden lg:grid-cols-[0.9fr_1.1fr]"
                style={{ border: '1px solid rgba(91,97,110,0.2)', borderRadius: '24px', backgroundColor: '#ffffff' }}
              >
                <aside className="p-8 lg:p-10" style={{ backgroundColor: '#0a0b0d', color: '#ffffff' }}>
                  <p className="text-sm font-semibold" style={{ color: 'rgba(255,255,255,0.68)', lineHeight: '1.5' }}>
                    Chat Resume Plus
                  </p>
                  <h2 className="mt-3 text-[52px] font-semibold" style={{ lineHeight: '1.00' }}>
                    {t('settings.confirmSubscription')}
                  </h2>
                  <p className="mt-5 text-base" style={{ color: 'rgba(255,255,255,0.72)', lineHeight: '1.5' }}>
                    {t('settings.checkoutDescription')}
                    {entitlements?.monthly_ai && <span className="mt-2 block">
                      {t('settings.afterUpgrade', { count: Math.max(0, 200 - entitlements.monthly_ai.used) })}
                    </span>}
                  </p>

                  <div className="my-8 h-px" style={{ backgroundColor: 'rgba(255,255,255,0.18)' }} />

                  <div className="space-y-4 text-base">
                    <div className="flex items-center justify-between gap-6">
                      <span style={{ color: 'rgba(255,255,255,0.72)' }}>{t('settings.subtotal')}</span>
                      <span className="font-semibold">{checkoutAmount}</span>
                    </div>
                    <div className="flex items-center justify-between gap-6 text-lg font-semibold">
                      <span>{t(creem ? 'settings.taxNote' : 'settings.total')}</span>
                      {!creem && <span>{checkoutAmount}</span>}
                    </div>
                  </div>
                </aside>

                <main className="p-8 lg:p-10">
                  <section>
                    <h3 className="text-[32px] font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.13' }}>
                      {t('settings.contact')}
                    </h3>
                    <div className="mt-5 rounded-2xl border px-5 py-4" style={{ borderColor: 'rgba(91,97,110,0.2)', backgroundColor: '#ffffff' }}>
                      <p className="text-sm font-semibold" style={{ color: '#5b616e' }}>{auth('fields.email')}</p>
                      <p className="mt-1 truncate text-base" style={{ color: '#0a0b0d' }}>{user.email}</p>
                    </div>
                  </section>

                  <section className="mt-8">
                    <h3 className="text-[32px] font-semibold" style={{ color: '#0a0b0d', lineHeight: '1.13' }}>
                      {t('settings.paymentMethod')}
                    </h3>
                    {creem && (
                      <div className="mt-5 rounded-2xl border border-blue-200 bg-blue-50 p-5">
                        <p className="font-semibold">{t('settings.cardTitle')}</p>
                        <p className="mt-1 text-sm text-gray-600">{t('settings.cardDescription')}</p>
                        <button type="button" onClick={() => startCheckout('creem')} disabled={blocked}
                          className="mt-4 w-full rounded-full bg-blue-700 px-5 py-4 font-semibold text-white hover:bg-blue-800 disabled:opacity-50">
                          {isBillingLoading ? t('settings.paypalRedirecting') : t('settings.cardPay')}
                        </button>
                      </div>
                    )}
                    {(!creem || paypal) && (
                      <button type="button" onClick={() => startCheckout('paypal')} disabled={!paypal || blocked}
                        className={`mt-5 w-full rounded-full border border-blue-700 px-5 py-4 font-semibold disabled:opacity-50 ${creem ? 'text-blue-700 hover:bg-blue-50' : 'bg-blue-700 text-white hover:bg-blue-800'}`}>
                        {isBillingLoading ? t('settings.paypalRedirecting') : t('settings.paypalPay')}
                      </button>
                    )}
                    {priceFailed && <button type="button" className="mt-4 text-blue-700 underline" onClick={reloadPrice}>{t('priceRetry')}</button>}
                  </section>
                  <RightsLinks />
                </main>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

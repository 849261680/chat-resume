'use client'
// 用于提供 app/[locale]/settings/page.tsx 模块。

import CheckoutDialog from '@/components/ui/CheckoutDialog'
import DeleteAccount from '@/components/rights/DeleteAccount'
import { RightsLinks } from '@/components/rights/RightsPage'
import { useState, useEffect } from 'react'
import { useAuth, type User } from '@/lib/auth'
import { Link, useRouter } from '@/i18n/navigation'
import {
  ArrowLeftIcon,
  KeyIcon,
  XMarkIcon,
} from '@heroicons/react/24/outline'
import toast from 'react-hot-toast'
import PlanCards from '@/components/ui/PlanCards'
import { useEntitlements, usePrice } from '@/hooks/useEntitlements'
import { billingApi } from '@/lib/api'
import { apiFetch, handleApiResponse } from '@/lib/httpClient'
import { useTranslations } from 'next-intl'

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
  const membership = useEntitlements(true)
  const { plan: currentPlan, provider, subscriptionStatus, subscriptionId, entitlements, failed, syncFailed, retry } = membership
  const prices = usePrice()
  const { plan: quote, priceFailed, reloadPrice } = prices
  const pending = subscriptionStatus === 'PAYPAL_REVIEW' || subscriptionStatus === 'APPROVAL_PENDING'
  const [isPlanPickerOpen, setIsPlanPickerOpen] = useState(false)
  const [planPickerStep, setPlanPickerStep] = useState<'plans' | 'checkout'>('plans')
  const [openedFromUpgradeLink, setOpenedFromUpgradeLink] = useState(false)
  const showingCheckout = isPlanPickerOpen && planPickerStep === 'checkout'
  const [fullName, setFullName] = useState(user.full_name || '')
  const [passwordSettings, setPasswordSettings] = useState({
    currentPassword: '',
    newPassword: '',
    confirmPassword: '',
  })
  const t = useTranslations('dashboard')
  const common = useTranslations('common')
  const auth = useTranslations('auth')

  useEffect(() => {
    const query = new URLSearchParams(window.location.search)
    if (openedFromUpgradeLink || query.get('upgrade') !== '1') return
    if (!currentPlan && !failed && query.get('checkout') !== 'plus') return
    setOpenedFromUpgradeLink(true)
    setPlanPickerStep(pending || query.get('checkout') === 'plus' ? 'checkout' : 'plans')
    setIsPlanPickerOpen(true)
  }, [currentPlan, pending, failed])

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
            {!showingCheckout && subscriptionStatus && t.has('settings.subscription.' + subscriptionStatus) && (
              <p className="mt-1 text-sm text-gray-600">{t('settings.subscription.' + subscriptionStatus)}</p>
            )}
          </div>
          {failed && <button type="button" className="text-sm text-blue-700 underline" onClick={retry}>{common('errors.planRetry')}</button>}
          <div className="flex flex-wrap gap-4">
            {subscriptionId && !pending && ['APPROVED', 'ACTIVE', 'PAYMENT_FAILED', 'REFUNDED', 'SUSPENDED'].includes(subscriptionStatus ?? '') && (
              <button type="button" className="text-red-700 disabled:opacity-50"
                disabled={isBillingLoading} onClick={cancelSubscription}>
                {t('settings.cancelSubscription')}
              </button>
            )}
            {pending && !showingCheckout && <button className="rounded-full bg-blue-700 px-5 py-3 font-semibold text-white"
              onClick={() => { setPlanPickerStep('checkout'); setIsPlanPickerOpen(true) }}>
              {t('checkout.manage')}
            </button>}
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

      {showingCheckout && (
        <CheckoutDialog membership={membership} prices={prices} email={user.email} onClose={closePlanPicker} />
      )}
      {isPlanPickerOpen && planPickerStep === 'plans' && (
        <div className="fixed inset-0 z-50 overflow-y-auto px-5 pb-6 pt-16" style={{ backgroundColor: '#ffffff' }}>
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
              <PlanCards
                quote={quote}
                priceFailed={priceFailed}
                reloadPrice={reloadPrice}
                currentPlan={currentPlan}
                upgradeDisabled={!currentPlan}
                onUpgrade={() => setPlanPickerStep('checkout')}
                freeLabel={t('pricing.free')}
              />
            </div>
        </div>
      )}
    </div>
  )
}

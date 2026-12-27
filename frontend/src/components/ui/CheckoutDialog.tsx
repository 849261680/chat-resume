// 定价页和设置页共用同一个付款窗口，所有状态以账户和支付渠道的核对结果为准。
import { useEffect, useRef, useState } from 'react'
import { useLocale, useTranslations } from 'next-intl'
import { XMarkIcon } from '@heroicons/react/24/outline'
import type { useEntitlements, usePrice } from '@/hooks/useEntitlements'
import { billingApi } from '@/lib/api'
import { Link } from '@/i18n/navigation'
import SupportForm from '@/components/rights/SupportForm'
import { RightsLinks } from '@/components/rights/RightsPage'

type Props = {
  membership: ReturnType<typeof useEntitlements>
  prices: ReturnType<typeof usePrice>
  email: string
  onClose: () => void
}
type Method = 'creem' | 'paypal'
const primary = 'w-full rounded-full bg-[#0052ff] px-4 py-3 font-semibold text-white hover:bg-blue-700 disabled:opacity-50'
const secondary = 'w-full rounded-full border border-gray-300 px-4 py-3 font-semibold hover:bg-gray-50 disabled:opacity-50'

// 不在打开、刷新、关闭或切换窗口时发起扣款。
export default function CheckoutDialog({ membership, prices, email, onClose }: Props) {
  const t = useTranslations('dashboard')
  const common = useTranslations('common')
  const locale = useLocale()
  const dialog = useRef<HTMLDialogElement>(null)
  const lock = useRef(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)
  const [confirmation, setConfirmation] = useState<{ id: string, action: 'cancel' | 'switch' } | null>(null)
  const { provider, subscriptionId, subscriptionStatus: status, cancelRequested, retry, refreshing } = membership
  const intent = confirmation?.id === subscriptionId ? confirmation?.action : null
  const review = status === 'PAYPAL_REVIEW'
  const pending = status === 'APPROVAL_PENDING' || review
  const cardPending = pending && provider === 'creem'
  const paused = cardPending && cancelRequested
  const available = status === 'FREE' || status === 'EXPIRED' || status === 'CANCELLED'
  const blocked = busy || refreshing || membership.syncFailed || membership.plan !== 'free'
  const { plan, paypal, creem, priceFailed, reloadPrice } = prices
  const currentQuote = pending && provider ? prices[provider] : plan

  useEffect(() => {
    const node = dialog.current!
    node.showModal()
    return () => node.close()
  }, [])

  // 浏览器后退恢复页面时重新核对平台结果。
  useEffect(() => {
    function restore(event: PageTransitionEvent) {
      if (!event.persisted) return
      lock.current = false
      setBusy(false)
      retry()
    }
    window.addEventListener('pageshow', restore)
    return () => window.removeEventListener('pageshow', restore)
  }, [retry])

  // 只允许用户主动继续当前订单，或在旧订单确认失效后选择新渠道。
  async function act(action: Method | 'cancel') {
    if (blocked || lock.current || review || (pending && cancelRequested && !paused)) return
    if (pending && (!subscriptionId || !provider || (action !== 'cancel' && action !== provider))) return
    let redirecting = false
    lock.current = true
    setBusy(true)
    setError(false)
    try {
      if (action === 'cancel') {
        if (!pending || provider !== 'paypal' || !subscriptionId || intent !== 'cancel') return
        await billingApi.cancelCheckout(provider, subscriptionId)
        retry()
        return
      }
      const quote = prices[action]
      if (!quote || (!available && !pending)) return
      const resumeId = pending ? subscriptionId! : undefined
      const checkout = action === 'creem'
        ? await billingApi.createCreemSubscription(quote, locale, resumeId, paused)
        : await billingApi.createPayPalSubscription(quote, resumeId)
      window.location.assign(checkout.approval_url)
      redirecting = true
    } catch {
      setError(true)
      reloadPrice()
      retry()
    } finally {
      if (!redirecting) {
        lock.current = false
        setBusy(false)
      }
    }
  }

  // 核对失败时仅提供重查和客服入口。
  function paymentOptions() {
    if (refreshing && !pending) return <p>{common('actions.loading')}</p>
    if (membership.failed || membership.syncFailed) return <p role="alert">{t('syncFailed')}{' '}
      {!pending && <Link className="text-blue-700 underline" href="/support">{t('supportPayment')}</Link>}
    </p>
    if (review) return <p>{t('settings.reviewHelp')}</p>
    if (pending && cancelRequested && !paused) return <p role="status">{t('checkout.wait')}</p>
    if (pending && intent === 'cancel' && provider === 'paypal') return (
      <>
        <p>{t('checkout.cancelHelp')}</p>
        <button className={primary} disabled={blocked} onClick={() => act('cancel')}>{t('checkout.confirm')}</button>
        <button className={secondary} disabled={busy} onClick={() => setConfirmation(null)}>{t('settings.back')}</button>
      </>
    )
    if (pending && provider && subscriptionId) return (
      <>
        {intent === 'switch' && <p role="status" className="rounded-xl bg-blue-50 p-3 text-sm text-blue-950">
          {refreshing ? common('actions.loading') : t('checkout.switchHelp')}
        </p>}
        <button className={primary} disabled={blocked || !currentQuote}
          onClick={() => act(provider)}>{busy ? t('settings.paypalRedirecting') : t('checkout.resume')}</button>
        {(cardPending ? paypal : creem) && (
          <button className={secondary} disabled={blocked} onClick={() => {
            setConfirmation({ id: subscriptionId, action: 'switch' })
            setError(false)
            retry()
          }}>{t('checkout.switch')}</button>
        )}
        <button className="w-full py-2 font-medium text-gray-600" disabled={busy} onClick={onClose}>
          {t('checkout.later')}
        </button>
        {provider === 'paypal' && <button className="w-full text-sm text-red-700" disabled={blocked}
          onClick={() => setConfirmation({ id: subscriptionId, action: 'cancel' })}>{t('checkout.cancel')}</button>}
        <p className="border-t pt-3 text-center text-sm text-gray-600">{t('checkout.pendingHelp')}</p>
      </>
    )
    if (!available || membership.plan === 'plus') return (
      <p role="status">{status && t.has('settings.subscription.' + status)
        ? t('settings.subscription.' + status) : t('syncFailed')}</p>
    )
    return (
      <>
        {confirmation && <p role="status" className="text-green-800">{t('checkout.closed')}</p>}
        <p className="text-sm leading-6 text-gray-600">{t('settings.checkoutDescription')}</p>
        {membership.entitlements?.monthly_ai && <p className="text-sm">{t('settings.afterUpgrade',
          { count: Math.max(0, 200 - membership.entitlements.monthly_ai.used) })}</p>}
        {creem && <button className={primary} disabled={blocked} onClick={() => act('creem')}>{t('settings.cardPay')}</button>}
        {(!creem || paypal) && <button className={creem ? secondary : primary} disabled={blocked || !paypal}
          onClick={() => act('paypal')}>{t('settings.paypalPay')}</button>}
      </>
    )
  }

  return (
    <dialog ref={dialog} aria-labelledby="checkout-title" onCancel={onClose}
      className="m-auto max-h-[90dvh] w-[min(92vw,30rem)] overflow-y-auto overscroll-contain rounded-3xl bg-white p-5 text-[#0a0b0d] shadow-xl backdrop:bg-slate-950/50 backdrop:backdrop-blur-sm sm:p-8">
      <header className="flex items-start justify-between gap-3">
        <div>
          <p className="text-sm font-semibold text-blue-700">Chat Resume Plus</p>
          <h2 id="checkout-title" className="mt-2 text-2xl font-semibold">
            {pending ? t(review ? 'settings.subscription.PAYPAL_REVIEW' : 'checkout.pending') : t('settings.paymentMethod')}
          </h2>
        </div>
        <button aria-label={common('actions.close')} onClick={onClose} className="rounded-full bg-gray-100 p-2">
          <XMarkIcon className="h-5 w-5" />
        </button>
      </header>
      <div className="my-5 rounded-2xl bg-slate-50 p-4">
        <p className="truncate text-sm text-gray-600">{email}</p>
        {currentQuote && !review && <p className="mt-1 text-lg font-semibold">US${currentQuote.price} {t('pricing.period')}</p>}
        {pending && <p className="text-sm">{provider === 'paypal' ? 'PayPal' : 'Creem · ' + t('settings.cardTitle')}</p>}
      </div>
      <div className="space-y-3 leading-6" aria-busy={busy || refreshing}>
        {paymentOptions()}
        {error && <p role="alert" className="text-red-700">{t(cardPending ? 'checkout.verifyFailed' : 'checkoutRetry')}</p>}
        {!review && (!cancelRequested || paused) && (priceFailed || (pending && !currentQuote && plan)) && <button className="text-blue-700 underline" onClick={reloadPrice}>{t('priceRetry')}</button>}
        {(pending || membership.failed || membership.syncFailed) && <button disabled={busy || refreshing}
          className="block w-full text-sm font-semibold text-blue-700 disabled:opacity-50"
          onClick={() => { setError(false); retry() }}>{t('checkPending')}</button>}
      </div>
      {pending && subscriptionId && <details className="mt-4 border-t pt-4 text-sm">
        <summary className="cursor-pointer text-gray-600">{t('supportPayment')}</summary>
        <p className="my-2 break-all">{t('settings.checkoutReference', { id: subscriptionId })}</p>
        <SupportForm refund={false} initialMessage={t('settings.pendingRequest', { id: subscriptionId })} />
      </details>}
      {!pending && <RightsLinks />}
    </dialog>
  )
}

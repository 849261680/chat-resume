// 登录后从后端读取套餐，查询失败时保持未知状态，避免误报 Free。
import { useEffect, useState } from 'react'
import { useTranslations } from 'next-intl'
import { billingApi, type BillingPlan } from '@/lib/api'
import { useAuth } from '@/lib/auth'

// 设置页每次打开均主动同步待确认订阅，随后重新读取实际权益。
async function loadMembership(syncReturn: boolean) {
  let status = syncReturn ? await billingApi.getStatus() : undefined
  let syncFailed = false
  if (status?.provider === 'paypal' && status.subscription_id && status.status === 'APPROVAL_PENDING') {
    try {
      status = await billingApi.syncPayPalSubscription(status.subscription_id)
      if (['EXPIRED', 'CANCELLED'].includes(status.status)) status = await billingApi.getStatus()
    } catch {
      syncFailed = true
    }
  }
  if (status?.provider === 'creem' && status.subscription_id && !['CANCELLED', 'EXPIRED'].includes(status.status)) {
    try {
      await billingApi.updateCreemSubscription(status.subscription_id, 'sync')
      status = await billingApi.getStatus()
    } catch {
      syncFailed = true
    }
  }
  const membership = await billingApi.getEntitlements()
  return {
    ...membership,
    syncFailed,
    subscriptionStatus: status?.status,
    provider: status?.provider,
    subscriptionId: status?.subscription_id,
  }
}

// 账户切换后不复用上一用户的结果。
export function useEntitlements(syncReturn = false) {
  const { user, isLoading } = useAuth()
  const id = isLoading ? undefined : user?.id
  const [attempt, setAttempt] = useState(0)
  const [result, setResult] = useState<{ id: number, data: Awaited<ReturnType<typeof loadMembership>> | null }>()
  useEffect(() => {
    if (id == null) return
    let current = true
    // Keep the current order and any support draft mounted during background refresh.
    loadMembership(syncReturn)
      .then(data => { if (current) setResult({ id, data }) })
      .catch(() => { if (current) setResult({ id, data: null }) })
    return () => { current = false }
  }, [id, syncReturn, attempt])
  const data = result?.id === id ? result?.data : undefined
  // Recheck a hosted checkout while settings are open, without starting another order.
  useEffect(() => {
    if (!syncReturn || data?.provider !== 'creem' || data.subscriptionStatus !== 'APPROVAL_PENDING') return
    const timer = window.setTimeout(() => setAttempt(value => value + 1), 60000)
    return () => window.clearTimeout(timer)
  }, [data, syncReturn])
  return {
    syncFailed: data?.syncFailed,
    plan: data?.plan,
    provider: data?.provider,
    subscriptionId: data?.subscriptionId,
    subscriptionStatus: data?.subscriptionStatus,
    entitlements: data?.entitlements,
    failed: data === null,
    retry: () => setAttempt(value => value + 1),
  }
}

// A failed provider must not prevent checkout with the other provider.
export function usePrice() {
  const [quotes, setQuotes] = useState<{ paypal: BillingPlan | null, creem: BillingPlan | null }>()
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let active = true
    setQuotes(undefined)
    Promise.all([
      billingApi.getPayPalPlan().catch(() => null),
      billingApi.getCreemPlan().catch(() => null),
    ]).then(([paypal, creem]) => {
      if (active) setQuotes({ paypal, creem })
    })
    return () => { active = false }
  }, [attempt])
  const plan = quotes?.creem ?? quotes?.paypal ?? null
  const paypal = Number(quotes?.paypal?.price) === Number(plan?.price) ? quotes?.paypal : null
  return { plan, paypal, creem: quotes?.creem, priceFailed: !!quotes && !plan, reloadPrice: () => setAttempt(n => n + 1) }
}

// Share the verified price across plan cards and checkout.
export function usePlanCards(plan: BillingPlan | null) {
  const t = useTranslations('dashboard.pricing.plans')
  const price = plan ? '$' + plan.price : '—'
  return (['free', 'plus'] as const).map(id => ({
    id,
    name: id === 'free' ? 'Free' : 'Plus',
    price: id === 'free' ? '$0' : price,
    tagline: t(`${id}.tagline`),
    features: t.raw(`${id}.features`) as string[],
  }))
}

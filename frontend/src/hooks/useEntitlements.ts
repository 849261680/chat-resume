// 登录后从后端读取套餐，查询失败时保持未知状态，避免误报 Free。
import { useEffect, useState } from 'react'
import { useTranslations } from 'next-intl'
import { billingApi, type PayPalPlan } from '@/lib/api'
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
  const membership = await billingApi.getEntitlements()
  return {
    ...membership,
    syncFailed,
    subscriptionStatus: status?.status,
    subscriptionId: status?.provider === 'paypal' ? status.subscription_id : null,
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
    setResult(undefined)
    loadMembership(syncReturn)
      .then(data => { if (current) setResult({ id, data }) })
      .catch(() => { if (current) setResult({ id, data: null }) })
    return () => { current = false }
  }, [id, syncReturn, attempt])
  const data = result?.id === id ? result?.data : undefined
  return {
    syncFailed: data?.syncFailed,
    plan: data?.plan,
    subscriptionId: data?.subscriptionId,
    subscriptionStatus: data?.subscriptionStatus,
    entitlements: data?.entitlements,
    failed: data === null,
    retry: () => setAttempt(value => value + 1),
  }
}

// Keep checkout disabled until the public price has been verified.
export function usePrice() {
  const [plan, setPlan] = useState<PayPalPlan | null>(null)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let active = true
    setPlan(null)
    setFailed(false)
    billingApi.getPayPalPlan()
      .then(value => { if (active) setPlan(value) })
      .catch(() => { if (active) setFailed(true) })
    return () => { active = false }
  }, [attempt])
  return { paypalPlan: plan, priceFailed: failed, reloadPrice: () => setAttempt(n => n + 1) }
}

// 定价、账户和结账共用相同的在售套餐与 PayPal 价格。
export function usePlanCards(paypal: PayPalPlan | null) {
  const t = useTranslations('dashboard.pricing.plans')
  const price = !paypal ? '—' : paypal.currency_code === 'USD'
    ? '$' + paypal.price : paypal.price + ' ' + paypal.currency_code
  return (['free', 'plus'] as const).map(id => ({
    id,
    name: id === 'free' ? 'Free' : 'Plus',
    price: id === 'free' ? '$0' : price,
    tagline: t(`${id}.tagline`),
    features: t.raw(`${id}.features`) as string[],
  }))
}

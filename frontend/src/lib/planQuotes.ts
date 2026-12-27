// Publish verified monthly checkout options without waiting for both providers.
import type { BillingPlan } from './api'

type Provider = 'creem' | 'paypal'
export type Quotes = Partial<Record<Provider, BillingPlan | null>>

// Only expose decimal amounts that can be displayed as monthly US dollars.
export function validMonthlyPlan(plan: BillingPlan) {
  return plan.interval === 'MONTH' && plan.currency_code === 'USD' &&
    typeof plan.price === 'string' && /^\d{1,8}(?:\.\d{1,2})?$/.test(plan.price) && Number(plan.price) > 0
}

// Keep the first displayed amount stable until the user retries.
export function watchQuotes(requests: Record<Provider, Promise<BillingPlan | null>>, publish: (quotes: Quotes) => void) {
  let active = true
  let quotes: Quotes = {}
  // An unavailable or conflicting channel cannot change the other button.
  function receive(provider: Provider, plan: BillingPlan | null) {
    if (!active) return
    const current = quotes.creem ?? quotes.paypal
    const matches = !current || Number(current.price) === Number(plan?.price)
    quotes = { ...quotes, [provider]: matches ? plan : null }
    publish(quotes)
  }
  for (const provider of ['paypal', 'creem'] as const) {
    requests[provider].then(plan => receive(provider, plan), () => receive(provider, null))
  }
  return () => { active = false }
}

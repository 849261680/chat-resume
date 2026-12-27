// 在隔离服务中验证真实 Free 账户，再模拟账单异常和 Plus 返回值。
import { test, expect } from '@playwright/test'
import { apiBase, DEFAULT_PASSWORD, registerUser, uniqueEmail } from '../helpers'

test.skip(!process.env.RESUME_E2E_DIR, '通过 npm run e2e:resume 启动隔离服务')

test('超额简历仍可访问，权益失败可重试，Plus 用户不再看到升级入口', async ({ page }) => {
  await page.route('**/api/resumes/', route => route.fulfill({
    json: Array.from({ length: 4 }, (_, i) => ({
      id: i + 1, title: 'Sample-' + i, content: {}, updated_at: '2026-01-01T00:00:00Z',
    })),
  }))
  await registerUser(page, uniqueEmail('membership'))
  await expect(page.getByText('升级 Plus', { exact: true })).toBeVisible()
  await expect(page.getByText(/^Sample-\d$/)).toHaveCount(4)
  await page.route('**/api/billing/entitlements', route => route.fulfill({
    json: { plan: 'plus', is_paid: true, entitlements: {
      resumes: { limit: null, used: 4, remaining: null },
      monthly_interviews: { limit: null, used: 0, remaining: null },
      jd_ocr: true, pdf_export: true,
    } },
  }))
  await page.route('**/api/billing/entitlements', route => route.fulfill({ status: 503 }), { times: 1 })
  await page.reload()
  await page.getByText('套餐查询失败，点击重试').click()
  await expect(page.getByText(/Plus 可保存无限简历/)).toBeVisible()
  await expect(page.getByText('升级 Plus')).toHaveCount(0)
  await page.route('**/api/billing/status', route => route.fulfill({
    json: { provider: 'paypal', subscription_id: 'I-TEST', status: 'APPROVAL_PENDING', is_active: false },
  }))
  await page.route('**/api/billing/paypal/subscriptions/I-TEST/sync', route => route.fulfill({
    json: { provider: 'paypal', subscription_id: 'I-TEST', status: 'ACTIVE', is_active: true },
  }))
  await page.goto('/zh/settings?billing=success')
  await expect(page.getByText('订阅生效中')).toBeVisible()
  await expect(page.getByRole('button', { name: '取消订阅' })).toBeVisible()
  await page.getByRole('button', { name: '选择套餐' }).click()
  await expect(page.getByText('当前套餐 · Plus')).toHaveCount(1)
  await expect(page.getByText('Pro', { exact: true })).toHaveCount(0)
  await page.goto('/en/pricing')
  await expect(page.getByRole('button', { name: 'Current plan' })).toBeDisabled()
  await expect(page.getByText('Unlimited resumes', { exact: true })).toBeVisible()
  await expect(page.getByText('Pro', { exact: true })).toHaveCount(0)
})

// 退款后仍能管理续费，确认前和接口失败时均保留原状态。
test('取消订阅支持放弃确认和失败重试', async ({ page }) => {
  await registerUser(page, uniqueEmail('cancel'))
  await page.waitForURL('**/zh/dashboard', { timeout: 25000 })
  let attempts = 0
  const subscription = { provider: 'paypal', subscription_id: 'I-TEST', status: 'REFUNDED', is_active: false }
  await page.route('**/api/billing/status', route => route.fulfill({ json: subscription }))
  // 首次取消失败，重试成功后同步状态。
  await page.route('**/api/billing/paypal/subscriptions/I-TEST/cancel', route => {
    expect(route.request().method()).toBe('POST')
    if (++attempts === 1) return route.fulfill({ status: 502, json: {} })
    subscription.status = 'CANCELLED'
    return route.fulfill({ json: subscription })
  })
  await page.goto('/zh/settings?billing=success')
  await expect(page.getByText(/本期已全额退款/)).toBeVisible()
  const cancel = page.getByRole('button', { name: '取消订阅' })
  page.once('dialog', dialog => dialog.dismiss())
  await cancel.click()
  expect(attempts).toBe(0)
  page.on('dialog', dialog => dialog.accept())
  await cancel.click()
  await expect(page.getByText('取消失败，请重试')).toBeVisible()
  await cancel.click()
  await expect(page.getByText('订阅已取消', { exact: true })).toBeVisible()
  await expect(cancel).toHaveCount(0)
  expect(attempts).toBe(2)
})

// 用真实隔离数据库验证配额、关闭提示和进入结账页，全程不创建付款。
test('免费简历满额后可从付费墙进入 Plus 结账', async ({ page }) => {
  await registerUser(page, uniqueEmail('quota'))
  await page.waitForURL('**/zh/dashboard', { timeout: 30000 })
  const api = process.env.NEXT_PUBLIC_API_URL
  for (let i = 1; i <= 3; i++) {
    const response = await page.request.post(`${api}/api/resumes/`, {
      data: { title: 'Quota-' + i, content: { personal_info: { name: 'Test' } } },
    })
    expect(response.ok()).toBeTruthy()
  }
  await page.route('**/api/billing/paypal/plan', route => route.fulfill({
    json: { currency_code: 'USD', price: '10.00', interval: 'MONTH' },
  }))
  await page.reload()
  const create = page.getByRole('button', { name: /从空白简历开始/ })
  await create.click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('3 份简历')
  await dialog.getByRole('button', { name: '暂不升级' }).click()
  await expect(page.getByText('Quota-1', { exact: true })).toBeVisible()
  await create.click()
  await dialog.getByRole('link', { name: '查看 Plus 套餐' }).click()
  await expect(page.getByText('每月 200 条 AI 消息')).toBeVisible()
  await page.getByRole('button', { name: '立即升级', exact: true }).click()
  await expect(page.getByRole('button', { name: '使用 PayPal 支付' })).toBeVisible()
})

test('Visitors can retry a failed quote and preserve Plus intent through registration', async ({ page }) => {
  await page.route('**/api/billing/paypal/plan', route => route.fulfill({
    json: { price: '10.00', currency_code: 'USD', interval: 'MONTH' },
  }))
  await page.route('**/api/billing/paypal/plan', route => route.fulfill({ status: 503 }), { times: 1 })
  await page.goto('/en/pricing')
  const plus = page.getByRole('button', { name: 'Upgrade now', exact: true })
  await expect(plus).toBeDisabled()
  await page.getByText('Price unavailable. Retry').click()
  await expect(page.getByText('$10', { exact: true })).toBeVisible()
  await plus.click()
  await page.locator('a[href*="register?next="]').first().click()
  await expect(page).toHaveURL(/\/en\/register\?next=/)
  await expect(page.locator('#agree-terms')).toBeVisible()
  await expect(page.locator('a[href*="google/login"]')).toHaveAttribute('href', /upgrade=true/)
  let orders = 0
  await page.route('**/api/billing/paypal/subscriptions', route => {
    orders++
    return route.abort()
  })
  await registerUser(page, uniqueEmail('upgrade'), undefined, true)
  await expect(page).toHaveURL(/settings.*checkout=plus/)
  await expect(page.getByRole('button', { name: 'Pay with PayPal' })).toBeEnabled()
  expect(orders).toBe(0)
  await page.route('**/api/billing/paypal/plan', route => route.fulfill({ status: 503 }))
  await page.reload()
  await expect(page.getByRole('button', { name: 'Pay with PayPal' })).toBeDisabled()
  expect(orders).toBe(0)
})

// 真实共享 Cookie 切换账号时，旧标签的资料和密码草稿必须一起失效。
test('同账号刷新保留草稿，另一标签切换账号后清空旧资料', async ({ page, context }) => {
  test.setTimeout(60000)
  const first = uniqueEmail('first')
  const second = uniqueEmail('second')
  await registerUser(page, first)
  await page.waitForURL('**/zh/dashboard')
  await page.goto('/en/settings')
  const email = page.locator('input[type="email"]')
  const name = page.getByPlaceholder('Enter your name')
  const password = page.getByPlaceholder('Enter your password', { exact: true })
  await expect(email).toHaveValue(first)
  await name.fill('Draft A')
  await password.fill('unsaved')
  const refreshed = page.waitForResponse(r => r.url().endsWith('/auth/me') && r.ok())
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  await refreshed
  await expect(name).toHaveValue('Draft A')

  const other = await context.newPage()
  await registerUser(other, second)
  await other.waitForURL('**/zh/dashboard')
  await expect(email).toHaveValue(second)
  await expect(name).toHaveValue('')
  await expect(password).toHaveValue('')
  await page.bringToFront()
  await name.fill('Account B')
  const saved = page.waitForResponse(r => r.url().endsWith('/auth/me') && r.request().method() === 'PUT')
  const synced = page.waitForResponse(r => r.url().endsWith('/auth/me') && r.request().method() === 'GET')
  const save = page.getByRole('button', { name: 'Save', exact: true })
  await save.click()
  expect((await saved).ok()).toBe(true)
  expect((await synced).ok()).toBe(true)
  const me = await page.request.get(apiBase + '/api/auth/me')
  expect(await me.json()).toMatchObject({ email: second, full_name: 'Account B' })

  // 只切换会话 Cookie，模拟旧表单尚未收到任何跨标签通知。
  await name.fill('Draft B')
  const login = await page.request.post(apiBase + '/api/auth/login', {
    form: { username: first, password: DEFAULT_PASSWORD },
  })
  expect(login.ok()).toBe(true)
  const rejected = page.waitForResponse(r => r.url().endsWith('/auth/me') && r.status() === 409)
  // 上次保存的提示可能遮住按钮，用键盘触发同一保存动作。
  await save.press('Enter')
  await rejected
  await expect(email).toHaveValue(first)
  await expect(name).toHaveValue('')
  const unchanged = await page.request.get(apiBase + '/api/auth/me')
  expect(await unchanged.json()).toMatchObject({ email: first, full_name: null })
})

// Creem uses its own quote, confirmation and return sync even when PayPal is unavailable.
test('Creem checkout requires a verified price and a paid return', async ({ page }) => {
  await registerUser(page, uniqueEmail('creem'))
  await page.waitForURL('**/zh/dashboard', { timeout: 25000 })
  const quote = { price: '10.00', currency_code: 'USD', interval: 'MONTH' }
  await page.route('**/api/billing/paypal/plan', route => route.fulfill({ status: 503 }))
  await page.route('**/api/billing/creem/plan', route => route.fulfill({ json: quote }))
  let state = 'FREE'
  await page.route('**/api/billing/status', route => route.fulfill({ json: {
    provider: state === 'FREE' ? null : 'creem', status: state,
    subscription_id: state === 'APPROVAL_PENDING' ? 'ch_1' : 'sub_1',
  } }))
  await page.route('**/api/billing/creem/subscriptions', route => {
    expect(route.request().postDataJSON()).toMatchObject({ price: '10.00', currency_code: 'USD', locale: 'en' })
    state = 'APPROVAL_PENDING'
    return route.fulfill({ json: { approval_url: 'https://www.creem.io/test/checkout/ch_1' } })
  })
  await page.route('https://www.creem.io/test/checkout/ch_1', route => route.fulfill({ body: 'Hosted checkout' }))
  await page.goto('/en/settings?upgrade=1&checkout=plus')
  await expect(page.getByRole('button', { name: 'Pay with PayPal' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Pay by card' }).click()
  await expect(page).toHaveURL('https://www.creem.io/test/checkout/ch_1')
  await page.route('**/api/billing/creem/subscriptions/ch_1/sync', route => {
    state = 'ACTIVE'
    return route.fulfill({ json: { ok: true } })
  })
  await page.route('**/api/billing/entitlements', route => route.fulfill({ json: {
    plan: state === 'ACTIVE' ? 'plus' : 'free', entitlements: {},
  } }))
  await page.goto('/en/settings?billing=creem')
  await expect(page.getByText(/Current plan.*Plus/i)).toBeVisible()
  await page.route('**/api/billing/creem/subscriptions/sub_1/cancel', route => {
    state = 'CANCELLED'
    return route.fulfill({ json: { ok: true } })
  })
  page.once('dialog', dialog => dialog.accept())
  await page.getByRole('button', { name: 'Cancel subscription' }).click()
  await expect(page.getByText(/Current plan.*Free/i)).toBeVisible()
})

test('Unverified PayPal order offers support and recheck without a second checkout', async ({ page }) => {
  await registerUser(page, uniqueEmail('review'))
  await page.waitForURL('**/zh/dashboard', { timeout: 30000 })
  const pending = { provider: 'paypal', subscription_id: 'I-REVIEW', status: 'APPROVAL_PENDING', is_active: false }
  await page.route('**/api/billing/status', route => route.fulfill({ json: pending }))
  await page.route('**/api/billing/paypal/subscriptions/I-REVIEW/sync', route =>
    route.fulfill({ json: { ...pending, status: 'PAYPAL_REVIEW' } }))
  await page.goto('/en/settings?upgrade=1')
  await expect(page.getByText('PayPal order needs verification')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Check pending payment' })).toBeVisible()
  await expect(page.getByRole('button', { name: /Resume PayPal checkout|Cancel subscription|Pay with PayPal/ })).toHaveCount(0)
  await page.locator('summary').filter({ hasText: 'Contact support' }).click()
  await expect(page.locator('textarea')).toHaveValue(/I-REVIEW/)
})

for (const locale of ['zh', 'en']) {
  test(`Mobile pricing shows localized benefits and billing terms (${locale})`, async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 812 })
    await page.route('**/api/billing/*/plan', route => route.fulfill({
      json: { price: '10.00', currency_code: 'USD', interval: 'MONTH' },
    }))
    await page.goto('/' + locale + '/pricing')
    const zh = locale === 'zh'
    const card = page.getByRole('region', { name: 'Plus', exact: true })
    await expect(card.getByText('Plus', { exact: true })).toHaveCount(1)
    await expect(card.getByText('$10', { exact: true })).toBeVisible()
    await expect(card.getByText(zh ? '/ 月' : '/ month')).toBeVisible()
    await expect(card.getByText(zh ? /每月自动续费/ : /Renews monthly/)).toBeVisible()
    await expect(card.getByRole('button', { name: zh ? '立即升级' : 'Upgrade now' })).toBeEnabled()
    await expect(card.getByText(zh ? /岗位截图/ : /screenshots/)).toBeVisible()
    await expect(page.getByText(zh ? '导出 PDF 简历' : 'Export resumes as PDFs', { exact: true })).toHaveCount(2)
    await expect(page.getByText(/UTC/)).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320)
  })
}

test('中文定价页原地续付，切换渠道等待确认，旧订单付款成功不会重下单', async ({ page }) => {
  await registerUser(page, uniqueEmail('pending'))
  await page.waitForURL('**/zh/dashboard')
  await page.setViewportSize({ width: 375, height: 812 })
  let state = 'APPROVAL_PENDING'
  let cancelled = false
  let orders = 0
  await page.route('**/api/billing/*/plan', route => route.fulfill({
    json: { price: '10.00', currency_code: 'USD', interval: 'MONTH' },
  }))
  await page.route('**/api/billing/status', route => route.fulfill({ json: {
    provider: 'creem', subscription_id: 'ch_test', status: state, cancel_requested: cancelled,
  } }))
  await page.route('**/api/billing/creem/subscriptions/ch_test/sync', route => route.fulfill({ json: { ok: true } }))
  await page.route('**/api/billing/checkout/creem/ch_test/cancel', route => {
    cancelled = true
    return route.fulfill({ json: { cancel_requested: true } })
  })
  await page.route('**/api/billing/*/subscriptions', route => {
    orders++
    expect(route.request().postDataJSON().resume_id).toBe('ch_test')
    return route.fulfill({ json: { approval_url: 'https://www.creem.io/test/checkout/ch_test' } })
  })
  await page.route('https://www.creem.io/test/checkout/ch_test', route => route.fulfill({ body: 'Checkout' }))
  await page.goto('/zh/pricing')
  await page.getByRole('button', { name: '立即升级' }).click()
  const dialog = page.getByRole('dialog')
  await expect(page).toHaveURL(/zh\/pricing$/)
  await dialog.getByRole('button', { name: '继续付款', exact: true }).evaluate(button => {
    const pay = button as HTMLButtonElement
    pay.click()
    pay.click()
  })
  await page.waitForURL('https://www.creem.io/test/checkout/ch_test')
  await page.goto('/zh/pricing')
  await page.getByRole('button', { name: '立即升级' }).click()
  await dialog.getByText('切换支付方式').click()
  expect(cancelled).toBe(false)
  await expect(dialog.getByText(/原付款链接失效后/)).toBeVisible()
  await expect(dialog.getByText('使用 PayPal 支付')).toHaveCount(0)
  await expect(dialog.getByRole('button', { name: '继续付款', exact: true })).toBeEnabled()
  await dialog.getByText('暂不升级').click()
  await expect(dialog).toHaveCount(0)
  expect(orders).toBe(1)
  await page.getByRole('button', { name: '立即升级' }).click()
  await expect(dialog.getByText('核对未完成的付款')).toBeEnabled()
  state = 'ACTIVE'
  await dialog.getByText('核对未完成的付款').click()
  await expect(dialog.getByText('订阅生效中')).toBeVisible()
  expect(orders).toBe(1)
})

test('English checkout unlocks payment methods only when PayPal confirms closure', async ({ page }) => {
  await registerUser(page, uniqueEmail('switch'))
  await page.waitForURL('**/zh/dashboard')
  const order = { provider: 'paypal', subscription_id: 'I-OPEN', status: 'APPROVAL_PENDING', cancel_requested: false }
  await page.route('**/api/billing/*/plan', route => route.fulfill({
    json: { price: '10.00', currency_code: 'USD', interval: 'MONTH' },
  }))
  await page.route('**/api/billing/status', route => route.fulfill({ json: order }))
  await page.route('**/api/billing/paypal/subscriptions/I-OPEN/sync', route => route.fulfill({ json: order }))
  await page.route('**/api/billing/checkout/paypal/I-OPEN/cancel', route => {
    order.cancel_requested = true
    return route.fulfill({ json: order })
  })
  await page.goto('/en/settings?upgrade=1&checkout=plus')
  const dialog = page.getByRole('dialog')
  await dialog.getByText('Cancel order', { exact: true }).click()
  await dialog.getByText('Confirm cancellation').click()
  await expect(dialog.getByText(/Waiting for the original payment link to expire/)).toBeVisible()
  await expect(dialog.getByText('Pay by card')).toHaveCount(0)
  await page.reload()
  await expect(dialog.getByText(/Waiting for the original payment link to expire/)).toBeVisible()
  await expect(dialog.getByText('Continue payment')).toHaveCount(0)
  order.status = 'CANCELLED'
  await dialog.getByText('Check pending payment').click()
  await expect(dialog.getByText('Pay by card')).toBeEnabled()
  await expect(dialog.getByText('Pay with PayPal')).toBeEnabled()
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await page.route('**/api/billing/creem/subscriptions', route => {
    expect(route.request().postDataJSON()).not.toHaveProperty('resume_id')
    return route.fulfill({ json: { approval_url: 'https://www.creem.io/test/checkout/ch_switched' } })
  })
  await page.route('https://www.creem.io/test/checkout/ch_switched', route => route.fulfill({ body: 'Checkout' }))
  await page.goto('/en/pricing')
  await page.getByRole('button', { name: 'Upgrade now' }).click()
  await dialog.getByText('Pay by card').click()
  await expect(page).toHaveURL('https://www.creem.io/test/checkout/ch_switched')
})

test('Creem legacy pause survives reload and restores only the original checkout', async ({ page }) => {
  await registerUser(page, uniqueEmail('restore'))
  await page.waitForURL('**/zh/dashboard')
  const order = { provider: 'creem', subscription_id: 'ch_old', status: 'APPROVAL_PENDING', cancel_requested: true }
  await page.route('**/api/billing/*/plan', route => route.fulfill({
    json: { price: '10.00', currency_code: 'USD', interval: 'MONTH' },
  }))
  await page.route('**/api/billing/status', route => route.fulfill({ json: order }))
  await page.route('**/api/billing/creem/subscriptions/ch_old/sync', route => route.fulfill({ json: { ok: true } }))
  await page.route('**/api/billing/checkout/creem/ch_old/cancel', route => {
    order.cancel_requested = true
    return route.fulfill({ json: order })
  })
  let attempts = 0
  const url = 'https://www.creem.io/test/checkout/ch_old'
  await page.route('**/api/billing/*/subscriptions', route => {
    attempts++
    expect(route.request().postDataJSON()).toMatchObject({ restore: true, resume_id: 'ch_old' })
    if (attempts === 1) return route.fulfill({ status: 409, json: { detail: 'creem_checkout_unavailable' } })
    return route.fulfill({ json: { approval_url: url } })
  })
  await page.route(url, route => route.fulfill({ body: 'Checkout' }))
  await page.goto('/en/settings?upgrade=1&checkout=plus')
  const dialog = page.getByRole('dialog')
  const resume = dialog.getByText('Continue payment')
  await expect(resume).toBeEnabled()
  await page.reload()
  await expect(dialog.getByText('Not now')).toBeVisible()
  expect(attempts).toBe(0)
  await resume.click()
  await expect(dialog.getByRole('alert')).toContainText('Could not verify')
  await expect(dialog.getByText('Pay with PayPal')).toHaveCount(0)
  await expect(resume).toBeEnabled()
  await resume.dblclick()
  await expect(page).toHaveURL(url)
  expect(attempts).toBe(2)
})

// Exercise the public pages and irreversible account controls with a temporary database.
import { expect, test } from '@playwright/test'
import { DEFAULT_PASSWORD, registerUser, uniqueEmail } from '../helpers'

test.skip(!process.env.RESUME_E2E_DIR, 'Requires the isolated API')

// Verify the public mailbox and keep the support form available in both languages.
test('support email is visible on the landing page and support page', async ({ page }) => {
  const address = 'support@chatresume.tech'
  for (const locale of ['zh', 'en']) {
    await page.goto('/' + locale)
    const link = page.getByRole('link', { name: address, exact: true })
    await expect(page.locator('footer').getByText(address, { exact: true })).toBeVisible()
    await expect(link).toHaveAttribute('href', 'mailto:' + address)
    await page.goto('/' + locale + '/support')
    await expect(link).toBeVisible()
    await expect(link).toHaveAttribute('href', 'mailto:' + address)
    await expect(page.locator('textarea')).toBeVisible()
  }
})

test('public policies, explicit consent and deletion', async ({ page }) => {
  for (const locale of ['zh', 'en']) {
    for (const path of ['terms', 'privacy', 'refund', 'support']) {
      await page.goto('/' + locale + '/' + path)
      await expect(page.locator('main h1')).toBeVisible()
    }
  }
  await page.goto('/en/refund')
  await expect(page.locator('select[name="category"]')).toHaveValue('refund')
  await page.getByLabel('Contact email').fill('test@example.com')
  await page.getByLabel('Message', { exact: true }).fill('Test refund request')
  await page.route('**/api/auth/support', route => route.fulfill({ status: 503 }))
  await page.getByRole('button', { name: 'Submit request' }).click()
  await expect(page.getByText('Could not confirm submission.', { exact: false })).toBeVisible()
  await expect(page.locator('textarea')).toHaveValue('Test refund request')
  await page.goto('/zh/register')
  const google = page.locator('a[href*="google/login"]')
  await expect(google).toHaveAttribute('aria-disabled', 'true')
  await page.locator('#agree-terms').check()
  await expect(google).toHaveAttribute('href', /policy_version=2026-12-26/)
  await registerUser(page, uniqueEmail('rights'))
  await expect(page).toHaveURL(/dashboard|resumes/)
  await page.goto('/zh/settings')
  await page.getByText('注销账号', { exact: true }).click()
  await page.locator('#delete-credential').fill(DEFAULT_PASSWORD)
  const submit = page.getByRole('button', { name: '永久注销' })
  await expect(submit).toBeDisabled()
  await page.locator('#delete-confirm').fill('DELETE')
  await submit.click()
  await expect(page).toHaveURL(/zh\/login/)
  await page.goto('/zh/settings')
  await expect(page).toHaveURL(/zh\/login/)
})

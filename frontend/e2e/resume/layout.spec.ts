// 从编辑页切换模板，验证延迟确认、写入失败和重新加载后的布局恢复。
import { expect, test } from '@playwright/test'
import { apiBase, registerUser, uniqueEmail } from '../helpers'

test.skip(!process.env.RESUME_E2E_DIR, '请用 bash e2e/resume/run.sh 启动隔离服务')

test('旧布局确认不会覆盖新模板，保存失败刷新后自动重试', async ({ page }) => {
  test.setTimeout(60000)
  await registerUser(page, uniqueEmail('layout'))
  await page.waitForURL('**/zh/dashboard')
  const created = await page.request.post(`${apiBase}/api/resumes/`, {
    data: { title: 'Layout', content: { personal_info: { name: 'Test' } } },
  })
  expect(created.ok()).toBeTruthy()
  const { id } = await created.json()
  const resume = `${apiBase}/api/resumes/${id}`
  const layout = resume + '/layout'
  const key = 'resume_layout_' + id
  const release = Promise.withResolvers<void>()
  let writes = 0
  // 首次写入真实后端但延迟返回，第二次模拟失败，刷新后恢复真实请求。
  await page.route(layout, async route => {
    writes += 1
    if (writes === 2) return route.fulfill({ status: 503, json: {} })
    if (writes > 2) return route.continue()
    const response = await route.fetch()
    await release.promise
    await route.fulfill({ response })
  })
  await page.goto('/zh/resume/' + id + '/edit')
  await page.getByRole('button', { name: '简历设置' }).click()
  const first = page.waitForRequest(layout)
  await page.getByRole('button', { name: '正式黑白' }).click()
  await first
  await page.getByRole('button', { name: '现代' }).click()
  const failure = page.waitForResponse(r => r.url() === layout && r.status() === 503)
  release.resolve()
  await failure
  expect(await page.evaluate(k => JSON.parse(localStorage.getItem(k)!).templateStyle, key)).toBe('modern')
  expect(await page.evaluate(k => localStorage.getItem(k + '_dirty'), key)).toBe('1')
  const recovered = page.waitForResponse(r => r.url() === layout && r.ok())
  await page.reload()
  await recovered
  await expect.poll(() => page.evaluate(k => localStorage.getItem(k + '_dirty'), key)).toBe('0')
  const saved = await page.request.get(resume)
  expect((await saved.json()).layout_config.templateStyle).toBe('modern')
})

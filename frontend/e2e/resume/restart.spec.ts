// bash frontend/e2e/resume/run.sh --restart-api --retries=0
import { execFileSync } from 'node:child_process'
import { expect, test } from '@playwright/test'
import { api, bullet, cleanup, pending, post, snapshot } from './restartHarness'

test.skip(!process.env.RESUME_E2E_DIR || process.env.RESUME_RESTART_API !== '1', '需要隔离的重启测试入口')
test.setTimeout(90000)
test.afterEach(cleanup)

test('API 重启后恢复确认卡，重复确认和恢复只写入一次', async ({ page }, info) => {
  const { id, before, accept } = await pending(page)
  const [confirm, resume] = await Promise.all([
    post(page, '/confirm-tool'), post(page, '/resume-session'), accept.click(),
  ])
  expect(confirm.status()).toBe(200)
  expect(resume.status()).toBe(200)
  expect(await confirm.json()).toMatchObject({ resumable: true })
  expect(await resume.json()).toMatchObject({ applied: true })
  await expect(page.locator('.preview-panel')).toContainText(bullet)
  const after = snapshot(id)
  expect(after).toMatchObject({ id: before.id, status: 'completed', revision: before.revision + 1, highlights: [{ text: bullet }] })
  expect(after.events.map(([seq]) => seq)).toEqual(after.events.map((_, i) => i + 1))
  expect(after.events.slice(before.events.length).map(([, type]) => type)).toEqual([
    'tool_call_confirmed', 'tool_call_finished', 'checkpoint_saved', 'session_completed',
  ])
  const duplicate = await page.request.post(confirm.url(), { data: confirm.request().postDataJSON() })
  expect(duplicate.status()).toBe(200)
  expect(await duplicate.json()).toMatchObject({ duplicate: true })
  const retry = await page.request.post(resume.url(), { data: resume.request().postDataJSON() })
  expect(retry.status()).toBe(409)
  await page.reload()
  await expect(page.locator('.preview-panel')).toContainText(bullet)
  await expect(accept).toHaveCount(0)
  expect(snapshot(id)).toEqual(after)
  const download = page.waitForEvent('download')
  await page.getByRole('button', { name: 'Export PDF', exact: true }).click()
  const path = info.outputPath('result.pdf')
  await (await download).saveAs(path)
  const pdf = execFileSync('python', ['e2e/resume/fixture.py', 'pdf', path], { encoding: 'utf8' })
  expect(pdf.replace(/\s/g, '').split(bullet.replace(/\s/g, ''))).toHaveLength(2)
})

test('API 重启后旧确认卡不能覆盖已保存的新版本', async ({ page }) => {
  const { id, before, accept } = await pending(page)
  const title = 'Manual revision'
  const saved = await page.request.put(api + '/api/resumes/' + id, {
    data: { title, revision: before.revision },
  })
  expect(saved.status()).toBe(200)
  const [confirm] = await Promise.all([post(page, '/confirm-tool'), accept.click()])
  expect(confirm.status()).toBe(409)
  expect(snapshot(id)).toEqual({ ...before, title, revision: before.revision + 1 })
})

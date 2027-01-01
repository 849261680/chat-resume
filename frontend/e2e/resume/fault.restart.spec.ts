// bash frontend/e2e/resume/run.sh --fault-api --retries=0
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { existsSync } from 'node:fs'
import { expect, test } from '@playwright/test'
import { api, bullet, cleanup, pending, post, snapshot, start } from './restartHarness'

const dir = process.env.RESUME_E2E_DIR
const chat = api + '/api/ai/chat/'
const workers = [api, 'http://127.0.0.1:18081']
test.skip(!dir || process.env.RESUME_FAULT_API !== '1', '需要隔离 PostgreSQL')
test.setTimeout(90000)
test.afterEach(cleanup)

test('两个独立 API 同时确认时只有一次生效', async ({ page }) => {
  const { id, before } = await pending(page)
  await start('secondary')
  const state = await (await page.request.get(chat + 'pending-confirmation?resume_id=' + id)).json()
  expect(state.session_id).toBe(before.id)
  const data = { session_id: before.id, call_id: state.pending_action.call_id, confirmed: true }
  const barrier = spawn('python', ['e2e/resume/fault.py', 'barrier'])
  const done = once(barrier, 'exit')
  const first = await Promise.race([once(barrier.stdout, 'data'), done])
  expect(String(first[0]).trim()).toBe('ready')
  const responses = await Promise.all(workers.map(base =>
    page.request.post(base + '/api/ai/chat/confirm-tool', { data })))
  expect((await done)[0], '两个请求均须到达数据库屏障').toBe(0)
  expect.soft(responses.map(r => r.status())).toEqual([200, 200])
  const bodies = await Promise.all(responses.map(r => r.json()))
  expect.soft(bodies).toEqual(expect.arrayContaining([
    expect.objectContaining({ ok: false, resumable: true }),
    expect.objectContaining({ ok: true, duplicate: true }),
  ]))
  const resume = { data: { session_id: before.id } }
  const repeats = await Promise.all(Array.from({ length: 16 }, (_, i) =>
    page.request.post(workers[i % 2] + '/api/ai/chat/confirm-tool', { data })))
  for (const repeat of repeats) {
    expect(repeat.status()).toBe(200)
    expect(await repeat.json()).toMatchObject({ duplicate: true })
  }
  const attempts = await Promise.all(workers.map(base =>
    page.request.post(base + '/api/ai/chat/resume-session', resume)))
  expect(attempts.map(r => r.status()).sort()).toEqual([200, 409])
  const result = attempts.find(r => r.ok())!
  expect(result.status()).toBe(200)
  expect((await result.json()).applied).toBe(true)
  const saved = snapshot(id)
  expect(saved).toMatchObject({
    status: 'completed', revision: before.revision + 1, highlights: [{ text: bullet }],
  })
  expect(saved.events.map(([n]) => n)).toEqual(saved.events.map((_, i) => i + 1))
  expect(saved.events.slice(before.events.length).map(([, type]) => type)).toEqual([
    'tool_call_confirmed', 'tool_call_finished', 'checkpoint_saved', 'session_completed',
  ])
  expect((await page.request.post(chat + 'resume-session', resume)).status()).toBe(409)
  await page.reload()
  await expect(page.locator('.preview-panel')).toContainText(bullet)
  expect(snapshot(id)).toEqual(saved)
})

test('恢复工具超时后刷新仍可看到失败且没有写入', async ({ page }) => {
  const { id, before, accept } = await pending(page, 'timeout')
  const [confirm, resume] = await Promise.all([
    post(page, '/confirm-tool'), post(page, '/resume-session'), accept.click(),
  ])
  expect((await confirm.json()).resumable).toBe(true)
  expect(existsSync(dir + '/timeout-hit')).toBe(true)
  expect(resume.status()).toBe(504)
  const failure = (await resume.json()).detail
  expect(failure).toMatchObject({ code: 'recovery_timeout', message: expect.stringMatching(/timed out/) })
  await expect(page.getByText(failure.message).first()).toBeVisible()
  await expect(accept).toHaveCount(0)
  const replay = await page.request.get(chat + 'stream-events', {
    params: { resume_id: id, cursor: before.id + ':' + before.events.length },
  })
  expect(await replay.json()).toEqual([expect.objectContaining({ done: true, error: failure.message })])
  const restored = await page.request.get(chat + 'pending-confirmation?resume_id=' + id)
  expect(await restored.json()).toMatchObject({ status: 'failed', failure, pending_action: null })
  const saved = snapshot(id)
  expect(saved.revision).toBe(before.revision)
  expect(saved.highlights).toEqual([])
  expect.soft(saved.status).toBe('failed')
  const events = saved.events.slice(before.events.length).map(([, type]) => type)
  expect(events).toEqual(['tool_call_confirmed', 'tool_call_failed', 'session_failed', 'stream_event'])
  await page.reload()
  await expect(page.getByPlaceholder('Type a message...')).toBeEnabled()
  await expect(page.locator('.preview-panel')).not.toContainText(bullet)
  await expect(page.getByText('First role optimization complete')).toHaveCount(0)
  await expect(page.getByText(failure.message).first()).toBeVisible()
  await expect(accept).toHaveCount(0)
  const duplicate = await page.request.post(confirm.url(), { data: confirm.request().postDataJSON() })
  expect(await duplicate.json()).toMatchObject({ duplicate: true })
  const retry = await page.request.post(resume.url(), { data: resume.request().postDataJSON() })
  expect(retry.status()).toBe(409)
  expect(snapshot(id)).toEqual(saved)
  await page.getByPlaceholder('Type a message...').fill('Continue the analysis')
  await page.getByRole('button', { name: 'Send message' }).click()
  await expect(page.getByTestId('resume-chat-messages')).toContainText('OrbitKit', { timeout: 15000 })
  await page.reload()
  await expect(page.getByTestId('resume-chat-messages')).toContainText('OrbitKit')
  await expect(page.getByText(failure.message)).toHaveCount(0)
  await expect(accept).toHaveCount(0)
  const latest = await page.request.get(api + '/api/resumes/' + id)
  expect((await latest.json()).revision).toBe(before.revision)
})

test('重启后拒绝，重放相反的确认也不能写入', async ({ page }) => {
  const { id, before, accept } = await pending(page)
  const [confirm, resume] = await Promise.all([
    post(page, '/confirm-tool'), post(page, '/resume-session'),
    page.getByRole('button', { name: 'Reject', exact: true }).click(),
  ])
  expect((await resume.json()).applied).toBe(false)
  const data = { ...confirm.request().postDataJSON(), confirmed: true }
  expect(await (await page.request.post(confirm.url(), { data })).json()).toMatchObject({ duplicate: true })
  expect((await page.request.post(resume.url(), { data: resume.request().postDataJSON() })).status()).toBe(409)
  await page.reload()
  await expect(page.getByPlaceholder('Type a message...')).toBeEnabled()
  await expect(accept).toHaveCount(0)
  const saved = snapshot(id)
  expect(saved).toMatchObject({ status: 'completed', revision: before.revision, highlights: [] })
  expect(saved.events.slice(before.events.length).map(([, type]) => type)).toEqual([
    'tool_call_rejected', 'session_completed',
  ])
})

test('已记录确认后其他窗口先保存，恢复不能覆盖新版', async ({ page }) => {
  const { id, before } = await pending(page)
  const state = await (await page.request.get(chat + 'pending-confirmation?resume_id=' + id)).json()
  const data = { session_id: before.id, call_id: state.pending_action.call_id, confirmed: true }
  const decision = await page.request.post(chat + 'confirm-tool', { data })
  expect((await decision.json()).resumable).toBe(true)
  const title = 'Concurrent edit'
  const saved = await page.request.put(api + '/api/resumes/' + id, { data: { title, revision: before.revision } })
  expect(saved.status()).toBe(200)
  const resume = await page.request.post(chat + 'resume-session', { data: { session_id: before.id } })
  expect(resume.status()).toBe(409)
  const result = snapshot(id)
  expect(result).toMatchObject({ title, revision: before.revision + 1, highlights: [] })
  expect(result.events.slice(before.events.length).map(([, type]) => type)).toEqual(['tool_call_confirmed'])
})

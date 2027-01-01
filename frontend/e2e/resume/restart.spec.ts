// bash frontend/e2e/resume/run.sh --restart-api --retries=0
import { execFileSync, spawn, type ChildProcess } from 'node:child_process'
import { once } from 'node:events'
import { expect, test, type Page } from '@playwright/test'
import { registerUser, uniqueEmail } from '../helpers'

const dir = process.env.RESUME_E2E_DIR
const api = 'http://127.0.0.1:18080'
const bullet = 'Built Python APIs at Example Labs.'
test.skip(!dir || process.env.RESUME_RESTART_API !== '1', '需要隔离的重启测试入口')
test.setTimeout(90000)

// 仅操作当前测试启动的 API，保留数据库和注册会话。
let server: ChildProcess | undefined
async function start() {
  server = spawn('python', ['../frontend/e2e/resume/fixture.py', 'serve'], {
    cwd: '../backend', env: { ...process.env, PYTHONPATH: '.' }, stdio: 'ignore',
  })
  await expect.poll(async () => {
    const ready = await fetch(api + '/health').then(r => r.ok, () => false)
    return ready && server?.exitCode === null
  }, { timeout: 20000 }).toBe(true)
}

// 模拟进程突然退出，不允许优雅关闭时写回内存状态。
async function crash() {
  if (!server || server.exitCode !== null || server.signalCode !== null) return
  const exited = once(server, 'exit')
  server.kill('SIGKILL')
  await exited
}

test.afterEach(crash)

// 从独立只读连接检查同一个会话和简历。
function snapshot(id: string): {
  id: string, status: string, events: [number, string][], title: string, revision: number, highlights: unknown[]
} {
  return JSON.parse(execFileSync('python', ['e2e/resume/restart.py', id], { encoding: 'utf8' }))
}

// 通过真实上传和首轮 JD 分析进入等待确认状态。
async function pending(page: Page) {
  await start()
  await page.context().route('**/*', route => [api, process.env.BASE_URL].includes(new URL(route.request().url()).origin)
    ? route.continue() : route.abort())
  await registerUser(page, uniqueEmail('restart'))
  const chooser = page.waitForEvent('filechooser')
  await page.getByRole('button', { name: '上传简历', exact: true }).click()
  await (await chooser).setFiles(dir + '/sample.pdf')
  await page.waitForURL(/\/resume\/\d+\/edit/, { timeout: 20000 })
  const id = page.url().match(/resume\/(\d+)/)![1]
  await page.goto('/en/resume/' + id + '/edit?firstRun=1')
  await page.getByPlaceholder('Paste the job description (JD)...').fill('Built Python APIs. QA continuation success')
  await page.getByRole('button', { name: 'Start analysis' }).click()
  const accept = page.getByRole('button', { name: 'Accept change' })
  await expect(accept).toBeEnabled({ timeout: 20000 })
  const before = snapshot(id)
  expect(before.events.filter(([, type]) => type === 'tool_call_previewed')).toHaveLength(1)
  expect(before).toMatchObject({ status: 'waiting_confirmation', highlights: [] })
  await crash()
  expect(snapshot(id)).toEqual(before)
  await start()
  await page.reload()
  await expect(accept).toBeEnabled()
  return { id, before, accept }
}

// 只等待用户提交的 POST，忽略可能的 CORS 预检。
function post(page: Page, path: string) {
  return page.waitForResponse(r => r.url().endsWith(path) && r.request().method() === 'POST')
}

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

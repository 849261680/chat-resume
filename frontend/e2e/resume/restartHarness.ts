// bash frontend/e2e/resume/run.sh --restart-api --retries=0
import { execFileSync, spawn, type ChildProcess } from 'node:child_process'
import { once } from 'node:events'
import { expect, type Page } from '@playwright/test'
import { registerUser, uniqueEmail } from '../helpers'

const dir = process.env.RESUME_E2E_DIR
export const api = 'http://127.0.0.1:18080'
export const bullet = 'Built Python APIs at Example Labs.'


// 仅操作当前测试启动的 API，保留数据库和注册会话。
const servers = new Set<ChildProcess>()
export async function start(mode = 'normal') {
  const endpoint = mode === 'secondary' ? 'http://127.0.0.1:18081' : api
  const args = mode === 'normal' ? ['fixture.py', 'serve'] : ['fault.py', mode]
  const server = spawn('python', ['../frontend/e2e/resume/' + args[0], args[1]], {
    cwd: '../backend', env: { ...process.env, PYTHONPATH: '.' }, stdio: 'ignore',
  })
  servers.add(server)
  await expect.poll(async () => {
    const ready = await fetch(endpoint + '/health').then(r => r.ok, () => false)
    return ready && server.exitCode === null
  }, { timeout: 20000 }).toBe(true)
}

// 模拟进程突然退出，不允许优雅关闭时写回内存状态。
async function crash(server: ChildProcess) {
  servers.delete(server)
  if (server.exitCode !== null || server.signalCode !== null) return
  const exited = once(server, 'exit')
  server.kill('SIGKILL')
  await exited
}

// Stop every API owned by this test, including the second writer.
export async function cleanup() {
  await Promise.all([...servers].map(crash))
}

// 从独立只读连接检查同一个会话和简历。
export function snapshot(id: string): {
  id: string, status: string, events: [number, string][], title: string, revision: number, highlights: unknown[]
} {
  return JSON.parse(execFileSync('python', ['e2e/resume/restart.py', id], { encoding: 'utf8' }))
}

// 通过真实上传和首轮 JD 分析进入等待确认状态。
export async function pending(page: Page, mode = 'normal') {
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
  await cleanup()
  expect(snapshot(id)).toEqual(before)
  await start(mode)
  await page.reload()
  await expect(accept).toBeEnabled()
  return { id, before, accept }
}

// 只等待用户提交的 POST，忽略可能的 CORS 预检。
export function post(page: Page, path: string) {
  return page.waitForResponse(r => r.url().endsWith(path) && r.request().method() === 'POST')
}

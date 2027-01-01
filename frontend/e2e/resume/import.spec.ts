// 贯穿上传、自动保存、重载和真实 PDF 下载的回归。
import { writeFileSync } from 'node:fs'
import { execFileSync } from 'node:child_process'
import { test, expect, type Page } from '@playwright/test'
import { registerUser, uniqueEmail } from '../helpers'
import sample from './sample.json'

const dir = process.env.RESUME_E2E_DIR
test.skip(!dir, '请用 bash e2e/resume/run.sh 启动隔离服务')

// 从独立连接读取 SQLite，或从下载文件中提取文字。
function inspect(mode: 'read' | 'pdf' | 'usage' | 'quota', path: string) {
  return execFileSync('python', ['e2e/resume/fixture.py', mode, path], { encoding: 'utf8' })
}

const [source] = sample.open_source
const [project] = sample.projects
const fields = [
  sample.personal_info.email, sample.education[0].school, sample.education[0].major,
  source.name, source.role, source.duration, ...source.achievements,
  sample.work_experience[0].company, sample.work_experience[0].position,
  project.name, project.description, ...sample.skills[0].items,
]

// 数组长度与顺序必须一致，防止开源经历被合并到普通项目或丢失贡献。
function checkRecord(id: string, name: string) {
  expect(JSON.parse(inspect('read', id))).toMatchObject({
    parsing_method: 'ai',
    personal_info: { ...sample.personal_info, name },
    education: sample.education,
    work_experience: sample.work_experience,
    skills: sample.skills,
    projects: [{ name: project.name, overview: project.description }],
    open_source: [{
      name: source.name, role: source.role, duration: source.duration,
      highlights: source.achievements.map(text => ({ text })),
    }],
  })
}

// 仅检查实际可见的预览，排除用于计算分页的隐藏副本。
async function checkPreview(page: Page, name: string) {
  const preview = page.locator('.preview-panel')
  for (const text of [name, ...fields]) {
    await expect(preview.getByText(text).filter({ visible: true }).first(), text).toBeVisible()
  }
}

// 限定浏览器请求到隔离服务，避免旧构建误连日常开发库。
async function upload(page: Page, filename: string) {
  await page.route('**/*', route => {
    const { origin } = new URL(route.request().url())
    return [process.env.BASE_URL, 'http://127.0.0.1:18080'].includes(origin)
      ? route.continue() : route.abort()
  })
  await registerUser(page, uniqueEmail('import'))
  const chooser = page.waitForEvent('filechooser')
  await page.getByRole('button', { name: '上传简历', exact: true }).click()
  await (await chooser).setFiles(dir + '/' + filename)
  await page.waitForURL(/\/resume\/\d+\/edit/, { timeout: 20000 })
  return page.url().match(/resume\/(\d+)/)![1]
}

test('中文 TXT 只有普通项目时不生成开源经历', async ({ page }) => {
  const id = await upload(page, 'plain.txt')
  const record = JSON.parse(inspect('read', id))
  expect(record).toMatchObject({
    parsing_method: 'ai',
    personal_info: { name: '林小禾', email: 'lin@example.org' },
    projects: [{ name: '月桥报表', overview: '自动生成运营报表' }],
  })
  expect(record.open_source ?? []).toEqual([])
  await page.getByText('先跳过').click()
  const preview = page.locator('.preview-panel')
  await expect(preview.getByRole('heading', { name: '月桥报表' })).toBeVisible()
  await expect(preview.getByRole('heading', { name: '开源经历' })).toHaveCount(0)
})

test('上传 PDF 后开源贡献与普通项目在编辑、保存及导出后仍独立完整', async ({ page }, info) => {
  test.setTimeout(60000)
  const id = await upload(page, 'sample.pdf')
  checkRecord(id, sample.personal_info.name)
  await page.getByText('先跳过').click()
  await checkPreview(page, sample.personal_info.name)
  await page.getByRole('button', { name: '个人', exact: true }).click()
  const saved = page.waitForResponse(r => r.request().method() === 'PUT'
    && r.url().endsWith('/resumes/' + id) && r.ok())
  await page.getByPlaceholder('请输入您的姓名').fill('Taylor Example')
  await saved
  checkRecord(id, 'Taylor Example')
  await page.goto('/zh/resume/' + id + '/edit')
  await checkPreview(page, 'Taylor Example')
  const download = page.waitForEvent('download', { timeout: 30000 })
  await page.getByRole('button', { name: '导出 PDF' }).click()
  const path = info.outputPath('result.pdf')
  await (await download).saveAs(path)
  const pdf = inspect('pdf', path).replace(/\s/g, '')
  for (const text of ['Taylor Example', ...fields]) {
    expect(pdf, text).toContain(text.replace(/\s/g, ''))
  }
  expect(pdf).not.toContain('AlexExample')
  for (const [route, name] of [['/en/resume/' + id + '/edit', 'Export PDF'], ['/en/resumes', 'Export']]) {
    await page.goto(route)
    const file = page.waitForEvent('download', { timeout: 30000 })
    await page.getByRole('button', { name, exact: true }).first().click()
    await (await file).saveAs(path)
    const english = inspect('pdf', path).replace(/\s/g, '').toLowerCase()
    expect(english).toContain('taylorexample')
    expect(english).toContain('opensource')
    expect(english).not.toContain('summary')
    expect(english).not.toMatch(/[一-龥]/)
  }

  // 穿过真实的 Agent SDK，检查解析和对话分别记账且无重复。
  const chat = await page.request.post('http://127.0.0.1:18080/api/ai/chat/stream', {
    data: { resume_id: Number(id), message: 'What is the name of my open source project?' },
  })
  expect(chat.ok()).toBeTruthy()
  expect(await chat.text()).toContain('OrbitKit')
  expect(JSON.parse(inspect('usage', id))).toEqual([
    ['resume_parse', 'success', 20, 0.00026],
    ['resume_agent', 'success', 20, 0.00026],
  ])
})

test('English onboarding consumes one analysis across two reloads', async ({ page }) => {
  test.setTimeout(90000)
  const id = await upload(page, 'sample.pdf')
  await page.goto('/en/resume/' + id + '/edit?firstRun=1')
  await page.getByPlaceholder('Target role (optional)').fill('Backend Engineer')
  await page.getByPlaceholder('Paste the job description (JD)...').fill('Develop APIs in Python.')
  const analysis = page.waitForResponse(r => r.url().endsWith('/api/ai/chat/stream') && r.request().method() === 'POST')
  await page.getByRole('button', { name: 'Start analysis' }).click()
  const response = await analysis
  expect(response.request().postDataJSON().locale).toBe('en')
  const summary = 'Review my fit for this role and suggest one resume edit.'
  expect(response.request().postDataJSON().message).toBe(summary)
  await expect(page.getByText(summary, { exact: true }).first()).toBeVisible()
  await response.finished()
  expect(page.url()).not.toContain('firstRun')
  await expect.poll(() => JSON.parse(inspect('usage', id)).length).toBe(2)
  for (let count = 0; count < 2; count++) {
    await page.reload()
    await expect(page.getByRole('button', { name: 'Export PDF' })).toBeVisible()
  }
  expect(JSON.parse(inspect('usage', id))).toHaveLength(2)
  await page.goto('/en/resumes')
  await expect(page.getByText('Analyzed', { exact: true }).filter({ visible: true }).first()).toBeVisible()
  expect(JSON.parse(inspect('read', id)).job_application.target_title).toBe('Backend Engineer')
})

// 验证英文后续对话从工具预览到落库无需刷新，也不重复扣消息额度。
async function reviewEdit(page: Page, reopen: boolean) {
  test.setTimeout(60000)
  const id = await upload(page, 'sample.pdf')
  await page.goto('/en/resume/' + id + '/edit')
  const input = page.getByPlaceholder('Type a message...')
  await input.fill('QA work edit')
  await page.getByRole('button', { name: 'Send message' }).click()
  await expect(page.getByText('What did you build?').first()).toBeVisible({ timeout: 15000 })
  await expect(page.getByRole('button', { name: /Built Go APIs/ })).toBeVisible()
  const synced = page.waitForResponse(r => r.url().includes('/api/ai/chat/stream-events?') && r.ok())
  const stream = page.waitForRequest(r => r.url().endsWith('/api/ai/chat/stream') && r.method() === 'POST')
  await page.getByRole('button', { name: /Built Python APIs/ }).click()
  expect((await stream).postDataJSON().locale).toBe('en')
  const accept = page.getByRole('button', { name: 'Accept change' })
  await expect(accept).toBeEnabled({ timeout: 15000 })
  await synced
  await expect(page.getByText('Add bullet', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('Clarify the role.').first()).toBeVisible()
  const bullet = 'Built Python APIs at Example Labs.'
  expect(inspect('read', id)).not.toContain(bullet)
  const review = reopen ? await page.context().newPage() : page
  if (reopen) await review.goto(page.url())
  const confirm = review.getByRole('button', { name: 'Accept change' })
  await confirm.click()
  await expect(confirm).toHaveCount(0, { timeout: 15000 })
  await expect(review.getByPlaceholder('Type a message...')).toBeEnabled({ timeout: 15000 })
  await expect(review.locator('.preview-panel')).toContainText(bullet)
  const work = JSON.parse(inspect('read', id)).work_experience[0]
  expect(work.highlights).toEqual([expect.objectContaining({ text: bullet })])
  expect(Number(inspect('quota', id))).toBe(2)
}

test('English edit is reviewed and saved in one tab', async ({ page }) => reviewEdit(page, false))
test('English edit can be accepted from a restored tab', async ({ page }) => reviewEdit(page, true))

test('双窗口冲突后保留草稿，加载最新版并重新保存', async ({ page, context }) => {
  test.setTimeout(90000)
  const id = await upload(page, 'sample.pdf')
  await page.getByText('先跳过').click()
  const second = await context.newPage()
  await second.goto('/zh/resume/' + id + '/edit')
  for (const tab of [page, second]) {
    await tab.getByRole('button', { name: '个人', exact: true }).click()
    await expect(tab.getByPlaceholder('请输入您的姓名')).toHaveValue(sample.personal_info.name)
  }

  // 从真实编辑入口触发防抖保存，按响应核对数据库。
  const edit = async (tab: Page, name: string, status: number) => {
    const response = tab.waitForResponse(r => r.request().method() === 'PUT'
      && r.url().endsWith('/resumes/' + id))
    await tab.getByPlaceholder('请输入您的姓名').fill(name)
    expect((await response).status()).toBe(status)
  }
  await edit(page, 'First writer', 200)
  await edit(second, 'Local draft', 409)
  checkRecord(id, 'First writer')
  const input = second.getByPlaceholder('请输入您的姓名')
  await expect(input).toHaveValue('Local draft')
  await input.fill('Edited after conflict')
  await second.getByRole('button', { name: '保留草稿并加载最新版' }).click()
  await expect(input).toHaveValue('First writer')
  await expect(second.getByRole('textbox', { name: /本页草稿备份/ })).toHaveValue(/Edited after conflict/)
  await edit(second, 'Merged name', 200)
  checkRecord(id, 'Merged name')
  await second.reload()
  await checkPreview(second, 'Merged name')
})

// 在编辑页打开个人信息，保留自动保存防抖窗口给后续操作。
async function openPersonalInfo(page: Page) {
  const id = await upload(page, 'sample.pdf')
  await page.getByText('先跳过').click()
  await page.getByRole('button', { name: '个人', exact: true }).click()
  return id
}

test('改名后立即返回仪表板会先保存最新正文', async ({ page }) => {
  const id = await openPersonalInfo(page)
  await page.getByPlaceholder('请输入您的姓名').fill('Taylor Example')
  await page.getByTitle('返回仪表板').click()
  await page.waitForURL('**/dashboard')
  checkRecord(id, 'Taylor Example')
})

test('慢保存时立即导出 PDF 会等待最新正文写入', async ({ page }, info) => {
  test.setTimeout(60000)
  const id = await openPersonalInfo(page)
  const path = '/api/resumes/' + id
  const events: string[] = []
  // 暂停写入直到点击导出，记录保存响应和导出请求的真实顺序。
  let release!: () => void
  const gate = new Promise<void>(resolve => { release = resolve })
  await page.route('**' + path, async route => {
    if (route.request().method() === 'PUT') await gate
    await route.fallback()
  })
  page.on('response', r => {
    if (r.request().method() === 'PUT' && r.url().endsWith(path) && r.ok()) events.push('saved')
  })
  page.on('request', r => {
    if (r.method() === 'POST' && r.url().endsWith(path + '/export')) events.push('export')
  })
  const download = page.waitForEvent('download', { timeout: 30000 })
  await page.getByPlaceholder('请输入您的姓名').fill('Taylor Example')
  await page.getByRole('button', { name: '导出 PDF' }).click()
  release()
  const file = info.outputPath('latest.pdf')
  await (await download).saveAs(file)
  expect(events).toEqual(['saved', 'export'])
  const pdf = inspect('pdf', file).replace(/\s/g, '')
  expect(pdf).toContain('TaylorExample')
  expect(pdf).not.toContain('AlexExample')
})

test('保存失败时阻止返回和导出并允许重试', async ({ page }, info) => {
  test.setTimeout(60000)
  const id = await openPersonalInfo(page)
  const editor = page.url()
  const path = '/api/resumes/' + id
  const input = page.getByPlaceholder('请输入您的姓名')
  const exportPDF = page.getByRole('button', { name: '导出 PDF' })
  let offline = true
  let exports = 0
  // 只中断正文写入，确保导出和导航确实由编辑器阻止。
  await page.route('**' + path, route => {
    if (offline && route.request().method() === 'PUT') return route.abort('failed')
    return route.fallback()
  })
  page.on('request', r => {
    if (r.method() === 'POST' && r.url().endsWith(path + '/export')) exports++
  })
  await input.fill('Recovered Example')
  for (const action of [page.getByTitle('返回仪表板'), exportPDF]) {
    const failed = page.waitForEvent('requestfailed', r => r.method() === 'PUT' && r.url().endsWith(path))
    await action.click()
    await failed
    await expect(page.getByRole('alert').filter({ hasText: '自动保存失败' })).toBeVisible()
    await expect(page).toHaveURL(editor)
    await expect(input).toHaveValue('Recovered Example')
  }
  checkRecord(id, sample.personal_info.name)
  expect(exports).toBe(0)
  offline = false
  const recovered = page.waitForResponse(r => r.request().method() === 'PUT' && r.url().endsWith(path) && r.ok())
  await page.getByRole('button', { name: '重新保存' }).click()
  await recovered
  await expect(page.getByText(/自动保存失败/)).toHaveCount(0)
  const download = page.waitForEvent('download', { timeout: 30000 })
  await exportPDF.click()
  const file = info.outputPath('recovered.pdf')
  await (await download).saveAs(file)
  expect(exports).toBe(1)
  checkRecord(id, 'Recovered Example')
  expect(inspect('pdf', file).replace(/\s/g, '')).toContain('RecoveredExample')
})

test('保存请求在途时继续输入会基于成功返回的版本接续保存', async ({ page }) => {
  test.setTimeout(90000)
  const id = await openPersonalInfo(page)
  const input = page.getByPlaceholder('请输入您的姓名')
  const path = '**/api/resumes/' + id
  const revisions: number[] = []
  // 首次 PUT 已提交但暂缓把响应送回编辑器，确保新输入与响应重叠。
  await page.route(path, async route => {
    if (route.request().method() !== 'PUT') return route.fallback()
    revisions.push(route.request().postDataJSON().revision)
    const response = await route.fetch()
    if (revisions.length === 1) await input.fill('Latest draft')
    await route.fulfill({ response })
  })
  const saved = page.waitForResponse(r => r.request().method() === 'PUT'
    && r.url().endsWith('/resumes/' + id) && revisions.length === 2)
  await input.fill('Draft in flight')
  expect((await saved).status()).toBe(200)
  expect(revisions).toEqual([1, 2])
  await expect(input).toHaveValue('Latest draft')
  checkRecord(id, 'Latest draft')
})

// 首轮确认后延迟续写，使已落库和整轮终止两个状态可分别观察。
async function startContinuation(page: Page, mode: string) {
  test.setTimeout(90000)
  const id = await upload(page, 'sample.pdf')
  await page.goto('/en/resume/' + id + '/edit?firstRun=1')
  await page.getByPlaceholder('Paste the job description (JD)...').fill('Built Python APIs. QA continuation ' + mode)
  await page.getByRole('button', { name: 'Start analysis' }).click()
  const accept = page.getByRole('button', { name: 'Accept change' })
  await expect(accept).toBeEnabled({ timeout: 20000 })
  if (mode === 'restore interrupt') await page.reload()
  await accept.click({ timeout: 20000 })
  await expect(page.locator('.preview-panel')).toContainText('Built Python APIs at Example Labs.')
  return id
}

test('首轮确认后续写失败不会同时显示完成', async ({ page }) => {
  const id = await startContinuation(page, 'interrupt')
  await expect(page.getByPlaceholder('Type a message...')).toBeEnabled({ timeout: 15000 })
  await expect(page.getByText(/Your edit was saved/).first()).toBeVisible()
  await expect(page.getByText('First role optimization complete')).toHaveCount(0)
  expect(JSON.parse(inspect('read', id)).work_experience[0].highlights).toHaveLength(1)
})

test('首轮确认后丢失终帧时回放失败，刷新后可以继续且不重复保存', async ({ page }) => {
  const requests: string[] = []
  page.on('request', request => {
    const path = new URL(request.url()).pathname
    if (path.endsWith('/confirm-tool')) requests.push('accept')
    if (path.endsWith('/chat/stream') && request.method() === 'POST') {
      requests.push('start')
    }
  })
  // 既有静默补读也用同一 GET，核对实际错误终帧和所有写请求。
  const replay = page.waitForResponse(async r => r.url().includes('/stream-events?') && r.ok()
    && (await r.json()).some((event: { error?: string }) => event.error), { timeout: 45000 })
  const id = await startContinuation(page, 'interrupt drop terminal')
  const notice = page.getByText(/Your edit was saved/)
  await expect(notice).toBeVisible({ timeout: 15000 })
  expect((await replay).request().method()).toBe('GET')
  expect(requests).toEqual(['start', 'accept'])
  const url = 'http://127.0.0.1:18080/api/resumes/' + id
  const saved = await (await page.request.get(url)).json()
  await page.reload()
  await expect(notice).toBeVisible()
  await expect(page.getByRole('button', { name: 'Accept change' })).toHaveCount(0)
  await page.getByPlaceholder('Type a message...').fill('Continue the analysis')
  await page.getByRole('button', { name: 'Send message' }).click()
  await expect(page.getByTestId('resume-chat-messages')).toContainText('OrbitKit', { timeout: 15000 })
  await expect(notice).toHaveCount(0)
  await expect(page.getByText('First role optimization complete')).toHaveCount(0)
  expect(requests).toEqual(['start', 'accept', 'start'])
  expect((await (await page.request.get(url)).json()).revision).toBe(saved.revision)
})

test('首轮确认卡刷新后从只读事件中恢复续写失败', async ({ page }) => {
  await startContinuation(page, 'restore interrupt')
  await expect(page.getByText(/Your edit was saved/)).toBeVisible({ timeout: 15000 })
  await expect(page.getByPlaceholder('Type a message...')).toBeEnabled()
  await expect(page.getByText('First role optimization complete')).toHaveCount(0)
})

test('首轮确认成功后等到完整回复才显示完成', async ({ page }) => {
  await startContinuation(page, 'success')
  const success = page.getByText('First role optimization complete')
  await expect(success).toHaveCount(0)
  await expect(success).toBeVisible({ timeout: 15000 })
  await expect(page.getByTestId('resume-chat-messages')).toContainText('OrbitKit')
  await expect(page.getByText(/Your edit was saved/)).toHaveCount(0)
})

test('首轮确认后主动停止不显示成功或失败', async ({ page }) => {
  const id = await startContinuation(page, 'stop early')
  await page.getByRole('button', { name: 'Stop agent' }).click()
  await expect(page.getByPlaceholder('Type a message...')).toBeEnabled()
  await expect(page.getByText('First role optimization complete')).toHaveCount(0)
  await expect(page.getByText(/Your edit was saved/)).toHaveCount(0)
  expect(JSON.parse(inspect('read', id)).work_experience[0].highlights).toHaveLength(1)
})

test('旧接口不返回版本时保留未提交草稿，读取新版后才能恢复保存', async ({ page }) => {
  test.setTimeout(90000)
  const id = await upload(page, 'sample.pdf')
  await page.getByText('先跳过').click()
  const path = '**/api/resumes/' + id
  let writes = 0
  await page.route(path, async route => {
    if (route.request().method() === 'GET') {
      const response = await route.fetch()
      const json = await response.json()
      delete json.revision
      return route.fulfill({ response, json })
    }
    if (route.request().method() === 'PUT') writes++
    return route.fallback()
  })
  await page.reload()
  await page.getByRole('button', { name: '个人', exact: true }).click()
  const input = page.getByPlaceholder('请输入您的姓名')
  await input.fill('Local only')
  const recover = page.getByRole('button', { name: '保留草稿并加载最新版' })
  await expect(recover).toBeVisible()
  expect(writes).toBe(0)
  await page.unroute(path)
  await recover.click()
  await expect(input).toHaveValue(sample.personal_info.name)
  await expect(page.getByRole('textbox', { name: /本页草稿备份/ })).toHaveValue(/Local only/)
  const saved = page.waitForResponse(r => r.request().method() === 'PUT'
    && r.url().endsWith('/resumes/' + id))
  await input.fill('Recovered')
  expect((await saved).status()).toBe(200)
  checkRecord(id, 'Recovered')
})

test('中文界面刷新后拒绝英文修改并用短回复继续', async ({ page }) => {
  test.setTimeout(60000)
  const id = await upload(page, 'sample.pdf')
  await page.getByText('先跳过').click()
  const input = page.getByPlaceholder('输入消息...')
  const send = page.getByRole('button', { name: '发送消息' })
  await input.fill('Please add this bullet: Built Python APIs at Example Labs.')
  await send.click()
  const reject = page.getByRole('button', { name: '拒绝', exact: true })
  await expect(reject).toBeEnabled({ timeout: 15000 })
  await page.reload()
  await reject.click()
  await expect(page.getByText(/This change was rejected/).first()).toBeVisible({ timeout: 15000 })
  await expect(page.getByText(/The original is intact/).first()).toBeVisible()
  expect(inspect('read', id)).not.toContain('Built Python APIs')
  await input.fill('OK')
  await send.click()
  await expect(page.getByText('Still in English.', { exact: true }).first()).toBeVisible()
  expect(Number(inspect('quota', id))).toBe(2)
})

// 默认只读面试入口使用真实登录和空库，失效链接不能显示历史内容或触发写入。
test('面试历史从失效链接返回空列表', async ({ page }) => {
  test.setTimeout(90000)
  const writes: string[] = []
  page.on('request', request => {
    if (new URL(request.url()).pathname.startsWith('/api/interviews') &&
        !['GET', 'OPTIONS'].includes(request.method())) writes.push(request.method())
  })
  await registerUser(page, uniqueEmail('archive'))
  await expect(page.getByRole('button', { name: '上传简历', exact: true })).toBeVisible({ timeout: 25000 })
  await page.goto('/zh/interviews')
  await expect(page.getByText('暂无记录')).toBeVisible()
  const missing = page.waitForResponse(r => r.url().endsWith('/api/interviews/999999') && r.request().method() === 'GET')
  await page.goto('/zh/interviews?session=999999')
  expect((await missing).status()).toBe(404)
  await expect(page.getByText('无法读取记录，请刷新重试。')).toBeVisible()
  await expect(page.locator('main section, main pre')).toHaveCount(0)
  await page.goBack()
  await expect(page.getByText('暂无记录')).toBeVisible()
  expect(writes).toEqual([])
})

// 提前 EOF 后仍由真实 FastAPI 处理每次回放，只有终帧的发布时间由测试控制。
for (const mode of ['late', 'missing', 'cancel']) {
  test('游标回放 ' + mode, async ({ page }) => {
    test.setTimeout(60000)
    const id = await upload(page, 'sample.pdf')
    await page.goto('/en/resume/' + id + '/edit')
    const input = page.getByPlaceholder('Type a message...')
    const calls: string[] = []
    page.on('request', request => {
      const url = new URL(request.url())
      if (url.pathname.endsWith('/stream-events')) calls.push('read')
      if (!url.pathname.endsWith('/chat/stream') || request.method() !== 'POST') return
      calls.push(request.headers()['last-event-id'] ? 'legacy' : 'start')
    })
    // 在真实补读响应中重放同一游标和终帧，验证旧文本不会二次落入聊天记录。
    await page.route('**/chat/stream-events?*', async route => {
      const response = await route.fetch()
      const frames = await response.json()
      if (!frames.length) return route.fulfill({ response })
      const cursor = new URL(route.request().url()).searchParams.get('cursor')
      await route.fulfill({ response, json: [{ event_id: cursor, content: 'duplicate text' }, ...frames, ...frames] })
    })
    const first = page.waitForResponse(r => r.url().includes('/chat/stream-events?'))
    await input.fill('QA delayed replay')
    await page.getByRole('button', { name: 'Send message' }).click()
    const response = await first
    expect(response.status()).toBe(200)
    expect(await response.json()).toEqual([])
    const cursor = new URL(response.url()).searchParams.get('cursor')!
    expect(cursor).toMatch(/^[a-f0-9]+:\d+$/)
    if (mode === 'late') writeFileSync(dir + '/' + cursor.split(':')[0], '')
    if (mode === 'cancel') await page.getByRole('button', { name: 'Stop agent' }).click()
    await expect(input).toBeEnabled({ timeout: 10000 })
    const notice = page.getByText(/reply was interrupted/i)
    if (mode === 'missing') await expect(notice).toBeVisible()
    else await expect(notice).toHaveCount(0)
    if (mode === 'late') {
      await expect(page.getByTestId('resume-chat-messages')).toContainText('OrbitKit')
      expect(calls.filter(c => c === 'read').length).toBeGreaterThan(1)
      await expect(page.getByTestId('resume-chat-messages')).not.toContainText('duplicate text')
    }
    if (mode === 'missing') expect(calls).toEqual(['start', 'read', 'read', 'read', 'read'])
    if (mode === 'cancel') expect(calls.length).toBeLessThan(5)
    await expect.poll(async () => {
      const history = await page.request.get('http://127.0.0.1:18080/api/resumes/' + id + '/chat-messages')
      return (await history.json()).filter((m: { role: string }) => m.role === 'assistant')
        .map((m: { content: string }) => m.content)
    }).toEqual(mode === 'late' ? ['OrbitKit'] : [])
    expect(calls.filter(c => c !== 'read')).toEqual(['start'])
    expect(Number(inspect('quota', id))).toBe(1)
  })
}

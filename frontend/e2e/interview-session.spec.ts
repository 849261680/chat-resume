/**
 * 面试会话生命周期端到端测试。
 *
 * 覆盖面试页结束会话和历史列表入口状态。
 */

import { expect, test, type Page } from '@playwright/test'
import { cookieDomain } from './helpers'

const authUser = {
  id: 1,
  email: 'interview-session@test.example',
  full_name: 'Interview Tester',
  is_active: true,
  created_at: '2026-05-16T00:00:00Z',
}

const resume = {
  id: 123,
  title: '前端工程师简历',
  owner_id: 1,
  created_at: '2026-05-16T00:00:00Z',
  updated_at: '2026-05-16T00:00:00Z',
  content: {
    personal_info: { name: '张三' },
    job_application: {
      target_title: '前端工程师',
      target_company: 'Acme',
      jd_text: 'React engineer',
    },
  },
}

const activeSession = {
  id: 456,
  resume_id: 123,
  target_title: '前端工程师',
  target_company: 'Acme',
  jd_text: 'React engineer',
  interview_type: 'general',
  difficulty: 'medium',
  language: 'zh-CN',
  mode: 'practice',
  status: 'in_progress',
  current_round_index: 0,
  current_turn_index: 0,
  started_at: '2026-05-16T00:00:00Z',
  turns: [],
  current_turn: null,
}

const completedTurns = [
  {
    id: 900,
    turn_index: 0,
    round_index: 0,
    question: '请介绍一下你做过的 Agent 项目',
    question_type: 'general',
    answer: '我做过简历优化 Agent，并接入了语音面试流程。',
    evaluation: {
      summary: '项目背景清楚，但缺少量化结果。',
      gaps: ['没有说明用户规模'],
      evidence: ['提到了简历优化 Agent'],
      advice: '补充延迟、转化率或用户反馈数据。',
    },
    follow_up_count: 0,
    status: 'answered',
  },
]

const pausedActiveSession = {
  ...activeSession,
  turns: completedTurns,
  current_turn: completedTurns[0],
}
const completedEmptySession = {
  ...activeSession,
  status: 'completed',
  ended_at: '2026-05-16T00:05:00Z',
  report_data: null,
}


const completedSession = {
  ...activeSession,
  status: 'completed',
  ended_at: '2026-05-16T00:05:00Z',
  report_data: null,
  turns: completedTurns,
  current_turn: completedTurns[0],
}

const completedSessionWithReport = {
  ...completedSession,
  report_data: {
    summary: '边缘通过，岗位方向相关但证据不足',
    candidate_verdict: {
      level: 'borderline',
      label: '边缘通过',
      reason: '项目方向相关，但负责边界和量化结果没有证明清楚。',
    },
    job_match: {
      target_title: 'Agent 工程师',
      target_company: 'Acme',
      required_capabilities: ['Agent 编排', '工具调用', '线上效果优化'],
      covered_capabilities: ['Agent 编排'],
      missing_capabilities: ['量化结果', '负责边界'],
      interviewer_concerns: ['无法判断候选人是否主导核心链路'],
      likely_followups: ['你具体负责哪一层？'],
    },
    strengths: ['结构清晰', '项目相关', '表达自然'],
    weaknesses: ['量化不足'],
    interviewer_risks: ['负责边界不清，面试官可能继续追问具体贡献。'],
    answer_rewrites: [
      {
        turn_index: 0,
        original_problem: '回答只说做过 Agent，没有说明你的职责和结果。',
        recommended_answer: '我负责 Agent 工具编排和确认链路，首轮响应耗时降低 30%。',
        why_better: '这句话同时补充了职责边界、技术动作和量化结果。',
      },
    ],
    dimensions: [
      {
        title: '岗位相关度',
        score: 4,
        assessment: '方向匹配',
        evidence: '提到了简历优化 Agent 和语音面试流程。',
        advice: '补充工具调用、编排和线上指标。',
      },
    ],
    next_training_plan: ['补充数据', '练习追问', '压缩表达'],
    learning_plan: {
      learning_priorities: [
        { topic: '结构化表达', level: '高' },
        { topic: '量化结果', level: '高' },
        { topic: '追问准备', level: '中' },
      ],
      improvement_roadmap: [
        {
          phase: '立即行动',
          timeframe: '1-2周',
          items: ['重写核心项目回答，补充职责边界、技术动作和量化结果。'],
        },
        {
          phase: '短期目标',
          timeframe: '1个月',
          items: ['完成三次追问模拟，覆盖项目深挖、技术取舍和线上效果。'],
        },
      ],
    },
    resume_feedback: ['强化项目成果'],
  },
}

const retrySession = {
  ...activeSession,
  id: 789,
  status: 'interview_ready',
  started_at: null,
  ended_at: null,
  turns: [],
  current_turn: null,
  report_data: null,
}

/**
 * 把报告生成事件序列编码为 SSE 响应体。
 */
function reportStreamBody(events: object[]) {
  return events.map(event => `data: ${JSON.stringify(event)}\n\n`).join('')
}

/**
 * 创建报告生成阶段事件。
 */
function reportPhase(phase: string, label: string, status: string, progress: number) {
  return { event_type: 'phase', phase, label, status, progress }
}

/**
 * 创建报告生成结束事件。
 */
function reportDone(session: object, nextAction = 'report') {
  return {
    event_type: 'done',
    phase: 'done',
    label: '报告已生成',
    status: nextAction === 'report' ? 'completed' : 'skipped',
    progress: 100,
    done: true,
    generated: nextAction === 'report',
    next_action: nextAction,
    session,
  }
}

/**
 * 为面试页测试准备认证和后端 API mock。
 */
async function mockInterviewApis(page: Page) {
  await page.context().addCookies([
    {
      name: 'refresh_token',
      value: 'test-refresh-token',
      domain: cookieDomain,
      path: '/',
      sameSite: 'Lax',
    },
    {
      name: 'NEXT_LOCALE',
      value: 'zh',
      domain: cookieDomain,
      path: '/',
      sameSite: 'Lax',
    },
  ])
  await page.route('**/api/auth/me', async route => {
    await route.fulfill({ json: authUser })
  })
  await page.route('**/api/auth/refresh', async route => {
    await route.fulfill({ json: { token_type: 'bearer', user: authUser } })
  })
  await page.route('**/api/resumes/123', async route => {
    await route.fulfill({ json: resume })
  })
  await page.route('**/api/digital-human/conversations', async route => {
    await route.fulfill({
      json: {
        provider: 'volcengine',
        session_id: 'conv-456',
        status: 'created',
      },
    })
  })
  await page.route('**/api/digital-human/conversations/end', async route => {
    await route.fulfill({ json: { status: 'ended' } })
  })
}

test('结束面试会把 session 标记为 completed 并返回面试列表', async ({ page }) => {
  await mockInterviewApis(page)

  await page.route(/\/api\/interviews\/456$/, async route => {
    await route.fulfill({ json: { session: pausedActiveSession } })
  })
  await page.route(/\/api\/interviews\/456\/end$/, async route => {
    await route.fulfill({ json: { session: completedSession, next_action: 'completed' } })
  })
  await page.route('**/api/resumes/', async route => {
    await route.fulfill({ json: [resume] })
  })
  await page.route('**/api/interviews/', async route => {
    await route.fulfill({
      json: [
        {
          ...completedSession,
          answered_turn_count: 1,
        },
      ],
    })
  })

  await page.goto('/zh/resume/123/interview?session=456')

  await expect(page.getByText('模拟面试 · Acme · 前端工程师')).toBeVisible()
  await expect(page.getByText('模拟面试 · 张三')).toHaveCount(0)
  const endButton = page.getByRole('button', { name: '结束面试' })
  await expect(endButton).toBeVisible()
  await expect(page.getByRole('button', { name: '继续面试' })).toBeVisible()
  await page.evaluate(() => {
    window.__sawReportGenerationPanel = false
    const markIfPanelAppears = () => {
      if (document.body.textContent?.includes('生成面试复盘报告')) {
        window.__sawReportGenerationPanel = true
      }
    }
    markIfPanelAppears()
    new MutationObserver(markIfPanelAppears).observe(document.body, {
      childList: true,
      subtree: true,
    })
  })
  const [endRequest] = await Promise.all([
    page.waitForRequest('**/api/interviews/456/end'),
    endButton.click(),
  ])

  expect(endRequest.method()).toBe('POST')
  await expect(page).toHaveURL(/\/zh\/interviews$/)
  await expect(page.getByRole('button', { name: '生成报告' })).toBeVisible()
  await expect.poll(
    () => page.evaluate(() => window.__sawReportGenerationPanel),
  ).toBe(false)
})

test('面试列表 completed 无报告卡片可以生成报告', async ({ page }) => {
  await mockInterviewApis(page)
  let finishReport!: () => void
  const reportCanFinish = new Promise<void>(resolve => {
    finishReport = resolve
  })

  await page.route('**/api/resumes/', async route => {
    await route.fulfill({ json: [resume] })
  })
  await page.route('**/api/interviews/', async route => {
    await route.fulfill({
      json: [
        {
          ...completedSession,
          answered_turn_count: 1,
          has_report: false,
        },
      ],
    })
  })
  await page.route(/\/api\/interviews\/456\/report\/stream$/, async route => {
    await reportCanFinish
    await route.fulfill({
      contentType: 'text/event-stream',
      body: reportStreamBody([reportDone(completedSessionWithReport)]),
    })
  })

  await page.goto('/zh/interviews')

  const generateButton = page.getByRole('button', { name: '生成报告' })
  const [reportRequest] = await Promise.all([
    page.waitForRequest('**/api/interviews/456/report/stream'),
    generateButton.click(),
  ])

  expect(reportRequest.method()).toBe('POST')
  await expect(page.getByRole('button', { name: '生成中...' })).toBeVisible()
  finishReport()
  await expect(page.getByRole('link', { name: '查看报告' })).toBeVisible()
})

test('completed 无报告详情页不再展示生成报告卡片', async ({ page }) => {
  await mockInterviewApis(page)

  await page.route(/\/api\/interviews\/456$/, async route => {
    await route.fulfill({ json: { session: completedSession } })
  })

  await page.goto('/zh/resume/123/interview?session=456')

  await expect(page.getByText('报告尚未生成，请回到面试中心生成报告。')).toBeVisible()
  await expect(page.getByRole('button', { name: '开始生成报告' })).toHaveCount(0)
  await expect(page.getByRole('heading', { name: '生成面试复盘报告' })).toHaveCount(0)
})

test('语音面试候选人回答时不隐藏面试官实时消息', async ({ page }) => {
  await mockInterviewApis(page)
  await page.addInitScript(() => {
    class MockAudioContext {
      state = 'running'
      sampleRate = 48000

      async resume() {}
      async close() { this.state = 'closed' }
      createBuffer() {
        return { copyToChannel() {} }
      }
      createBufferSource() {
        return { connect() {}, start() {}, onended: null }
      }
      createMediaStreamSource() {
        return { connect() {}, disconnect() {} }
      }
      createScriptProcessor() {
        return { connect() {}, disconnect() {}, onaudioprocess: null }
      }
      createGain() {
        return { connect() {}, disconnect() {}, gain: { value: 0 } }
      }
    }

    const NativeWebSocket = window.WebSocket
    class MockVoiceWebSocket extends EventTarget {
      static OPEN = 1
      readyState = MockVoiceWebSocket.OPEN
      binaryType = 'arraybuffer'
      onopen: ((event: Event) => void) | null = null
      onmessage: ((event: MessageEvent) => void) | null = null
      onerror: ((event: Event) => void) | null = null
      onclose: ((event: CloseEvent) => void) | null = null

      constructor(url: string | URL, protocols?: string | string[]) {
        super()
        const targetUrl = String(url)
        if (!targetUrl.includes('/api/digital-human/voice-session/')) {
          return new NativeWebSocket(url, protocols)
        }
        window.setTimeout(() => {
          this.onopen?.(new Event('open'))
          this.emit({ type: 'ready' })
          this.emit({ type: 'event', event: 550, text: '第一段追问', is_final: false, data: {} })
          this.emit({ type: 'event', event: 451, text: '我的回答', is_final: false, data: { results: [{ text: '我的回答' }] } })
        }, 0)
      }

      send() {}
      close() {
        this.readyState = 3
        this.onclose?.(new CloseEvent('close'))
      }
      emit(payload: object) {
        this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(payload) }))
      }
    }

    Object.defineProperty(window.navigator, 'mediaDevices', {
      configurable: true,
      value: {
        enumerateDevices: async () => [],
        getUserMedia: async () => ({
          getTracks: () => [{ stop() {} }],
        }),
      },
    })
    window.AudioContext = MockAudioContext as unknown as typeof AudioContext
    window.WebSocket = MockVoiceWebSocket as unknown as typeof WebSocket
  })
  await page.route(/\/api\/interviews\/456$/, async route => {
    await route.fulfill({ json: { session: activeSession } })
  })

  await page.goto('/zh/resume/123/interview?session=456')

  await expect(page.getByText('第一段追问')).toBeVisible()
  await expect(page.getByText('我的回答')).toBeVisible()
})

test('completed 面试报告展示行动报告结构', async ({ page }) => {
  await mockInterviewApis(page)

  await page.route(/\/api\/interviews\/456$/, async route => {
    await route.fulfill({ json: { session: completedSessionWithReport } })
  })

  await page.goto('/zh/resume/123/interview?session=456')

  await expect(page.getByRole('heading', { name: 'Agent 工程师' })).toBeVisible()
  await expect(page.getByText('AI 面试报告')).toBeVisible()
  await expect(page.getByText('报告概览')).toBeVisible()
  await expect(page.getByText('面试结论')).toBeVisible()
  const overview = page.getByRole('complementary')
  await expect(overview.getByText('AI 评估')).toBeVisible()
  await expect(overview.getByText('80', { exact: true })).toBeVisible()
  await expect(overview.getByText('优秀')).toBeVisible()
  await expect(page.getByText('题目数量').first()).toBeVisible()
  await expect(page.getByRole('heading', { name: '面试官评价' })).toBeVisible()
  await expect(page.getByText('关键观察')).toBeVisible()
  await expect(page.getByText('核心建议')).toBeVisible()
  await expect(page.getByText('优点')).toHaveCount(0)
  await expect(page.getByText('待改进')).toHaveCount(0)
  await expect(page.getByRole('heading', { name: '学习规划与建议' })).toBeVisible()
  await expect(page.getByText('结构化表达（高）')).toBeVisible()
  await expect(page.getByText('提升路线图')).toBeVisible()
  await expect(page.getByText('立即行动')).toBeVisible()
  await expect(page.getByText('项目方向相关，但负责边界和量化结果没有证明清楚。').first()).toBeVisible()
  await expect(page.getByText('第 1 题')).toBeVisible()
  await expect(page.getByText(/\d+ \/ 10 分/)).toHaveCount(0)
  await expect(page.getByText('请介绍一下你做过的 Agent 项目')).toBeVisible()
  await expect(page.getByText('我做过简历优化 Agent，并接入了语音面试流程。')).toBeVisible()
  await expect(page.getByText('参考回答')).toBeVisible()
  await expect(page.getByRole('button', { name: '分享' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '下载报告' })).toBeVisible()
})

test('面试列表对 completed session 显示查看报告', async ({ page }) => {
  await mockInterviewApis(page)
  await page.route('**/api/resumes/', async route => {
    await route.fulfill({ json: [resume] })
  })
  await page.route('**/api/interviews/', async route => {
    await route.fulfill({
      json: [
        {
          ...completedSession,
          answered_turn_count: 1,
          has_report: true,
        },
        {
          ...activeSession,
          id: 457,
          answered_turn_count: 0,
        },
      ],
    })
  })

  await page.goto('/zh/interviews')

  await expect(page.getByRole('link', { name: '查看报告' })).toBeVisible()
  await expect(page.getByRole('link', { name: '继续面试' })).toBeVisible()
})

test('面试列表再练一次直接创建复练 session 并跳转', async ({ page }) => {
  await mockInterviewApis(page)
  await page.route('**/api/resumes/', async route => {
    await route.fulfill({ json: [resume] })
  })
  await page.route('**/api/interviews/', async route => {
    await route.fulfill({
      json: [
        {
          ...completedSession,
          answered_turn_count: 1,
          has_report: true,
        },
      ],
    })
  })
  await page.route(/\/api\/interviews\/456\/retry$/, async route => {
    await route.fulfill({ json: { session: retrySession, next_action: 'voice' } })
  })
  await page.route(/\/api\/interviews\/789$/, async route => {
    await route.fulfill({ json: { session: retrySession } })
  })

  await page.goto('/zh/interviews')

  const [retryRequest] = await Promise.all([
    page.waitForRequest('**/api/interviews/456/retry'),
    page.getByRole('button', { name: '再练一次' }).click(),
  ])

  expect(retryRequest.method()).toBe('POST')
  await expect(page).toHaveURL(/\/zh\/resume\/123\/interview\?session=789$/)
  await expect(page.getByRole('dialog', { name: '创建面试' })).toHaveCount(0)
})

test('创建面试表单的简历选择控件和文本输入视觉一致', async ({ page }) => {
  await mockInterviewApis(page)
  await page.route('**/api/resumes/', async route => {
    await route.fulfill({ json: [resume] })
  })
  await page.route('**/api/interviews/', async route => {
    await route.fulfill({ json: [] })
  })

  await page.goto('/zh/interviews')
  await page.getByRole('button', { name: '岗位定向练习' }).click()

  const dialog = page.getByRole('dialog', { name: '创建面试' })
  const resumeSelect = dialog.locator('select')
  const companyInput = dialog.getByPlaceholder('例如：腾讯 / 字节跳动')
  const targetInput = dialog.getByPlaceholder('例如：前端工程师 / 产品经理')
  const startButton = dialog.getByRole('button', { name: '开始面试' })

  await expect(resumeSelect).toBeVisible()
  await expect(resumeSelect).toHaveCount(1)
  await expect(companyInput).toBeVisible()
  await expect(targetInput).toBeVisible()
  await expect(startButton).toBeVisible()

  const selectVisualState = await resumeSelect.evaluate((selectElement) => {
    const selectStyle = window.getComputedStyle(selectElement)
    const selectRect = selectElement.getBoundingClientRect()
    return {
      appearance: selectStyle.appearance,
      borderColor: selectStyle.borderColor,
      borderRadius: selectStyle.borderRadius,
      color: selectStyle.color,
      height: selectRect.height,
    }
  })
  const companyVisualState = await companyInput.evaluate((companyElement) => {
    const companyStyle = window.getComputedStyle(companyElement)
    const companyRect = (companyElement as HTMLElement).getBoundingClientRect()
    return {
      borderColor: companyStyle.borderColor,
      borderRadius: companyStyle.borderRadius,
      height: companyRect.height,
    }
  })

  expect(selectVisualState.appearance).toBe('none')
  expect(selectVisualState.borderColor).toBe(companyVisualState.borderColor)
  expect(selectVisualState.borderRadius).toBe(companyVisualState.borderRadius)
  expect(Math.abs(selectVisualState.height - companyVisualState.height)).toBeLessThan(1)
  expect(selectVisualState.color).toBe('rgb(156, 163, 175)')
  await expect(dialog.locator('select + svg')).toHaveCount(1)

  const startButtonStyle = await startButton.evaluate((buttonElement) => {
    const style = window.getComputedStyle(buttonElement)
    return {
      backgroundColor: style.backgroundColor,
      borderColor: style.borderColor,
      color: style.color,
    }
  })
  expect(startButtonStyle.backgroundColor).toBe('rgb(0, 82, 255)')
  expect(startButtonStyle.borderColor).toBe('rgb(0, 82, 255)')
  expect(startButtonStyle.color).toBe('rgb(255, 255, 255)')
})

test('创建面试订阅不足时不暴露后端错误码', async ({ page }) => {
  await mockInterviewApis(page)
  await page.route('**/api/resumes/', async route => {
    await route.fulfill({ json: [resume] })
  })
  await page.route('**/api/interviews/', async route => {
    if (route.request().method() === 'POST') {
      await route.fulfill({
        status: 403,
        json: { detail: 'active_subscription_required' },
      })
      return
    }
    await route.fulfill({ json: [] })
  })

  await page.goto('/zh/interviews')
  await page.getByRole('button', { name: '岗位定向练习' }).click()

  const dialog = page.getByRole('dialog', { name: '创建面试' })
  await dialog.locator('select').selectOption(String(resume.id))
  await dialog.getByRole('button', { name: '开始面试' }).click()

  await expect(dialog).toContainText('该功能需要 Plus 套餐，升级后即可使用。')
  await expect(dialog).not.toContainText('active_subscription_required')
})

// A closed stream, explicit error or inconsistent terminal session must leave the same card retryable.
for (const locale of ['zh', 'en']) {
  test(`report retries after interrupted stream (${locale})`, async ({ page }) => {
    await mockInterviewApis(page)
    const en = locale === 'en'
    const session = { ...completedSession, language: en ? 'en-US' : 'zh-CN' }
    const success = en ? {
      ...session, target_title: 'Engineer',
      turns: [{ ...completedTurns[0], question: 'What did you build?', answer: 'An editor.', evaluation: null }],
      report_data: {
        summary: 'Clear evidence', strengths: ['Examples'], weaknesses: ['Metrics'],
        candidate_verdict: { level: 'strong', label: 'Proceed', reason: 'Clear evidence' },
        dimensions: [{ title: 'Clarity', score: 4 }],
      },
    } : completedSessionWithReport
    await page.route('**/api/resumes/', route => route.fulfill({ json: [resume] }))
    await page.route('**/api/interviews/', route => route.fulfill({
      json: [{ ...session, answered_turn_count: 1, has_report: false }],
    }))
    await page.route('**/api/interviews/456', route => route.fulfill({ json: { session: success } }))
    const replies = [
      reportPhase('parse_report', 'Parsing', 'running', 74),
      { event_type: 'error', message: 'upstream error', done: true },
      reportDone(session),
      { ...reportDone(success), generated: false },
      reportDone({ ...success, id: 457 }),
      reportDone(success),
    ]
    await page.route('**/api/interviews/456/report/stream', route => route.fulfill({
      contentType: 'text/event-stream', body: reportStreamBody([replies.shift()!]),
    }))
    await page.goto(`/${locale}/interviews`)
    const generate = page.getByRole('button', { name: en ? 'Generate report' : '生成报告' })
    const view = page.getByRole('link', { name: en ? 'View report' : '查看报告' })
    const failure = page.getByText(en ? /No assessment.*retry/ : /尚未评估.*重试/)
    while (replies.length > 1) {
      await generate.click()
      await expect(failure).toBeVisible()
      await expect(page.getByText(en ? 'Not assessed' : '未评估', { exact: true })).toBeVisible()
      await expect(page.getByText(/^\d+(分|pts)$/)).toHaveCount(0)
      await expect(generate).toBeEnabled()
      await expect(view).toHaveCount(0)
    }
    await generate.click()
    await expect(view).toBeVisible()
    await expect(failure).toHaveCount(0)
    await view.click()
    await expect(page.getByText(en ? 'AI interview report' : 'AI 面试报告')).toBeVisible()
    await expect(page.getByText(en ? 'Proceed' : '边缘通过', { exact: true })).toBeVisible()
    if (en) await expect(page.getByText('No feedback for this question.')).toBeVisible()
  })
}

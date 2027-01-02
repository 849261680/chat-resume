import { validMonthlyPlan } from './planQuotes'
import type { ResumeContent } from '@/types/resume'
import type { ResumeLayoutConfig } from './resumeLayoutConfig'
import { apiFetch, fetchWithTimeout, handleApiResponse } from './httpClient'

// 简历内容接口定义
export interface Resume {
  revision: number
  id: number
  title: string
  content: ResumeContent
  layout_config?: Record<string, unknown> | null
  original_filename?: string
  owner_id: number
  created_at: string
  updated_at?: string
}

export type ResumeChoice = Pick<ResumeListItem, 'id' | 'title' | 'target_company' | 'target_title'>

export interface ResumeListItem {
  id: number
  title: string
  original_filename?: string
  owner_id: number
  created_at: string
  updated_at?: string
  target_company?: string
  target_title?: string
  layout_config?: Record<string, unknown> | null
  preview_content?: Partial<ResumeContent>
}

interface CreateResumeData {
  title: string
  content: ResumeContent
  layout_config?: Record<string, unknown> | null
  original_filename?: string
}

// 编辑器据此暂停自动保存，避免重复提交过期内容。
export class ResumeConflictError extends Error {}

interface UpdateResumeData {
  revision: number
  title?: string
  content?: ResumeContent
}

interface ExportResponse {
  download_url: string
  filename: string
  format: string
}

interface JDOcrResponse {
  text: string
}

interface ResumeUploadJobCreated {
  job_id: string
  status: 'queued' | 'processing' | 'partial' | 'completed' | 'failed'
}

interface ResumeUploadJobStatus {
  job_id: string
  status: 'queued' | 'processing' | 'partial' | 'completed' | 'failed'
  resume_id?: number | null
  error?: string | null
  original_filename: string
}

interface InterviewTurnEvaluation {
  summary?: string
  gaps?: string[]
  evidence?: string[]
  advice?: string
}

interface InterviewTurn {
  id: number
  turn_index: number
  round_index: number
  question: string
  question_type: string
  intent?: string
  expected_points?: string[]
  answer?: string
  evaluation?: InterviewTurnEvaluation | null
  follow_up_count: number
  status: string
}

interface LearningPriority {
  topic: string
  level: string
}

interface RoadmapPhase {
  phase: string
  timeframe: string
  items: string[]
}

interface LearningPlan {
  learning_priorities?: LearningPriority[]
  improvement_roadmap?: RoadmapPhase[]
}

interface InterviewReportDimension {
  title: string
  score?: number
  assessment: string
  evidence: string
  advice: string
}

interface InterviewCandidateVerdict {
  level?: string
  label?: string
  reason?: string
}

interface InterviewJobMatch {
  target_title?: string
  target_company?: string
  required_capabilities?: string[]
  covered_capabilities?: string[]
  missing_capabilities?: string[]
  interviewer_concerns?: string[]
  likely_followups?: string[]
}

interface InterviewAnswerRewrite {
  turn_index?: number | null
  original_problem?: string
  recommended_answer?: string
  why_better?: string
}

interface InterviewSession {
  id: number
  resume_id: number
  target_title?: string
  target_company?: string
  jd_text?: string
  interview_type: string
  difficulty: string
  language: string
  mode: string
  status: string
  current_round_index: number
  current_turn_index: number
  plan?: {
    rounds?: Array<{ type: string; goal: string }>
  }
  started_at?: string
  ended_at?: string
  report_data?: {
    summary?: string
    candidate_verdict?: InterviewCandidateVerdict
    job_match?: InterviewJobMatch
    strengths?: string[]
    dimensions?: InterviewReportDimension[]
    recurring_issues?: string[]
    weaknesses?: string[]
    interviewer_risks?: string[]
    answer_rewrites?: InterviewAnswerRewrite[]
    next_training_plan?: string[]
    resume_feedback?: string[]
    interviewer_evaluation?: {
      overall?: string
      key_observations?: string[]
      core_recommendations?: string[]
    }
    learning_plan?: LearningPlan
  }
  turns: InterviewTurn[]
  current_turn?: InterviewTurn | null
}

interface InterviewSessionSummary {
  id: number
  resume_id: number
  target_title?: string
  target_company?: string
  jd_text?: string
  interview_type: string
  difficulty: string
  language: string
  mode: string
  status: string
  started_at?: string
  ended_at?: string
  answered_turn_count: number
  has_report?: boolean
}

interface InterviewActionResponse {
  session: InterviewSession
  message?: string
  evaluation?: InterviewTurn['evaluation']
  next_action?: string
}

interface InterviewReportProgressEvent {
  event_type: string
  phase?: string
  label?: string
  status?: string
  progress?: number
  done?: boolean
  generated?: boolean
  next_action?: string
  message?: string
  session?: InterviewSession
}

interface DigitalHumanConversation {
  provider: 'volcengine'
  session_id: string
  status: string
}

interface PayPalSubscriptionCheckout {
  provider: 'paypal'
  subscription_id: string
  status: string
  approval_url: string
}

// null 表示不限量，查询中的未知状态由调用方单独处理。
interface Allowance {
  limit: number | null
  used: number
  remaining: number | null
}

export interface Membership {
  plan: 'free' | 'plus'
  is_paid: boolean
  entitlements: {
    resumes: Allowance
    monthly_interviews: Allowance
    monthly_ai?: Allowance
    monthly_targets?: Allowance
    jd_ocr: boolean
    pdf_export: boolean
  }
}

interface BillingStatus {
  cancel_requested?: boolean
  provider: 'paypal' | 'creem' | null
  subscription_id: string | null
  status: string
  is_active: boolean
}

interface BillingPlan {
  interval: string
  price: string
  currency_code: string
}

// 用于解析报告生成 SSE 事件并返回最终动作响应。
async function readInterviewReportStream(
  response: Response,
  onEvent: (event: InterviewReportProgressEvent) => void,
): Promise<InterviewActionResponse> {
  if (!response.body) {
    throw new Error('报告生成响应为空')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let dataLines: string[] = []
  const finalEventRef: { current?: InterviewReportProgressEvent } = {}

  const flushEvent = () => {
    if (dataLines.length === 0) return
    const event = JSON.parse(dataLines.join('\n')) as InterviewReportProgressEvent
    dataLines = []
    onEvent(event)
    if (event.done) finalEventRef.current = event
  }

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split(/\r?\n/)
    buffer = lines.pop() || ''
    for (const line of lines) {
      if (!line) {
        flushEvent()
        continue
      }
      if (line.startsWith('data: ')) dataLines.push(line.slice(6))
    }
  }

  buffer += decoder.decode()
  if (buffer.startsWith('data: ')) dataLines.push(buffer.slice(6))
  flushEvent()

  const finalEvent = finalEventRef.current
  if (finalEvent?.event_type === 'error') {
    throw new Error(finalEvent.message || '生成报告失败')
  }
  if (finalEvent?.session) {
    return {
      session: finalEvent.session,
      message: finalEvent.message,
      next_action: finalEvent.next_action,
    }
  }
  throw new Error('报告生成流未返回最终结果')
}


// 简历API类
class ResumeAPI {
  // 面试选择器不需要卡片预览。
  static async getResumeChoices(): Promise<ResumeChoice[]> {
    return handleApiResponse(await apiFetch('/api/resumes/choices'))
  }

  // 选中后只读岗位描述。
  static async getResumeJob(id: number): Promise<{ jd_text: string }> {
    return handleApiResponse(await apiFetch('/api/resumes/' + id + '/job-application'))
  }

  /**
   * 获取所有简历
   */
  // 用于获取简历。
  static async getResumes(): Promise<ResumeListItem[]> {
    const response = await apiFetch('/api/resumes/')

    return handleApiResponse<ResumeListItem[]>(response)
  }

  /**
   * 获取单个简历
   */
  // 用于获取简历。
  static async getResume(id: number): Promise<Resume> {
    const response = await apiFetch(`/api/resumes/${id}`)

    return handleApiResponse<Resume>(response)
  }

  /**
   * 创建新简历
   */
  // 用于创建简历。
  static async createResume(data: CreateResumeData): Promise<Resume> {
    const response = await apiFetch('/api/resumes/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(data),
    })

    return handleApiResponse<Resume>(response)
  }

  /**
   * 更新简历
   */
  // 用于更新简历。
  static async updateResume(id: number, data: UpdateResumeData): Promise<Resume> {
    // 旧服务的快照没有版本号，不能让它落入旧客户端的首次写入兼容逻辑。
    if (!Number.isInteger(data.revision) || data.revision < 1) throw new ResumeConflictError()
    const response = await apiFetch(`/api/resumes/${id}`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(data),
    })

    if (response.status === 409) throw new ResumeConflictError()
    const saved = await handleApiResponse<Resume>(response)
    if (saved.revision !== data.revision + 1) throw new ResumeConflictError()
    return saved
  }

  /**
   * 删除简历
   */
  // 用于处理delete简历。
  static async deleteResume(id: number): Promise<void> {
    const response = await apiFetch(`/api/resumes/${id}`, {
      method: 'DELETE',
    })

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}))
      throw new Error(errorData.detail || `删除简历失败: ${response.status}`)
    }
  }

  /**
   * 上传简历文件
   */
  // 用于处理upload简历。
  static async uploadResume(file: File, retryId?: string): Promise<ResumeUploadJobCreated> {
    const formData = new FormData()
    formData.append('file', file)

    const query = retryId ? '?retry_job_id=' + encodeURIComponent(retryId) : ''
    const response = await apiFetch('/api/upload/resume' + query, {
      method: 'POST',
      body: formData,
    })

    return handleApiResponse<ResumeUploadJobCreated>(response)
  }

  /**
   * 查询简历上传解析任务状态
   */
  // 仅重试幂等的进度查询，避免短暂断网或网关故障导致用户重复上传。
  static async getResumeUploadJob(jobId: string): Promise<ResumeUploadJobStatus> {
    const path = `/api/upload/resume-jobs/${jobId}`
    for (const delay of [500, 1500]) {
      const response = await fetchWithTimeout(path, {}, 10000).catch(() => null)
      if (response && ![502, 503, 504].includes(response.status)) {
        return handleApiResponse<ResumeUploadJobStatus>(response)
      }
      await new Promise(resolve => setTimeout(resolve, delay))
    }
    return handleApiResponse<ResumeUploadJobStatus>(await fetchWithTimeout(path, {}, 10000))
  }

  /**
   * 识别 JD 图片中的文字
   */
  // 用于处理ocrjobdescriptionimage。
  static async ocrJobDescriptionImage(file: File): Promise<JDOcrResponse> {
    const formData = new FormData()
    formData.append('file', file)

    const response = await apiFetch('/api/upload/jd-ocr', {
      method: 'POST',
      body: formData,
    })

    return handleApiResponse<JDOcrResponse>(response)
  }

  /**
   * 导出简历
   */
  // 用于处理export简历。
  static async exportResume(
    id: number,
    format: 'pdf' | 'docx' | 'html',
    template: string = 'default',
    layoutConfig?: ResumeLayoutConfig | Record<string, unknown>,
    locale = 'zh',
  ): Promise<ExportResponse> {
    const response = await apiFetch(`/api/resumes/${id}/export`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        format,
        locale,
        template,
        layout_config: layoutConfig,
      }),
    })

    return handleApiResponse<ExportResponse>(response)
  }

  // 用于处理list面试会话。
  static async listInterviewSessions(): Promise<InterviewSessionSummary[]> {
    const response = await apiFetch('/api/interviews/')
    return handleApiResponse<InterviewSessionSummary[]>(response)
  }

  /**
   * 删除一条面试记录
   */
  // 用于处理delete面试会话。
  static async deleteInterviewSession(sessionId: number): Promise<void> {
    const response = await apiFetch(`/api/interviews/${sessionId}`, {
      method: 'DELETE',
    })
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}))
      throw new Error(errorData.detail || `删除面试记录失败: ${response.status}`)
    }
  }

  // 用于创建面试会话。
  static async createInterviewSession(data: {
    resume_id: number
    target_title?: string
    target_company?: string
    jd_text?: string
    interview_type?: string
    difficulty?: string
    language?: string
    mode?: string
  }): Promise<InterviewActionResponse> {
    const response = await apiFetch('/api/interviews/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(data),
    })
    return handleApiResponse<InterviewActionResponse>(response)
  }

  // 用于基于历史面试创建新的复练会话。
  static async retryInterviewSession(sessionId: number): Promise<InterviewActionResponse> {
    const response = await apiFetch(`/api/interviews/${sessionId}/retry`, {
      method: 'POST',
    })
    return handleApiResponse<InterviewActionResponse>(response)
  }

  // 用于获取面试会话。
  static async getInterviewSession(sessionId: number): Promise<InterviewActionResponse> {
    const response = await apiFetch(`/api/interviews/${sessionId}`)
    return handleApiResponse<InterviewActionResponse>(response)
  }

  // 用于处理record面试消息。
  static async recordInterviewMessage(
    sessionId: number,
    data: { role: 'candidate' | 'interviewer'; text: string },
  ): Promise<void> {
    const response = await apiFetch(`/api/interviews/${sessionId}/messages?minimal=true`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(data),
    })
    if (!response.ok) await handleApiResponse(response)
  }

  // 用于处理end面试会话。
  static async endInterviewSession(sessionId: number): Promise<InterviewActionResponse> {
    const response = await apiFetch(`/api/interviews/${sessionId}/end`, {
      method: 'POST',
    })
    return handleApiResponse<InterviewActionResponse>(response)
  }

  // 用于生成面试评估报告。
  static async generateInterviewReport(sessionId: number): Promise<InterviewActionResponse> {
    const response = await apiFetch(`/api/interviews/${sessionId}/report`, {
      method: 'POST',
    })
    return handleApiResponse<InterviewActionResponse>(response)
  }

  // 用于流式生成面试评估报告并接收真实后端阶段。
  static async generateInterviewReportStream(
    sessionId: number,
    onEvent: (event: InterviewReportProgressEvent) => void,
  ): Promise<InterviewActionResponse> {
    const response = await apiFetch(`/api/interviews/${sessionId}/report/stream`, {
      method: 'POST',
      headers: {
        Accept: 'text/event-stream',
      },
    })
    if (!response.ok) return handleApiResponse<InterviewActionResponse>(response)
    return readInterviewReportStream(response, onEvent)
  }
}

class DigitalHumanAPI {
  /**
   * 为实时语音面试创建数字人会话。
   */
  // 用于创建conversation。
  static async createConversation(interviewSessionId: number): Promise<DigitalHumanConversation> {
    const response = await fetchWithTimeout('/api/digital-human/conversations', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ interview_session_id: interviewSessionId }),
    })
    return handleApiResponse<DigitalHumanConversation>(response)
  }
}

class BillingAPI {
  // 读取当前账户的权益及实际用量。
  static async getEntitlements(): Promise<Membership> {
    return handleApiResponse<Membership>(await apiFetch('/api/billing/entitlements'))
  }

  // 用于获取状态。
  static async getStatus(): Promise<BillingStatus> {
    const response = await apiFetch('/api/billing/status')
    return handleApiResponse<BillingStatus>(response)
  }

  // Only a verified monthly quote enables the hosted card checkout.
  static async getCreemPlan(): Promise<BillingPlan | null> {
    const response = await apiFetch('/api/billing/creem/plan')
    const plan = await handleApiResponse<BillingPlan | { enabled: false }>(response)
    if ('enabled' in plan || !validMonthlyPlan(plan)) return null
    return plan
  }

  // The server supplies the product and binds checkout to the signed-in account.
  static async createCreemSubscription(plan: BillingPlan, locale: string, resume_id?: string, restore = false) {
    const response = await apiFetch('/api/billing/creem/subscriptions', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ price: plan.price, currency_code: plan.currency_code, locale, resume_id, restore }),
    })
    return handleApiResponse<{ approval_url: string }>(response)
  }

  // 只撤回待付款订单，绝不调用已生效订阅的取消接口。
  static async cancelCheckout(provider: 'paypal' | 'creem', id: string) {
    const path = `/api/billing/checkout/${provider}/${encodeURIComponent(id)}/cancel`
    return handleApiResponse<BillingStatus>(await apiFetch(path, { method: 'POST' }))
  }

  // Refresh or cancel only the subscription returned by the account endpoint.
  static async updateCreemSubscription(id: string, action: 'sync' | 'cancel') {
    const path = '/api/billing/creem/subscriptions/' + encodeURIComponent(id) + '/' + action
    return handleApiResponse(await apiFetch(path, { method: 'POST' }))
  }

  // 用于获取paypal套餐。
  static async getPayPalPlan(): Promise<BillingPlan> {
    const response = await apiFetch('/api/billing/paypal/plan')
    const plan = await handleApiResponse<BillingPlan>(response)
    if (!validMonthlyPlan(plan)) {
      throw new Error('invalid_price')
    }
    return plan
  }

  // 用于创建paypalsubscription。
  static async createPayPalSubscription(plan: BillingPlan, resume_id?: string): Promise<PayPalSubscriptionCheckout> {
    const response = await apiFetch('/api/billing/paypal/subscriptions', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ price: plan.price, currency_code: plan.currency_code, resume_id }),
    })
    return handleApiResponse<PayPalSubscriptionCheckout>(response)
  }

  // 用于处理syncpaypalsubscription。
  static async syncPayPalSubscription(subscriptionId: string): Promise<BillingStatus> {
    const response = await apiFetch(`/api/billing/paypal/subscriptions/${subscriptionId}/sync`)
    return handleApiResponse<BillingStatus>(response)
  }

  // 用于处理cancelpaypalsubscription。
  static async cancelPayPalSubscription(subscriptionId: string): Promise<BillingStatus> {
    const response = await apiFetch(`/api/billing/paypal/subscriptions/${subscriptionId}/cancel`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({}),
    })
    return handleApiResponse<BillingStatus>(response)
  }
}

// ── 聊天记录 API ──────────────────────────────────────────────────────────────

interface ChatMessageRecord {
  id: number
  role: 'user' | 'assistant'
  content: string
  stream_events?: Array<{ type: string; [key: string]: unknown }> | null
}

class ChatHistoryAPI {
  // 用于获取消息。
  static async getMessages(resumeId: number): Promise<ChatMessageRecord[]> {
    const res = await apiFetch(`/api/resumes/${resumeId}/chat-messages`)
    return handleApiResponse<ChatMessageRecord[]>(res)
  }

  // 用于处理append消息。
  static async appendMessages(
    resumeId: number,
    messages: { role: string; content: string; stream_events?: unknown }[]
  ): Promise<ChatMessageRecord[]> {
    const res = await apiFetch(`/api/resumes/${resumeId}/chat-messages`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(messages),
    })
    return handleApiResponse<ChatMessageRecord[]>(res)
  }

  // 用于清理消息。
  static async clearMessages(resumeId: number): Promise<void> {
    const res = await apiFetch(`/api/resumes/${resumeId}/chat-messages`, {
      method: 'DELETE',
    })
    await handleApiResponse<{ message: string }>(res)
  }
}

// 导出API实例
export const resumeApi = ResumeAPI
export const chatHistoryApi = ChatHistoryAPI
export const digitalHumanApi = DigitalHumanAPI
export const billingApi = BillingAPI

// 导出类型
export type {
  BillingStatus,
  DigitalHumanConversation,
  BillingPlan,
  PayPalSubscriptionCheckout,
  ResumeUploadJobStatus,
  ResumeContent,
  InterviewSession,
  InterviewSessionSummary,
  InterviewReportProgressEvent,
}

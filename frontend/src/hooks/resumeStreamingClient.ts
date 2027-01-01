// 用于封装 Resume Agent 非 React 网络 streaming session。

import { API_BASE_URL, apiUrl, quotaMessage } from '@/lib/httpClient'
import { createStreamingSseSession, type StreamingSseReduction } from './streamingSseSession'

export type ResumeStreamingFetch = typeof fetch

export interface ResumeStreamingClientOptions {
  apiBaseUrl?: string
  fallbackToolName: string
  fetchImpl?: ResumeStreamingFetch
  idleMs?: number
}

export interface ResumeStreamingRequest {
  locale?: string
  followSession?: string
  waitingForDecision?: () => boolean
  message: string
  resumeId: number
  chatHistory: Array<{ role: string; content: string }>
  visibleModules: string[]
  agentType: 'resume'
  clientRequestId: string
  signal?: AbortSignal
}

export interface ResumePendingConfirmation {
  language?: string
  sessionId: string
  action: {
    call_id?: string
    tool_name?: string
    tool_id?: string
    diff_summary?: string
    diff_items?: unknown
  }
}

interface PendingConfirmationResponse {
  failure?: { code?: string; message?: string }
  conversation_locale?: string
  session_id?: string | null
  pending_action?: ResumePendingConfirmation['action'] | null
}

export interface ResumeToolConfirmationResponse {
  ok?: boolean
  resumable?: boolean
  duplicate?: boolean
}

export class StreamInterruptedError extends Error {}

// Only a persisted server-side timeout proves that the edit did not commit.
export class RecoveryTimeout extends Error {}

export class ResumeStreamingHttpError extends Error {
  status: number

  // 用于暴露 Resume streaming HTTP 状态码。
  constructor(status: number, message: string) {
    super(message)
    this.name = 'ResumeStreamingHttpError'
    this.status = status
  }
}

export type ResumeStreamingReduction = StreamingSseReduction & {
  replayAttempted: boolean
}

// 断流补读的退避也受用户停止和总时限约束。
function waitForReplay(ms: number, signal: AbortSignal) {
  return new Promise<void>(resolve => {
    // 正常唤醒和撤销共用清理，避免在长会话中留下监听。
    const finish = () => {
      clearTimeout(timer)
      signal.removeEventListener('abort', finish)
      resolve()
    }
    const timer = setTimeout(finish, ms)
    signal.addEventListener('abort', finish, { once: true })
  })
}

export class ResumeStreamingClient {
  private readonly idleMs: number
  private readonly apiBaseUrl: string
  private readonly fallbackToolName: string
  private readonly fetchImpl: ResumeStreamingFetch

  constructor(options: ResumeStreamingClientOptions) {
    this.idleMs = options.idleMs ?? 2500
    this.apiBaseUrl = options.apiBaseUrl || API_BASE_URL
    this.fallbackToolName = options.fallbackToolName
    const fetchImpl = options.fetchImpl || globalThis.fetch
    this.fetchImpl = (input, init) => fetchImpl.call(globalThis, input, init)
  }

  // 只有首次请求会启动模型，恢复的确认卡只跟随原会话。
  async *stream(request: ResumeStreamingRequest): AsyncGenerator<ResumeStreamingReduction> {
    const session = createStreamingSseSession(this.fallbackToolName)
    let cursor = request.followSession ? `${request.followSession}:0` : null
    const response = request.followSession ? null : await this.postStream(request)
    for await (const event of this.readEvents(request, session, response, cursor)) {
      cursor = event.nextCursor ?? cursor
      yield { ...event, replayAttempted: !!request.followSession }
      if (event.data.done || event.data.error || event.data.cancelled) return
    }
    if (request.signal?.aborted) return
    if (!cursor || !/^[^:]+:\d+$/.test(cursor)) throw new StreamInterruptedError('Stream interrupted')

    // EOF 可能早于后台提交终帧。只 GET 公开事件，整个恢复窗口最多 5 秒。
    let after: string = cursor
    const deadline = AbortSignal.timeout(5000)
    const signal = request.signal ? AbortSignal.any([request.signal, deadline]) : deadline
    for (const delay of [0, 300, 700, 1300]) {
      if (delay && !signal.aborted) await waitForReplay(delay, signal)
      if (signal.aborted) break
      const events = await this.catchUp({ ...request, signal }, session, after).catch(error => {
        if (!signal.aborted) throw error
        return []
      })
      for (const event of events) {
        if (signal.aborted) break
        after = event.nextCursor ?? after
        yield { ...event, replayAttempted: true }
        if (event.data.done || event.data.error || event.data.cancelled) return
      }
    }
    if (!request.signal?.aborted) throw new StreamInterruptedError('Stream interrupted')
  }

  // 保留同一个待读请求，避免超时时重复调用 read 丢掉迟到的事件。
  private async *readEvents(
    request: ResumeStreamingRequest, session: ReturnType<typeof createStreamingSseSession>,
    response: Response | null, cursor: string | null,
  ): AsyncGenerator<StreamingSseReduction> {
    const reader = response?.body?.getReader()
    if (response && !reader) throw new Error('Response body is null')
    const decoder = new TextDecoder()
    let read = reader?.read()
    let watching = !!request.followSession
    let initial = !reader
    let lastProgress = Date.now()
    try {
      while (!request.signal?.aborted) {
        // 网络中断与正常 EOF 一样，交给有界只读补读处理。
        const chunk = initial ? null : await this.waitForChunk(read, watching && !!cursor)
          .catch(() => ({ done: true, value: undefined } as const))
        initial = false
        if (chunk) read = undefined
        if (chunk?.done) return
        const events = chunk
          ? session.pushChunk(decoder.decode(chunk.value, { stream: true }))
          : await this.catchUp(request, session, cursor!)
        if (events.length || request.waitingForDecision?.()) lastProgress = Date.now()
        if (Date.now() - lastProgress > 120000) throw new Error('Session timed out')
        for (const event of events) {
          cursor = event.nextCursor ?? cursor
          watching ||= event.protocolEvent?.type === 'tool_call' || !!event.pendingToolCallId
          yield event
        }
        if (chunk) read = reader?.read()
      }
    } finally {
      if (read) void reader?.cancel().catch(() => undefined)
      reader?.releaseLock()
    }
  }

  // 仅在工具流静默时补读。恢复标签没有实时连接，首次直接读取。
  private async waitForChunk(read: Promise<ReadableStreamReadResult<Uint8Array>> | undefined, watch: boolean) {
    if (read && !watch) return read
    let timer: ReturnType<typeof setTimeout> | undefined
    const timeout = new Promise<null>(resolve => { timer = setTimeout(() => resolve(null), this.idleMs) })
    try {
      return await (read ? Promise.race([read, timeout]) : timeout)
    } finally {
      clearTimeout(timer)
    }
  }

  // 用独立的只读请求补齐缺失事件，不能重发聊天或确认请求。
  private async catchUp(
    request: ResumeStreamingRequest, session: ReturnType<typeof createStreamingSseSession>, cursor: string,
  ): Promise<StreamingSseReduction[]> {
    if (request.waitingForDecision?.()) return []
    const path = `/api/ai/chat/stream-events?resume_id=${request.resumeId}&cursor=${encodeURIComponent(cursor)}`
    const response = await this.fetchImpl(apiUrl(path, this.apiBaseUrl), {
      method: 'GET', credentials: 'include', cache: 'no-store', signal: request.signal,
    }).catch(error => {
      if (request.signal?.aborted) throw error
      return null
    })
    // 补读服务暂时不可用时保留原连接，由进度超时限制重试。
    if (!response || response.status >= 500 || response.status === 429) return []
    if (!response.ok) throw new ResumeStreamingHttpError(response.status, 'Could not sync changes')
    const events: Record<string, unknown>[] = await response.json()
    const [id, sequence] = cursor.split(':')
    let latest = Number(sequence)
    const result: StreamingSseReduction[] = []
    for (const event of events) {
      const match = /^([^:]+):(\d+)$/.exec(String(event.event_id))
      if (!match || match[1] !== id) continue
      const next = Number(match[2])
      if (!Number.isSafeInteger(next) || next <= latest) continue
      latest = next
      const reduced = session.reduceData(event)
      if (reduced) result.push(reduced)
    }
    return result
  }

  // 用于读取后端持久化的待确认工具动作。
  async restorePendingConfirmation(resumeId: number): Promise<ResumePendingConfirmation | null> {
    const response = await this.fetchImpl(
      apiUrl(`/api/ai/chat/pending-confirmation?resume_id=${resumeId}`, this.apiBaseUrl),
      { credentials: 'include' },
    )
    if (!response.ok) return null
    const body = await response.json().catch(() => null) as PendingConfirmationResponse | null
    if (body?.failure?.code === 'recovery_timeout' && body.failure.message) {
      throw new RecoveryTimeout(body.failure.message)
    }
    const action = body?.pending_action
    if (!body?.session_id || !action?.call_id) return null
    return { sessionId: body.session_id, action, language: body.conversation_locale }
  }

  // 明确停止服务端任务，避免将用户停止误当成刷新。
  async stopSession(sessionId: string) {
    const response = await this.fetchImpl(apiUrl('/api/ai/chat/stop', this.apiBaseUrl), {
      method: 'POST', credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId }),
    })
    if (!response.ok) throw new ResumeStreamingHttpError(response.status, 'Could not stop session')
  }

  // 用于提交工具确认或拒绝。
  async confirmTool(params: {
    sessionId: string
    callId: string
    confirmed: boolean
    source: string
    feedback?: string
  }): Promise<ResumeToolConfirmationResponse> {
    const response = await this.fetchImpl(apiUrl('/api/ai/chat/confirm-tool', this.apiBaseUrl), {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: params.sessionId,
        call_id: params.callId,
        confirmed: params.confirmed,
        source: params.source,
        ...(params.feedback ? { feedback: params.feedback } : {}),
      }),
    })
    if (response.status === 409) throw new ResumeStreamingHttpError(409, 'Confirmation conflict')
    if (!response.ok) {
      const detail = await response.text()
      throw new Error(detail || `工具确认失败: ${response.status}`)
    }
    return await response.json().catch(() => ({})) as ResumeToolConfirmationResponse
  }

  // 用于恢复已记录确认结果但原 SSE 连接断开的 session。
  async resumePausedSession(sessionId: string): Promise<Record<string, unknown> | null> {
    const response = await this.fetchImpl(apiUrl('/api/ai/chat/resume-session', this.apiBaseUrl), {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId }),
    })
    if (response.status === 409) throw new ResumeStreamingHttpError(409, 'Confirmation conflict')
    if (response.status === 504) {
      const detail = (await response.json().catch(() => null))?.detail
      if (detail?.code === 'recovery_timeout' && typeof detail.message === 'string') {
        throw new RecoveryTimeout(detail.message)
      }
      throw new ResumeStreamingHttpError(504, 'Resume request timed out')
    }
    if (!response.ok) {
      const detail = await response.text()
      throw new Error(detail || `恢复 session 失败: ${response.status}`)
    }
    const body = await response.json()
    return body.resume_content && typeof body.resume_content === 'object'
      ? body.resume_content as Record<string, unknown>
      : null
  }

  // 用于发送一次 Resume Agent streaming HTTP 请求。
  private async postStream(request: ResumeStreamingRequest): Promise<Response> {
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      'X-Client-Request-ID': request.clientRequestId,
    }
    const response = await this.fetchImpl(apiUrl('/api/ai/chat/stream', this.apiBaseUrl), {
      method: 'POST',
      credentials: 'include',
      headers,
      body: JSON.stringify({
        message: request.message,
        locale: request.locale,
        resume_id: request.resumeId,
        chat_history: request.chatHistory,
        visible_modules: request.visibleModules,
        agent_type: request.agentType,
      }),
      signal: request.signal,
    })
    if (!response.ok) {
      if (response.status === 402) {
        const { detail } = await response.json()
        throw new ResumeStreamingHttpError(402, quotaMessage(detail))
      }
      throw new ResumeStreamingHttpError(response.status, `HTTP error! status: ${response.status}`)
    }
    return response
  }
}

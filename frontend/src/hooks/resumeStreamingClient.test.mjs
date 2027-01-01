// Tests the non-React Resume Agent streaming client session.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { registerHooks } from 'node:module'

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === '@/lib/httpClient') {
      return {
        shortCircuit: true,
        url: new URL('../lib/httpClient.ts', import.meta.url).href,
      }
    }
    if (specifier.endsWith('./streamingSseSession')) {
      return {
        shortCircuit: true,
        url: new URL('./streamingSseSession.ts', import.meta.url).href,
      }
    }
    if (specifier.endsWith('./streamingEventProtocol.ts')) {
      return {
        shortCircuit: true,
        url: new URL('./streamingEventProtocol.ts', import.meta.url).href,
      }
    }
    return nextResolve(specifier, context)
  },
})

const { ResumeStreamingClient } = await import('./resumeStreamingClient.ts')

// 用于构造带文本 SSE 内容的 fetch Response。
function streamResponse(text) {
  return {
    ok: true,
    status: 200,
    body: new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(text))
        controller.close()
      },
    }),
  }
}

test('streaming client parses SSE and reads the next cursor without resending the message', async () => {
  const requests = []
  const fetchImpl = async (url, init) => {
    requests.push({ url, ...init })
    if (requests.length === 1) {
      return streamResponse('id: sess_1:1\ndata: {"event_type":"text_delta","content":"先改"}\n')
    }
    return Response.json([{ event_id: 'sess_1:2', done: true }])
  }
  const client = new ResumeStreamingClient({
    apiBaseUrl: 'https://api.example.com',
    fallbackToolName: 'Tool call',
    fetchImpl,
  })
  const events = []

  for await (const event of client.stream({
    message: '优化',
    resumeId: 7,
    chatHistory: [],
    visibleModules: ['summary'],
    agentType: 'resume',
    clientRequestId: 'ai_test',
  })) {
    events.push(event)
  }

  assert.equal(events[0].protocolEvent?.type, 'text')
  assert.equal(events[1].data.done, true)
  assert.equal(requests.length, 2)
  assert.match(requests[1].url, /stream-events\?resume_id=7&cursor=sess_1%3A1$/)
  assert.equal(requests[1].method, 'GET')
  assert.equal(requests[1].body, undefined)
})

test('streaming client calls the default browser fetch with a window receiver', async () => {
  const originalFetch = globalThis.fetch
  const calls = []
  globalThis.fetch = async function fetchWithReceiverCheck(url, init) {
    if (this !== globalThis) {
      throw new TypeError('Illegal invocation')
    }
    calls.push({ url: String(url), init })
    return {
      ok: true,
      status: 200,
      async json() {
        return {
          session_id: 'sess_1',
          conversation_locale: 'en',
          pending_action: {
            call_id: 'call_1',
            tool_name: '优化要点',
            diff_summary: 'diff',
            diff_items: [],
          },
        }
      },
    }
  }
  try {
    const client = new ResumeStreamingClient({
      apiBaseUrl: 'https://api.example.com',
      fallbackToolName: 'Tool call',
    })

    const pending = await client.restorePendingConfirmation(7)

    assert.equal(pending.sessionId, 'sess_1')
    assert.equal(pending.language, 'en')
    assert.equal(calls.length, 1)
    assert.equal(calls[0].url, 'https://api.example.com/api/ai/chat/pending-confirmation?resume_id=7')
  } finally {
    globalThis.fetch = originalFetch
  }
})

// 模拟服务端已发布确认卡，但浏览器只收到工具开始事件的情况。
test('idle stream catches up without replaying a mutation or duplicating delayed events', { timeout: 2500 }, async () => {
  let live
  const requests = []
  const call = { event_id: 's:1', event_type: 'tool_call', call_id: 'c', tool_id: 'add_bullet' }
  const pending = { ...call, event_id: 's:2', event_type: 'tool_pending', tool_pending: true }
  const done = { event_id: 's:3', done: true, resume_content: { summary: 'Saved' } }
  const frame = data => new TextEncoder().encode('data: ' + JSON.stringify(data) + '\n\n')
  const client = new ResumeStreamingClient({
    fallbackToolName: 'Tool', idleMs: 15,
    async fetchImpl(url, init) {
      requests.push({ url, init })
      if (init.method === 'POST') return new Response(new ReadableStream({
        start(controller) { live = controller; live.enqueue(frame(call)) },
      }))
      if (requests.length === 2) return new Response(null, { status: 503 })
      return Response.json(url.endsWith('s%3A1') ? [pending] : [done])
    },
  })
  const ids = []
  for await (const event of client.stream({ message: 'Add it', resumeId: 7, locale: 'en' })) {
    ids.push(event.nextCursor)
    if (event.nextCursor === 's:2') live.enqueue(frame(pending))
    if (ids.length > 4) break
  }
  assert.deepEqual(ids, ['s:1', 's:2', 's:3'])
  assert.equal(requests.filter(r => r.init.method === 'POST').length, 1)
  assert.equal(JSON.parse(requests[0].init.body).locale, 'en')
})

// 新标签恢复旧会话时只能读取已有事件。
test('restored confirmation follows its original session without starting another run', async () => {
  const client = new ResumeStreamingClient({
    fallbackToolName: 'Tool',
    async fetchImpl(url, init) {
      assert.equal(init.method, 'GET')
      assert.match(url, /cursor=s%3A0$/)
      return Response.json([{ event_id: 's:2', done: true, resume_content: { saved: true } }])
    },
  })
  const stream = client.stream({ resumeId: 7, followSession: 's' })
  assert.equal((await stream.next()).value.data.resume_content.saved, true)
  await stream.return()
})

// 正常收到终帧时让浏览器读完 HTTP 响应，不提前取消请求。
test('a live terminal frame releases the stream without cancelling the response', async () => {
  let cancelled = false
  const client = new ResumeStreamingClient({
    fallbackToolName: 'Tool',
    async fetchImpl() {
      return new Response(new ReadableStream({
        start(controller) { controller.enqueue(new TextEncoder().encode('data: {"done":true}\n\n')) },
        cancel() { cancelled = true },
      }))
    },
  })
  const stream = client.stream({ resumeId: 7 })
  assert.equal((await stream.next()).value.data.done, true)
  await stream.return()
  assert.equal(cancelled, false)
})

// 补读耗尽后应明确报错，不能重新启动模型。
test('missing terminal event fails after bounded reads', async () => {
  const methods = []
  const client = new ResumeStreamingClient({
    fallbackToolName: 'Tool',
    async fetchImpl(url, init) {
      methods.push(init.method)
      if (init.method === 'GET') return Response.json([])
      return streamResponse('id: s:1\ndata: {"tool_confirmed":true,"call_id":"edit"}\n')
    },
  })
  const stream = client.stream({ resumeId: 7 })
  await stream.next()
  await assert.rejects(stream.next(), /interrupted/)
  assert.deepEqual(methods, ['POST', 'GET', 'GET', 'GET', 'GET'])
})

test('a stale confirmation is not a duplicate success', async () => {
  const client = new ResumeStreamingClient({
    fallbackToolName: 'Tool',
    fetchImpl: async () => Response.json({ detail: 'stale' }, { status: 409 }),
  })
  await assert.rejects(client.confirmTool({ sessionId: 's', callId: 'c', confirmed: true }), { status: 409 })
})

// 丢弃断开连接留下的半行，只消费回放中完整的失败终帧。
test('a broken read resumes from the saved tool without duplicating the edit', async () => {
  let calls = 0
  const client = new ResumeStreamingClient({
    fallbackToolName: 'Tool',
    async fetchImpl(url, init) {
      if (calls++) {
        assert.equal(init.method, 'GET')
        assert.match(url, /cursor=s%3A1$/)
        return Response.json([{ event_id: 's:2', done: true, error: 'interrupted' }])
      }
      return new Response(new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('id: s:1\ndata: {"tool_confirmed":true,"call_id":"c"}\n\ndata: {"done":'))
        },
        pull(controller) { controller.error(new TypeError('connection lost')) },
      }))
    },
  })
  const frames = []
  for await (const event of client.stream({ resumeId: 7 })) frames.push(event.data)
  assert.deepEqual(frames, [{ tool_confirmed: true, call_id: 'c' }, { event_id: 's:2', done: true, error: 'interrupted' }])
  assert.equal(calls, 2)
})

test('empty and partial reads keep the highest cursor and ignore stale or foreign events', async () => {
  const cursors = []
  const client = new ResumeStreamingClient({
    fallbackToolName: 'Tool',
    async fetchImpl(url, init) {
      if (init.method === 'POST') return streamResponse('id: s:2\ndata: {"content":"A"}\n')
      cursors.push(new URL(url, 'http://example.test').searchParams.get('cursor'))
      if (cursors.length === 1) return Response.json([])
      if (cursors.length === 2) return Response.json([
        { event_id: 's:4', content: 'B' }, { event_id: 's:3', content: 'old' },
        { event_id: 'other:5', done: true },
      ])
      return Response.json([{ event_id: 's:4', content: 'B' }, { event_id: 's:6', done: true }])
    },
  })
  const frames = await Array.fromAsync(client.stream({ resumeId: 7 }))
  assert.deepEqual(cursors, ['s:2', 's:2', 's:4'])
  assert.deepEqual(frames.map(f => f.nextCursor), ['s:2', 's:4', 's:6'])
  assert.equal(frames.at(-1).state.content, 'AB')
})

test('missing cursor or access failure stops immediately', async () => {
  for (const status of [0, 401, 403, 404]) {
    const methods = []
    const client = new ResumeStreamingClient({
      fallbackToolName: 'Tool',
      async fetchImpl(url, init) {
        methods.push(init.method)
        if (init.method === 'GET') return new Response(null, { status })
        return streamResponse(status ? 'id: s:1\ndata: {}\n' : 'data: {}\n')
      },
    })
    await assert.rejects(Array.fromAsync(client.stream({ resumeId: 7 })), status ? { status } : /interrupted/)
    assert.deepEqual(methods, status ? ['POST', 'GET'] : ['POST'])
  }
})

test('stopping during replay backoff cancels further reads', async () => {
  const controller = new AbortController()
  const methods = []
  const client = new ResumeStreamingClient({
    fallbackToolName: 'Tool',
    async fetchImpl(url, init) {
      methods.push(init.method)
      if (init.method === 'POST') return streamResponse('id: s:1\ndata: {}\n')
      setTimeout(() => controller.abort(), 10)
      return Response.json([])
    },
  })
  await Array.fromAsync(client.stream({ resumeId: 7, signal: controller.signal }))
  assert.deepEqual(methods, ['POST', 'GET'])
})

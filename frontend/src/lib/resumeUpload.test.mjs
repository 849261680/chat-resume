// Verify polling failures never resubmit a resume.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { resumeApi } from './api.ts'

test('retry only the job status after a disconnect and transient proxy failure', async t => {
  const job = { status: 'completed', resume_id: 12 }
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push([new URL(url).pathname, init.method ?? 'GET'])
    if (requests.length === 1) throw new TypeError('disconnected')
    if (requests.length === 2) return new Response(null, { status: 502 })
    return Response.json(job)
  })
  assert.deepEqual(await resumeApi.getResumeUploadJob('abc'), job)
  assert.deepEqual(requests, Array(3).fill(['/api/upload/resume-jobs/abc', 'GET']))
})

test('do not retry a missing job', async t => {
  const request = t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ detail: 'Upload job not found' }, { status: 404 }))
  await assert.rejects(resumeApi.getResumeUploadJob('missing'), /Upload job not found/)
  assert.equal(request.mock.callCount(), 1)
})

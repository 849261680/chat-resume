'use client'
// Public request form with a fixed server-side recipient.
import { useState, type FormEvent } from 'react'
import { useLocale } from 'next-intl'
import { apiFetch } from '@/lib/httpClient'

// Collect only a reply address and a plain text request.
export default function SupportForm({ refund, initialMessage = '' }: { refund: boolean, initialMessage?: string }) {
  const zh = useLocale() === 'zh'
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')

  // Keep the draft intact when delivery fails.
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const data = Object.fromEntries(new FormData(form))
    setBusy(true)
    setStatus('')
    try {
      const response = await apiFetch('/api/auth/support', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
      })
      if (response.status === 429) return setStatus(zh ? '提交过于频繁，请稍后重试。' : 'Too many requests. Please try later.')
      if (!response.ok) throw new Error()
      const { sent, ticket_id } = await response.json()
      if (sent !== true) throw new Error()
      form.reset()
      const receipt = ticket_id ? (zh ? ' 请保存申请编号 ' : ' Save your reference ') + ticket_id : ''
      setStatus((zh ? '申请已提交，请留意邮箱。' : 'Request submitted. Watch your email for a reply.') + receipt)
    } catch {
      setStatus(zh ? '未能确认提交，请稍后重试。' : 'Could not confirm submission. Please try again later.')
    } finally {
      setBusy(false)
    }
  }

  return <form onSubmit={submit} className="my-6 grid gap-5 rounded-2xl border border-slate-200 p-6">
    <label>{zh ? '问题类型' : 'Topic'}
      <select name="category" className="input mt-2" defaultValue={refund ? 'refund' : 'feedback'}>
        <option value="feedback">{zh ? '问题反馈' : 'Feedback'}</option>
        <option value="refund">{zh ? '退款申请' : 'Refund request'}</option>
        <option value="privacy">{zh ? '隐私请求或投诉' : 'Privacy request or complaint'}</option>
      </select>
    </label>
    <label>{zh ? '联系邮箱' : 'Contact email'}
      <input required className="input mt-2" type="email" name="email" autoComplete="email" maxLength={254} />
    </label>
    <label>{zh ? '问题描述' : 'Message'}
      <textarea className="input mt-2 min-h-32" name="message" defaultValue={initialMessage} required maxLength={2000} />
    </label>
    <p className="text-sm text-slate-600">{zh ? '请勿发送密码、验证码、完整银行卡号或简历。' :
      'Do not include passwords, verification codes, full card numbers or resumes.'}</p>
    <button className="btn-primary" disabled={busy}>{zh ? '提交申请' : 'Submit request'}</button>
    <p role="status">{status}</p>
  </form>
}

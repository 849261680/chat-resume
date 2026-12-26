'use client'
// Account erasure requires a fresh credential and explicit confirmation.
import { useState } from 'react'
import { useLocale } from 'next-intl'
import { Link } from '@/i18n/navigation'
import { apiFetch } from '@/lib/httpClient'

// Keep destructive controls collapsed until requested.
export default function DeleteAccount({ hasPassword }: { hasPassword: boolean }) {
  const locale = useLocale()
  const zh = locale === 'zh'
  const [credential, setCredential] = useState('')
  const [confirmation, setConfirmation] = useState('')
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)

  // Report the reason for a block without treating a failed request as a deletion.
  async function perform(sendCode: boolean) {
    setBusy(true)
    setStatus('')
    try {
      const path = sendCode ? '/api/auth/deletion-code' : '/api/auth/delete-account'
      const response = await apiFetch(path, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: sendCode ? undefined : JSON.stringify({ confirmation, credential }),
      })
      const result = await response.json()
      if (result.detail === 'subscription_unresolved') return setStatus(zh ?
        '请先取消订阅。若有待确认的 PayPal 订单或无法取消，请联系客服。' :
        'Cancel your subscription first. Contact support about pending PayPal orders or cancellation issues.')
      if (result.detail === 'upload_in_progress') return setStatus(zh ? '上传处理中，请稍后重试。' : 'Wait for uploads to finish.')
      if (response.status === 403) return setStatus(zh ? '密码错误或验证码无效。' : 'Incorrect password or invalid code.')
      if (response.status === 429) return setStatus(zh ? '操作频繁，请稍后重试。' : 'Too many attempts. Please try later.')
      if (!response.ok) throw new Error()
      if (result.sent) return setStatus(zh ? '验证码已发送，10 分钟内有效。' : 'Check your email. The code expires in 10 minutes.')
      if (!result.deleted) throw new Error()
      window.localStorage.removeItem('auth_user')
      window.sessionStorage.clear()
      window.location.replace('/' + locale + '/login')
    } catch {
      setStatus(zh ? '无法确认操作结果，请稍后重试或联系客服。' : 'Could not confirm the result. Try later or contact support.')
    } finally {
      setBusy(false)
    }
  }

  return <details className="my-8 rounded-2xl border border-red-200 p-6">
    <summary className="cursor-pointer font-semibold text-red-700">{zh ? '注销账号' : 'Delete account'}</summary>
    <div className="mt-4 grid gap-4 text-sm">
      <p>{zh ? '注销会永久移除简历、聊天、岗位和面试记录，并退出所有设备。请先导出资料、取消订阅。必要交易记录可能保留，备份会滚动过期。' :
        'Permanently remove resumes, chats, jobs and interviews and sign out everywhere. Export your data and cancel subscriptions first. Necessary transaction records may remain and backups expire on rotation.'}</p>
      {!hasPassword && <button type="button" disabled={busy} onClick={() => perform(true)} className="text-left text-blue-700">
        {zh ? '发送注销验证码' : 'Email me a deletion code'}
      </button>}
      <label htmlFor="delete-credential">{hasPassword ? (zh ? '当前密码' : 'Current password') : (zh ? '邮箱验证码' : 'Email code')}</label>
      <input className="input" id="delete-credential" type="password" autoComplete={hasPassword ? 'current-password' : 'one-time-code'}
        value={credential} onChange={event => setCredential(event.target.value)} />
      <label htmlFor="delete-confirm">{zh ? '输入 DELETE 确认无法撤销' : 'Type DELETE to confirm. This cannot be undone.'}</label>
      <input className="input" id="delete-confirm" autoComplete="off" value={confirmation} onChange={event => setConfirmation(event.target.value)} />
      <p role="status">{status}</p>
      <div className="flex items-center gap-5">
        <button type="button" className="rounded-full bg-red-700 px-5 py-3 text-white disabled:opacity-40"
          disabled={busy || !credential || confirmation !== 'DELETE'} onClick={() => perform(false)}>
          {zh ? '永久注销' : 'Permanently delete'}
        </button>
        <Link className="text-blue-700" href="/support">{zh ? '联系客服' : 'Contact support'}</Link>
      </div>
    </div>
  </details>
}

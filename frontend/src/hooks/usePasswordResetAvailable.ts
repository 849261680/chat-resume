// 发信不可用或状态未知时不展示找回表单。
import { useEffect, useState } from 'react'
import { apiFetch } from '@/lib/httpClient'

// 登录和重置页面共用服务端开关。
export function usePasswordResetAvailable() {
  const [available, setAvailable] = useState<boolean | null>(null)
  useEffect(() => {
    apiFetch('/api/auth/password-reset-status', { cache: 'no-store' })
      .then(async response => response.ok && (await response.json()).available === true)
      .then(setAvailable)
      .catch(() => setAvailable(false))
  }, [])
  return available
}

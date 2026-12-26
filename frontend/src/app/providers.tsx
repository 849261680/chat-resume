'use client'
// 用于提供 app/providers.tsx 模块。

import { useEffect, useRef, useState } from 'react'
import { useTranslations } from 'next-intl'
import { Link } from '@/i18n/navigation'
import { Toaster } from 'react-hot-toast'
import { AuthProvider } from '@/lib/auth'

// 模态提示保留原页面和未保存内容，主动选择后才进入结账流程。
function QuotaDialog() {
  const dialog = useRef<HTMLDialogElement>(null)
  const [code, setCode] = useState('')
  const t = useTranslations('dashboard.quota')

  useEffect(() => {
    // 只展示已定义的配额错误，普通权限错误沿用原处理。
    function show(event: Event) {
      const { detail } = event as CustomEvent<{ code: string, message: string }>
      if (!t.has(detail.code)) return
      detail.message = t(detail.code)
      setCode(detail.code)
      dialog.current?.showModal()
    }
    window.addEventListener('billing-quota', show)
    return () => window.removeEventListener('billing-quota', show)
  }, [t])

  return (
    <dialog ref={dialog} aria-labelledby="quota-title" aria-describedby="quota-body"
      className="m-auto w-[min(92vw,26rem)] rounded-2xl bg-white p-6 shadow-xl backdrop:bg-black/40">
      <h2 id="quota-title" className="text-xl font-semibold">{t('title')}</h2>
      <p id="quota-body" className="my-4 leading-6 text-gray-700">{code && t(code)}</p>
      <div className="flex flex-wrap items-center justify-end gap-4">
        <button type="button" className="py-2" onClick={() => dialog.current?.close()}>
          {t(code === 'plus_ai' ? 'close' : 'dismiss')}
        </button>
        {code !== 'plus_ai' && (
          <Link href="/settings?upgrade=1" onClick={() => dialog.current?.close()}
            className="rounded-full bg-blue-700 px-5 py-2 text-white">{t('upgrade')}</Link>
        )}
      </div>
    </dialog>
  )
}

// 用于渲染 Providers 组件。
export default function Providers({ children }: { children: React.ReactNode }) {
  return (
    <AuthProvider>
      {children}
      <QuotaDialog />
      <Toaster
        position="top-right"
        toastOptions={{
          duration: 4000,
          style: {
            background: '#fff',
            color: '#374151',
            boxShadow: '0 10px 15px -3px rgba(0, 0, 0, 0.1), 0 4px 6px -2px rgba(0, 0, 0, 0.05)',
            border: '1px solid #e5e7eb',
            borderRadius: '0.75rem',
          },
          success: {
            iconTheme: {
              primary: '#10b981',
              secondary: '#fff',
            },
          },
          error: {
            iconTheme: {
              primary: '#ef4444',
              secondary: '#fff',
            },
          },
        }}
      />
    </AuthProvider>
  )
}

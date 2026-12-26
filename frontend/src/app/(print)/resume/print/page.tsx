// 用于提供 app/(print)/resume/print/page.tsx 模块。
import { NextIntlClientProvider } from 'next-intl'
import { getMessages, getTranslations } from 'next-intl/server'
import ResumePrintClient from './ResumePrintClient'

export const dynamic = 'force-dynamic'

interface PageProps {
  searchParams?: Promise<{
    locale?: string
    data?: string
    payloadKey?: string
  }>
}

// 用于渲染 ResumePrintPage 组件。
export default async function ResumePrintPage({ searchParams }: PageProps) {
  const resolvedSearchParams = await searchParams

  const locale = resolvedSearchParams?.locale === 'en' ? 'en' : 'zh'
  const t = await getTranslations({ locale, namespace: 'resume.preview' })
  return (
    <NextIntlClientProvider locale={locale} messages={await getMessages({ locale })}>
    <ResumePrintClient
      data={resolvedSearchParams?.data}
      invalidPrintDataText={t('invalidPrintData')}
      payloadKey={resolvedSearchParams?.payloadKey}
    />
    </NextIntlClientProvider>
  )
}

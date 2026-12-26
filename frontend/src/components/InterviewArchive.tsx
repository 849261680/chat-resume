'use client'
// Read existing transcripts and reports without initializing voice or booking a session.
import { useEffect, useState } from 'react'
import { useLocale } from 'next-intl'
import { Link } from '@/i18n/navigation'
import { resumeApi, type InterviewSession, type InterviewSessionSummary } from '@/lib/api'

// A direct historical link selects an existing session only.
export default function InterviewArchive() {
  const zh = useLocale() === 'zh'
  const [rows, setRows] = useState<InterviewSessionSummary[]>()
  const [record, setRecord] = useState<InterviewSession>()
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    const id = Number(new URLSearchParams(window.location.search).get('session'))
    const load = id ? resumeApi.getInterviewSession(id).then(data => setRecord(data.session))
      : resumeApi.listInterviewSessions().then(setRows)
    void load.catch(() => setFailed(true))
  }, [])
  return <main className="mx-auto max-w-3xl space-y-5 p-8">
    <Link href="/resumes" className="text-blue-700">{zh ? '返回简历' : 'Back to resumes'}</Link>
    <h1 className="text-xl font-semibold">{zh ? '面试历史 · 暂停新面试' : 'Interview history · New sessions paused'}</h1>
    {failed && <p role="alert">{zh ? '无法读取记录，请刷新重试。' : 'Unable to load history. Refresh to retry.'}</p>}
    {rows?.length === 0 && <p>{zh ? '暂无记录' : 'No previous sessions'}</p>}
    {rows?.map(row => <a className="block rounded-lg border p-4" key={row.id} href={'?session=' + row.id}>
      #{row.id} {row.target_title} {row.target_company} {row.started_at}
    </a>)}
    {record && <Link className="block text-blue-700" href="/interviews">{zh ? '全部记录' : 'All sessions'}</Link>}
    {record?.turns.map(turn => <section key={turn.id}><h2>{turn.question}</h2><p>{turn.answer}</p></section>)}
    {record?.report_data && <pre className="whitespace-pre-wrap break-words">{JSON.stringify(record.report_data, null, 2)}</pre>}
  </main>
}

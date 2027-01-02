'use client'
// 用于提供 app/[locale]/resumes/page.tsx 模块。

import { motion } from 'framer-motion'
import { useEffect, useState, useRef } from 'react'
import { useAuth } from '@/lib/auth'
import { useRouter } from '@/i18n/navigation'
import { resumeApi, type ResumeContent } from '@/lib/api'
import { formatApiErrorMessage } from '@/lib/apiErrors'
import { buildModuleConfig, deserializeLayoutConfig } from '@/lib/resumeLayoutConfig'
import toast from 'react-hot-toast'
import { Link } from '@/i18n/navigation'
import { useEntitlements } from '@/hooks/useEntitlements'
import MainNavigation from '@/components/layout/MainNavigation'
import PaginatedResumePreview from '@/components/preview/PaginatedResumePreview'
import { downloadResume } from '@/lib/downloadResume'
import { useLocale, useTranslations } from 'next-intl'
import {
  ArrowRightIcon,
  ArrowUpTrayIcon,
  ChevronDownIcon,
  DocumentTextIcon,
  ClockIcon,
  EllipsisVerticalIcon,
  MagnifyingGlassIcon,
  PlusIcon,
  ClipboardDocumentListIcon,
} from '@heroicons/react/24/outline'

interface Resume {
  progress?: 'optimized' | 'analyzed' | 'target' | 'draft'
  id: number
  title: string
  original_filename?: string
  owner_id?: number
  created_at: string
  updated_at?: string
  target_company?: string
  target_title?: string
  layout_config?: Record<string, unknown> | null
  preview_content?: Partial<ResumeContent>
}

const UPLOAD_JOB_POLL_INTERVAL_MS = 1500
const UPLOAD_JOB_TIMEOUT_MS = 120000
const LIST_BLUE = '#2563eb'
const LIST_BLUE_HOVER = '#1d4ed8'
const LIST_BLUE_BG = '#eff6ff'
const LIST_TEXT = '#111827'
const LIST_MUTED = '#6b7280'
const LIST_FAINT = '#9ca3af'
const LIST_BORDER = 'rgba(0,0,0,0.14)'
const LIST_SOFT_BORDER = 'rgba(0,0,0,0.08)'

type ResumeStatusFilter = 'all' | 'target' | 'analyzed' | 'optimized' | 'draft'
type ResumeSortOrder = 'recent' | 'oldest'

// 用于解析后端时间，SQLite 返回的无时区时间按 UTC 处理。
function parseApiTimestamp(dateString: string) {
  const normalized = dateString.includes('T') ? dateString : dateString.replace(' ', 'T')
  const hasTimezone = /(?:Z|[+-]\d{2}:?\d{2})$/.test(normalized)
  const timestamp = new Date(hasTimezone ? normalized : `${normalized}Z`).getTime()
  return Number.isNaN(timestamp) ? null : timestamp
}

// 用于等待当前数据。
function sleep(ms: number) {
  return new Promise(resolve => window.setTimeout(resolve, ms))
}

// 用于生成简历列表卡片的状态标签。
function getResumeCardStatus(resume: Resume, t: ReturnType<typeof useTranslations>) {
  if (resume.progress && resume.progress !== 'draft') {
    return {
      label: t(resume.progress === 'optimized' ? 'cardStatusOptimized' : resume.progress === 'analyzed' ? 'cardStatusAnalyzed' : 'cardStatusTarget'),
      backgroundColor: LIST_BLUE_BG,
      color: '#1e40af',
    }
  }

  return {
    label: t('cardStatusDraft'),
    backgroundColor: '#f9fafb',
    color: LIST_FAINT,
  }
}

// 用于读取简历卡片副标题。
function getResumeSubtitle(resume: Resume, t: ReturnType<typeof useTranslations>) {
  const targetParts = [resume.target_company, resume.target_title].filter(Boolean)
  if (targetParts.length > 0) return targetParts.join(' · ')
  return resume.target_title || resume.original_filename || t('cardUntargeted')
}

// 用于渲染简历卡片的主标题和副标题。
function ResumeCardTitleBlock({ resume, t }: { resume: Resume; t: ReturnType<typeof useTranslations> }) {
  return (
    <div className="min-w-0">
      <h2 className="truncate text-sm font-medium" style={{ color: LIST_TEXT }}>{getResumeSubtitle(resume, t)}</h2>
      <p className="mt-0.5 truncate text-xs" style={{ color: LIST_MUTED }}>{resume.title}</p>
    </div>
  )
}

// 用于格式化列表卡片的修改时间。
function formatResumeModifiedAt(dateString: string | undefined, t: ReturnType<typeof useTranslations>) {
  if (!dateString) return t('recentlyModified')
  const modifiedAt = parseApiTimestamp(dateString)
  if (modifiedAt === null) return t('recentlyModified')

  const elapsedMs = Math.max(0, Date.now() - modifiedAt)
  const elapsedMinutes = Math.floor(elapsedMs / 60000)
  if (elapsedMinutes < 1) return t('recentlyModified')
  if (elapsedMinutes < 60) {
    return t('modifiedMinutesAgo', { count: elapsedMinutes })
  }
  const elapsedHours = Math.floor(elapsedMinutes / 60)
  if (elapsedHours < 24) {
    return t('modifiedHoursAgo', { count: elapsedHours })
  }
  if (elapsedHours < 48) return t('modifiedYesterday')
  const elapsedDays = Math.floor(elapsedHours / 24)
  return t('modifiedDaysAgo', { count: elapsedDays })
}

// 简历卡片预览，优先展示真实简历内容。
function ResumeCardPreview({
  resume,
  status,
  t,
}: {
  resume: Resume
  status: { label: string; backgroundColor: string; color: string }
  t: ReturnType<typeof useTranslations>
}) {
  const layoutConfig = deserializeLayoutConfig(resume.layout_config)
  const moduleOrder = buildModuleConfig(layoutConfig.moduleOrder, layoutConfig.visibleModules)

  return (
    <div className="relative h-[192px] overflow-hidden border-b" style={{ backgroundColor: '#fafbff', borderColor: LIST_SOFT_BORDER }}>
      <span
        className="absolute right-2.5 top-2.5 z-10 rounded px-1.5 py-0.5 text-[10px] font-medium"
        style={{ backgroundColor: status.backgroundColor, color: status.color, border: status.color === LIST_FAINT ? `1px solid ${LIST_BORDER}` : 'none' }}
      >
        {status.label}
      </span>
      {resume.preview_content ? (
        <div className="pointer-events-none h-full select-none">
          <PaginatedResumePreview
            thumbnail
            content={resume.preview_content as ResumeContent}
            moduleOrder={moduleOrder}
            spacingScale={layoutConfig.spacingScale}
            templateStyle={layoutConfig.templateStyle}
            viewportPadding={0}
          />
        </div>
      ) : (
        <FallbackResumePreview t={t} />
      )}
    </div>
  )
}

// 无预览内容时展示轻量占位。
function FallbackResumePreview({ t }: { t: ReturnType<typeof useTranslations> }) {
  const skillWidths = ['36px', '48px', '28px', '40px']
  return (
    <div className="px-4 pb-3 pt-4">
      <div className="mb-0.5 truncate text-center text-[13px] font-medium" style={{ color: LIST_TEXT }}>
        {t('previewLoading')}
      </div>
      <FallbackSection label={t('previewEducation')} lineWidths={['80%', '60%']} />
      <FallbackSection label={t('previewExperience')} lineWidths={['100%', '80%', '100%']} />
      <div className="mt-2 text-[9px] font-medium uppercase tracking-wide" style={{ color: LIST_FAINT }}>
        {t('previewSkills')}
      </div>
      <div className="mt-1.5 flex flex-wrap gap-1">
        {skillWidths.map(width => (
          <span key={width} className="h-3.5 rounded-[3px]" style={{ width, backgroundColor: LIST_SOFT_BORDER }} />
        ))}
      </div>
    </div>
  )
}

// 用于渲染无预览内容时的小节线条。
function FallbackSection({ label, lineWidths }: { label: string; lineWidths: string[] }) {
  return (
    <div className="mt-2">
      <div className="mb-1.5 text-[9px] font-medium uppercase tracking-wide" style={{ color: LIST_FAINT }}>{label}</div>
      <div className="space-y-1">
        {lineWidths.map((width, index) => (
          <div key={`${label}-${width}-${index}`} className={index === 0 ? 'h-1 rounded-sm' : 'h-[3px] rounded-sm'} style={{ width, backgroundColor: LIST_SOFT_BORDER }} />
        ))}
      </div>
    </div>
  )
}

// 用于判断简历是否匹配搜索词。
function resumeMatchesQuery(resume: Resume, query: string) {
  const normalizedQuery = query.trim().toLowerCase()
  if (!normalizedQuery) return true

  return [
    resume.title,
    resume.target_title,
    resume.target_company,
    resume.original_filename,
  ].some(value => value?.toLowerCase().includes(normalizedQuery))
}

// 用于生成复制简历的新标题。
function buildDuplicateResumeTitle(title: string, resumes: Resume[]) {
  const baseTitle = title.replace(/-\d+$/, '')
  const nextNumber = resumes.reduce((max, resume) => {
    if (resume.title === baseTitle) return Math.max(max, 1)
    const match = resume.title.match(new RegExp(`^${escapeRegExp(baseTitle)}-(\\d+)$`))
    return match ? Math.max(max, Number(match[1])) : max
  }, 1) + 1
  return `${baseTitle}-${nextNumber}`
}

// 用于转义标题里的正则特殊字符。
function escapeRegExp(value: string) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

// 用于判断简历是否符合状态筛选。
function resumeMatchesStatus(resume: Resume, filter: ResumeStatusFilter) {
  if (filter === 'all') return true
  return filter === (resume.progress ?? 'draft')
}

// 用于给简历排序提供稳定修改时间。
function getResumeSortTimestamp(resume: Resume) {
  return parseApiTimestamp(resume.updated_at || resume.created_at) ?? resume.id
}

// 用于组合搜索、状态筛选和修改时间排序。
function getVisibleResumes(
  resumes: Resume[],
  query: string,
  statusFilter: ResumeStatusFilter,
  sortOrder: ResumeSortOrder,
) {
  return resumes
    .filter(resume => resumeMatchesQuery(resume, query))
    .filter(resume => resumeMatchesStatus(resume, statusFilter))
    .sort((left, right) => {
      const leftTime = getResumeSortTimestamp(left)
      const rightTime = getResumeSortTimestamp(right)
      return sortOrder === 'recent' ? rightTime - leftTime : leftTime - rightTime
    })
}

// 简历中心主页，展示用户所有简历
export default function ResumesPage() {
  const { isAuthenticated, isLoading } = useAuth()
  const { plan, entitlements, failed, retry } = useEntitlements()
  const router = useRouter()
  const [mounted, setMounted] = useState(false)
  const [uploadPhase, setUploadPhase] = useState<'uploadStart' | 'uploadParsing' | null>(null)
  const [partial, setPartial] = useState<{ file: File; job: string; id: number } | null>(null)
  const uploadLoading = uploadPhase !== null
  const [resumes, setResumes] = useState<Resume[]>([])
  const [resumesLoading, setResumesLoading] = useState(true)
  const [creating, setCreating] = useState(false)
  const [resumeSearchQuery, setResumeSearchQuery] = useState('')
  const [resumeStatusFilter, setResumeStatusFilter] = useState<ResumeStatusFilter>('all')
  const [resumeSortOrder, setResumeSortOrder] = useState<ResumeSortOrder>('recent')
  const [openResumeActionsId, setOpenResumeActionsId] = useState<number | null>(null)
  const [duplicatingResumeId, setDuplicatingResumeId] = useState<number | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const locale = useLocale()
  const editor = useTranslations('resume.editor')
  const [exporting, setExporting] = useState(false)

  // Download the saved version and replace the pending toast on failure.
  async function exportCard(resume: Resume) {
    if (exporting) return
    setExporting(true)
    const id = toast.loading(editor('exporting'))
    try {
      const layout = deserializeLayoutConfig(resume.layout_config)
      await downloadResume(resume.id, layout, locale)
      toast.success(editor('exportSuccess'), { id })
    } catch {
      toast.error(editor('exportError'), { id })
    } finally {
      setExporting(false)
    }
  }

  const t = useTranslations('resume.center')
  const common = useTranslations('common')
  const duplicateResumeCopy = t('duplicateResumeAction')
  const duplicatingResumeCopy = t('duplicatingResumeAction')
  const duplicateResumeStartCopy = t('duplicateResumeStart')
  const duplicateResumeDoneCopy = t('duplicateResumeDone')
  const duplicateResumeFailedCopy = t('duplicateResumeFailed')
  const filteredResumes = getVisibleResumes(resumes, resumeSearchQuery, resumeStatusFilter, resumeSortOrder)
  const allowance = entitlements?.resumes

  useEffect(() => { setMounted(true) }, [])

  useEffect(() => {
    if (mounted && !isLoading && !isAuthenticated) router.push('/login')
  }, [mounted, isLoading, isAuthenticated, router])

  // 用于请求简历。
  const fetchResumes = async () => {
    if (!isAuthenticated) return
    try {
      setResumesLoading(true)
      setResumes(await resumeApi.getResumes())
    } catch {
      toast.error(t('fetchError'))
    } finally {
      setResumesLoading(false)
    }
  }

  useEffect(() => {
    if (mounted && isAuthenticated) fetchResumes()
  }, [mounted, isAuthenticated])

  // 用于等待foruploadjob。
  const waitForUploadJob = async (jobId: string) => {
    const startedAt = Date.now()
    while (Date.now() - startedAt < UPLOAD_JOB_TIMEOUT_MS) {
      const job = await resumeApi.getResumeUploadJob(jobId)
      if (job.status === 'completed' || job.status === 'partial') {
        if (!job.resume_id) {
          throw new Error(t('parseMissingId'))
        }
        return { id: job.resume_id, partial: job.status === 'partial' }
      }
      if (job.status === 'failed') {
        if (job.error === 'upload_no_text') throw new Error(t('noText'))
        if (job.error === 'upload_interrupted') throw new Error(t('interrupted'))
        throw new Error(t('parseFailed'))
      }
      await sleep(UPLOAD_JOB_POLL_INTERVAL_MS)
    }
    throw new Error(t('parseTimeout'))
  }

  // 用于处理fileupload。
  const handleFileUpload = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]
    if (!file) return
    const allowedTypes = ['application/pdf', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'text/plain']
    if (!/\.(pdf|docx|txt)$/i.test(file.name) || (file.type && !allowedTypes.includes(file.type))) {
      toast.error(t('uploadTypeError'))
      return
    }
    if (file.size > 5 * 1024 * 1024) {
      toast.error(t('uploadSizeError'))
      return
    }
    setPartial(null)
    await parseFile(file)
  }

  // 原文件仅保留在当前页面，重试只更新未编辑的同一份草稿。
  const parseFile = async (file: File, retryId?: string) => {
    setUploadPhase('uploadStart')
    try {
      const job = await resumeApi.uploadResume(file, retryId)
      setUploadPhase('uploadParsing')
      const result = await waitForUploadJob(job.job_id)
      if (result.partial) {
        setPartial({ file, job: job.job_id, id: result.id })
        return
      }
      setPartial(null)
      const resumeId = result.id
      toast.success(t('uploadDone'), { id: 'upload' })
      router.push(`/resume/${resumeId}/edit?firstRun=1`)
    } catch (error) {
      toast.error(formatApiErrorMessage(
        error,
        { activeSubscriptionRequired: common('errors.activeSubscriptionRequired') },
        t('uploadFailed'),
      ), { id: 'upload' })
    } finally {
      setUploadPhase(null)
      if (fileInputRef.current) fileInputRef.current.value = ''
    }
  }

  // 用于处理delete简历。
  const handleDeleteResume = async (resumeId: number, title: string) => {
    if (!confirm(t('deleteConfirm', { title }))) return
    try {
      toast.loading(t('deleteStart'), { id: 'delete' })
      await resumeApi.deleteResume(resumeId)
      setResumes(prev => prev.filter(r => r.id !== resumeId))
      toast.success(t('deleteDone'), { id: 'delete' })
    } catch (error) {
      toast.error(formatApiErrorMessage(error, {}, t('deleteFailed')), { id: 'delete' })
    }
  }

  // 用于复制出一份新的完整简历。
  const handleDuplicateResume = async (sourceResume: Resume) => {
    setDuplicatingResumeId(sourceResume.id)
    try {
      toast.loading(duplicateResumeStartCopy, { id: 'duplicate-resume' })
      const resume = await resumeApi.getResume(sourceResume.id)
      const duplicated = await resumeApi.createResume({
        title: buildDuplicateResumeTitle(resume.title, resumes),
        content: resume.content,
        layout_config: resume.layout_config,
        original_filename: resume.original_filename,
      })
      setOpenResumeActionsId(null)
      toast.success(duplicateResumeDoneCopy, { id: 'duplicate-resume' })
      router.push(`/resume/${duplicated.id}/edit`)
    } catch (error) {
      toast.error(formatApiErrorMessage(error, {}, duplicateResumeFailedCopy), { id: 'duplicate-resume' })
    } finally {
      setDuplicatingResumeId(null)
    }
  }

  // 用于处理confirmcreate。
  const handleConfirmCreate = async () => {
    setCreating(true)
    try {
      toast.loading(t('createStart'), { id: 'create' })
      const emptyResumeContent = {
        job_application: { target_company: '', target_title: '', jd_text: '', strategy: '' },
        personal_info: { name: '', email: '', phone: '', position: '', github: '' },
        education: [], work_experience: [], skills: [], projects: [], open_source: []
      }
      const newResume = await resumeApi.createResume({ title: t('untitled'), content: emptyResumeContent })
      toast.success(t('createDone'), { id: 'create' })
      router.push(`/resume/${newResume.id}/edit`)
    } catch (error) {
      toast.error(formatApiErrorMessage(error, {}, t('createFailed')), { id: 'create' })
    } finally {
      setCreating(false)
    }
  }

  if (!mounted || isLoading || !isAuthenticated) {
    return (
      <div className="min-h-screen flex items-center justify-center" style={{ backgroundColor: '#ffffff' }}>
        <div
          className="w-12 h-12 rounded-full border-2 border-transparent animate-spin"
          style={{ borderTopColor: '#0052ff', borderRightColor: '#0052ff' }}
        />
      </div>
    )
  }

  return (
    <div className="min-h-screen" style={{ backgroundColor: '#f9fafb' }}>
      {openResumeActionsId !== null && (
        <div className="fixed inset-0 z-[9]" onClick={() => setOpenResumeActionsId(null)} />
      )}
      <input
        ref={fileInputRef}
        type="file"
        accept=".pdf,.docx,.txt"
        onChange={handleFileUpload}
        className="hidden"
      />
      <MainNavigation plan={plan} />
      <div className="flex min-h-[calc(100vh-56px)]">
        <aside
          className="hidden w-[220px] shrink-0 border-r bg-white px-3 py-5 md:flex md:flex-col"
          style={{ borderColor: LIST_SOFT_BORDER }}
        >
          <div className="space-y-5">
            <div>
              <p className="mb-1 px-2 text-[11px] font-medium uppercase tracking-wider" style={{ color: LIST_FAINT }}>{t('sidebarResume')}</p>
              <div className="space-y-1">
                <div className="flex items-center gap-2 rounded-lg px-2 py-1.5 text-[13.5px] font-medium" style={{ backgroundColor: LIST_BLUE_BG, color: '#1e40af' }}>
                  <DocumentTextIcon className="h-4 w-4" />
                  <span>{t('sidebarMyResumes')}</span>
                </div>
              </div>
            </div>

          </div>

          {plan === 'free' && (
            <div className="mt-auto rounded-xl border p-3.5" style={{ borderColor: LIST_BORDER, backgroundColor: '#f9fafb' }}>
              <p className="text-[13px] font-medium" style={{ color: LIST_TEXT }}>{t('upgradeTitle')}</p>
              <p className="mt-1 text-xs leading-5" style={{ color: LIST_MUTED }}>{t('upgradeDescription')}</p>
              <Link
                href="/pricing"
                className="mt-2.5 inline-flex h-8 w-full items-center justify-center rounded-lg text-xs font-medium text-white"
                style={{ backgroundColor: LIST_BLUE }}
              >
                {t('upgradeAction')}
              </Link>
            </div>
          )}
          {failed && <button type="button" className="mt-auto text-sm text-blue-700 underline" onClick={retry}>{common('errors.planRetry')}</button>}
        </aside>

      <main className="flex-1 overflow-y-auto px-8 py-7" style={{ backgroundColor: '#f9fafb' }}>
        {partial && !uploadPhase && (
          <div role="alert" className="mb-5 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm">
            <p>{t('partialUpload')}</p>
            <div className="mt-3 flex gap-4 font-semibold">
              <button onClick={() => void parseFile(partial.file, partial.job)}>{t('retryParse')}</button>
              <button onClick={() => router.push('/resume/' + partial.id + '/edit')}>{t('editPartial')}</button>
            </div>
          </div>
        )}
        {uploadPhase && (
          <div role="status" className="sticky top-0 z-10 mb-4 rounded-lg bg-blue-50 px-4 py-3 text-sm text-blue-900">
            {t(uploadPhase)}
          </div>
        )}
        {resumesLoading ? (
          <div className="flex justify-center items-center py-20">
            <div
              className="w-8 h-8 rounded-full border-2 border-transparent animate-spin"
              style={{ borderTopColor: '#0052ff', borderRightColor: '#0052ff' }}
            />
            <span className="ml-3 text-base" style={{ color: '#5b616e' }}>{t('loading')}</span>
          </div>
        ) : resumes.length === 0 ? (
          <motion.div
            initial={{ opacity: 0, y: 16 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.5 }}
            className="mx-auto max-w-[760px] py-8"
          >
            <div className="mb-9">
              <h1 className="text-2xl font-semibold tracking-tight" style={{ color: '#0a0b0d' }}>
                {t('emptyCreateHeading')}
              </h1>
              <p className="mt-3 text-base" style={{ color: '#5b616e' }}>
                {t('emptyCreateSubheading')}
              </p>
            </div>

            <div className="grid gap-4 md:grid-cols-2">
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                disabled={uploadLoading || creating}
                aria-label={t('upload')}
                className="group flex min-h-[240px] flex-col rounded-2xl border bg-white p-7 text-left transition-all disabled:opacity-50"
                style={{ borderColor: 'rgba(91,97,110,0.2)' }}
                onMouseEnter={e => { if (!uploadLoading) { e.currentTarget.style.borderColor = '#0052ff'; e.currentTarget.style.boxShadow = '0 16px 42px rgba(15,23,42,0.08)' } }}
                onMouseLeave={e => { e.currentTarget.style.borderColor = 'rgba(91,97,110,0.2)'; e.currentTarget.style.boxShadow = 'none' }}
              >
                <span className="flex h-11 w-11 items-center justify-center rounded-lg" style={{ backgroundColor: '#f7f8fa', color: '#0052ff' }}>
                  <ArrowUpTrayIcon className="h-5 w-5" />
                </span>
                <span className="mt-6 block text-lg font-semibold" style={{ color: '#0a0b0d' }}>{t('emptyUploadTitle')}</span>
                <span className="mt-3 block text-sm leading-6" style={{ color: '#5b616e' }}>{t('emptyUploadDescription')}</span>
                <span className="mt-auto flex items-end justify-between gap-4 pt-6">
                  <span className="flex gap-1.5">
                    {['PDF', 'Word', 'TXT'].map(label => (
                      <span key={label} className="rounded-md border px-2 py-1 text-xs font-medium" style={{ borderColor: 'rgba(91,97,110,0.22)', color: '#8b93a3' }}>
                        {label}
                      </span>
                    ))}
                  </span>
                  <span className="flex h-8 w-8 items-center justify-center rounded-full border" style={{ borderColor: 'rgba(91,97,110,0.2)', color: '#8b93a3' }}>
                    <ArrowRightIcon className="h-4 w-4" />
                  </span>
                </span>
              </button>

              <button
                type="button"
                onClick={handleConfirmCreate}
                disabled={creating || uploadLoading}
                aria-label={t('create')}
                className="group flex min-h-[240px] flex-col rounded-2xl border bg-white p-7 text-left transition-all disabled:opacity-50"
                style={{ borderColor: 'rgba(91,97,110,0.2)' }}
                onMouseEnter={e => { if (!creating) { e.currentTarget.style.borderColor = '#0052ff'; e.currentTarget.style.boxShadow = '0 16px 42px rgba(15,23,42,0.08)' } }}
                onMouseLeave={e => { e.currentTarget.style.borderColor = 'rgba(91,97,110,0.2)'; e.currentTarget.style.boxShadow = 'none' }}
              >
                <span className="flex h-11 w-11 items-center justify-center rounded-lg" style={{ backgroundColor: '#f7f8fa', color: '#5b616e' }}>
                  <ClipboardDocumentListIcon className="h-5 w-5" />
                </span>
                <span className="mt-6 block text-lg font-semibold" style={{ color: '#0a0b0d' }}>{t('templateCreateTitle')}</span>
                <span className="mt-3 block text-sm leading-6" style={{ color: '#5b616e' }}>{t('templateCreateDescription')}</span>
                <span className="mt-auto flex items-end justify-between gap-4 pt-6">
                  <span className="text-sm font-medium" style={{ color: '#b0b6c0' }}>
                    {creating ? t('creating') : t('templateCreateEta')}
                  </span>
                  <span className="flex h-8 w-8 items-center justify-center rounded-full border" style={{ borderColor: 'rgba(91,97,110,0.2)', color: '#8b93a3' }}>
                    <ArrowRightIcon className="h-4 w-4" />
                  </span>
                </span>
              </button>
            </div>

            <div className="mt-10">
              <p className="text-sm font-semibold" style={{ color: '#a0a7b3' }}>{t('usageTipsTitle')}</p>
              <ul className="mt-4 space-y-3 text-sm leading-6" style={{ color: '#8b93a3' }}>
                <li className="flex gap-3">
                  <span aria-hidden="true">•</span>
                  <span>{t('usageTipUpload')}</span>
                </li>
                <li className="flex gap-3">
                  <span aria-hidden="true">•</span>
                  <span>{t('usageTipVersions')}</span>
                </li>
              </ul>
            </div>
          </motion.div>
        ) : (
          <div>
            <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
              <div>
                <h1 className="text-xl font-medium" style={{ color: LIST_TEXT }}>
                  {t('listTitle')}
                </h1>
                <p className="mt-0.5 text-[13px]" style={{ color: LIST_FAINT }}>
                  {allowance && (allowance.limit === null
                    ? t('listSummaryPlus', { total: resumes.length })
                    : t('listSummary', { total: resumes.length, limit: allowance.limit }))}
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={() => fileInputRef.current?.click()}
                  disabled={uploadLoading || creating}
                  aria-busy={uploadLoading}
                  className="inline-flex h-9 items-center justify-center gap-1.5 rounded-lg border border-current bg-white px-4 text-[13px] font-medium transition-colors hover:bg-blue-50 disabled:opacity-50"
                  style={{ color: LIST_BLUE }}
                >
                  <ArrowUpTrayIcon className="h-4 w-4" />
                  <span>{t('upload')}</span>
                </button>
                <button
                  type="button"
                  onClick={handleConfirmCreate}
                  disabled={creating || uploadLoading}
                  className="inline-flex h-9 shrink-0 items-center justify-center gap-1.5 rounded-lg px-4 text-[13px] font-medium text-white transition-colors disabled:opacity-50"
                  style={{ backgroundColor: LIST_BLUE }}
                  onMouseEnter={event => { if (!creating) event.currentTarget.style.backgroundColor = LIST_BLUE_HOVER }}
                  onMouseLeave={event => { event.currentTarget.style.backgroundColor = LIST_BLUE }}
                >
                  <PlusIcon className="h-4 w-4" />
                  <span>{creating ? t('creating') : t('create')}</span>
                </button>
              </div>
            </div>

            <div className="mb-5 flex flex-col gap-2 lg:flex-row lg:items-center">
              <label
                className="relative block w-full lg:max-w-[280px]"
                aria-label={t('searchPlaceholder')}
              >
                <MagnifyingGlassIcon className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2" style={{ color: LIST_FAINT }} />
                <input
                  type="search"
                  value={resumeSearchQuery}
                  onChange={event => setResumeSearchQuery(event.target.value)}
                  placeholder={t('searchPlaceholder')}
                  className="h-[34px] w-full rounded-lg border bg-white pl-8 pr-3 text-[13px] outline-none"
                  style={{ borderColor: LIST_BORDER, color: LIST_TEXT }}
                />
              </label>
              <label className="relative block w-full sm:w-[150px]" aria-label={t('filterStatusLabel')}>
                <select
                  value={resumeStatusFilter}
                  onChange={event => setResumeStatusFilter(event.target.value as ResumeStatusFilter)}
                  className="h-[34px] w-full appearance-none rounded-lg border bg-white pl-3 pr-9 text-[13px] outline-none"
                  style={{ borderColor: LIST_BORDER, color: LIST_MUTED }}
                >
                  <option value="all">{t('filterAllStatus')}</option>
                  <option value="target">{t('cardStatusTarget')}</option>
                  <option value="analyzed">{t('cardStatusAnalyzed')}</option>
                  <option value="optimized">{t('cardStatusOptimized')}</option>
                  <option value="draft">{t('cardStatusDraft')}</option>
                </select>
                <ChevronDownIcon className="pointer-events-none absolute right-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2" style={{ color: LIST_MUTED }} />
              </label>
              <label className="relative block w-full sm:w-[150px]" aria-label={t('sortModifiedLabel')}>
                <select
                  value={resumeSortOrder}
                  onChange={event => setResumeSortOrder(event.target.value as ResumeSortOrder)}
                  className="h-[34px] w-full appearance-none rounded-lg border bg-white pl-3 pr-9 text-[13px] outline-none"
                  style={{ borderColor: LIST_BORDER, color: LIST_MUTED }}
                >
                  <option value="recent">{t('sortRecent')}</option>
                  <option value="oldest">{t('sortOldest')}</option>
                </select>
                <ChevronDownIcon className="pointer-events-none absolute right-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2" style={{ color: LIST_MUTED }} />
              </label>
            </div>

            <div className="grid grid-cols-[repeat(auto-fill,minmax(260px,1fr))] gap-4">
              {filteredResumes.map((resume, index) => {
                const status = getResumeCardStatus(resume, t)
                return (
                  <motion.div
                    key={resume.id}
                    initial={{ opacity: 0, y: 16 }}
                    animate={{ opacity: 1, y: 0 }}
                    transition={{ duration: 0.5, delay: index * 0.08 }}
                    className="group relative flex cursor-pointer flex-col overflow-hidden rounded-2xl border bg-white transition-all"
                    style={{ borderColor: LIST_BORDER }}
                    onMouseEnter={event => {
                      event.currentTarget.style.borderColor = LIST_BLUE
                      event.currentTarget.style.boxShadow = '0 0 0 3px rgba(37,99,235,0.07)'
                    }}
                    onMouseLeave={event => {
                      event.currentTarget.style.borderColor = LIST_BORDER
                      event.currentTarget.style.boxShadow = 'none'
                    }}
                  >
                    <div
                      role="link"
                      tabIndex={0}
                      aria-label={resume.title}
                      onClick={() => router.push(`/resume/${resume.id}/edit`)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter' || event.key === ' ') {
                          event.preventDefault()
                          router.push(`/resume/${resume.id}/edit`)
                        }
                      }}
                      className="relative block cursor-pointer"
                    >
                      <ResumeCardPreview resume={resume} status={status} t={t} />
                    </div>

                    <div className="flex flex-1 flex-col gap-2.5 px-4 py-3.5">
                      <div className="flex items-start justify-between gap-3">
                        <ResumeCardTitleBlock resume={resume} t={t} />
                        <button
                          type="button"
                          onClick={event => {
                            event.stopPropagation()
                            setOpenResumeActionsId(current => current === resume.id ? null : resume.id)
                          }}
                          className="flex h-[26px] w-[26px] shrink-0 items-center justify-center rounded-lg transition-colors"
                          style={{ color: LIST_FAINT }}
                          title={t('moreActions')}
                        >
                          <EllipsisVerticalIcon className="h-4 w-4" />
                        </button>
                        {openResumeActionsId === resume.id && (
                          <div
                            className="absolute right-4 top-[248px] z-10 w-28 rounded-md border bg-white p-1 shadow-lg"
                            style={{ borderColor: 'rgba(91,97,110,0.16)' }}
                          >
                            <button
                              type="button"
                              disabled={duplicatingResumeId === resume.id}
                              onClick={event => {
                                event.stopPropagation()
                                handleDuplicateResume(resume)
                              }}
                              className="h-8 w-full rounded px-2.5 text-left text-sm font-medium leading-8 disabled:opacity-60"
                              style={{ color: LIST_TEXT }}
                            >
                              {duplicatingResumeId === resume.id ? duplicatingResumeCopy : duplicateResumeCopy}
                            </button>
                            <button
                              type="button"
                              onClick={event => {
                                event.stopPropagation()
                                setOpenResumeActionsId(null)
                                handleDeleteResume(resume.id, resume.title)
                              }}
                              className="h-8 w-full rounded px-2.5 text-left text-sm font-medium leading-8"
                              style={{ color: '#dc2626' }}
                            >
                              {t('deleteTitle')}
                            </button>
                          </div>
                        )}
                      </div>
                      <div className="flex flex-wrap items-center gap-3 text-xs" style={{ color: LIST_FAINT }}>
                        <span className="inline-flex items-center gap-1">
                          <ClockIcon className="h-3 w-3" />
                          {formatResumeModifiedAt(resume.updated_at || resume.created_at, t)}
                        </span>
                      </div>
                      <div className="mt-auto grid grid-cols-2 gap-1.5 border-t pt-2.5" style={{ borderColor: LIST_SOFT_BORDER }}>
                        <button
                          type="button"
                          disabled={exporting}
                          onClick={() => void exportCard(resume)}
                          className="h-[30px] rounded-lg border text-xs transition-colors"
                          style={{ borderColor: LIST_BORDER, color: LIST_MUTED }}
                        >
                          {t('exportAction')}
                        </button>
                        <Link
                          href={`/resume/${resume.id}/edit`}
                          className="inline-flex h-[30px] items-center justify-center rounded-lg text-xs font-medium text-white transition-colors"
                          style={{ backgroundColor: LIST_BLUE }}
                        >
                          {t('aiOptimizeAction')}
                        </Link>
                      </div>
                    </div>
                  </motion.div>
                )
              })}

              <button
                type="button"
                onClick={handleConfirmCreate}
                disabled={creating || uploadLoading}
                className="flex min-h-[280px] flex-col items-center justify-center gap-2.5 rounded-2xl border border-dashed bg-transparent px-5 text-center transition-colors disabled:opacity-50"
                style={{ borderColor: LIST_BORDER }}
                onMouseEnter={event => {
                  if (creating) return
                  event.currentTarget.style.borderColor = LIST_BLUE
                  event.currentTarget.style.backgroundColor = LIST_BLUE_BG
                }}
                onMouseLeave={event => {
                  event.currentTarget.style.borderColor = LIST_BORDER
                  event.currentTarget.style.backgroundColor = 'transparent'
                }}
              >
                <span className="flex h-10 w-10 items-center justify-center rounded-full" style={{ backgroundColor: '#f9fafb', color: LIST_FAINT }}>
                  <PlusIcon className="h-5 w-5" />
                </span>
                <span className="text-[13.5px] font-medium" style={{ color: LIST_MUTED }}>{creating ? t('creating') : t('create')}</span>
                <span className="text-xs leading-5" style={{ color: LIST_FAINT }}>{t('createCardHint')}</span>
              </button>
            </div>
          </div>
        )}
      </main>
      </div>
    </div>
  )
}

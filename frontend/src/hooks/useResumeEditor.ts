/**
 * 简历编辑业务 Hook
 *
 * 用于集中管理简历加载、局部更新、布局配置、自动保存和导出行为。
 */

'use client'
// 用于提供 hooks/useResumeEditor.ts 模块。

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useRouter } from '@/i18n/navigation'
import toast from 'react-hot-toast'
import { downloadResume } from '@/lib/downloadResume'
import { useLocale, useTranslations } from 'next-intl'

import { resumeApi, type Resume } from '@/lib/api'
import {
  buildModuleConfig,
  buildResumeEditorSections,
  DEFAULT_LAYOUT_CONFIG,
  deserializeLayoutConfig,
  EDITOR_SECTION_TO_MODULE,
  loadLayoutConfig,
  ResumeLayoutConfig,
  isLayoutConfigDirty,
  saveLayoutConfig,
  saveLayoutConfigToServer,
  serializeLayoutConfig,
} from '@/lib/resumeLayoutConfig'
import type { ModuleConfig } from '@/types/resumeLayout'

import { AutoSaveStatus, useResumeAutoSave } from './useResumeAutoSave'

interface UseResumeEditorOptions {
  resumeId: string
  isAuthenticated: boolean
}

interface LayoutConfigChangeOptions {
  persist?: boolean
}

/**
 * 提供编辑页主业务状态，减少 page.tsx 中的数据、副作用和保存逻辑。
 */
// 用于封装简历editor相关状态和行为。
export function useResumeEditor({ resumeId, isAuthenticated }: UseResumeEditorOptions) {
  const router = useRouter()
  const locale = useLocale()
  const t = useTranslations('resume')
  const [resume, setResume] = useState<Resume | null>(null)
  const [resumeLoading, setResumeLoading] = useState(true)
  const [exporting, setExporting] = useState(false)
  const [activeSection, setActiveSection] = useState('job_application')
  const [layoutConfig, setLayoutConfig] = useState<ResumeLayoutConfig>(DEFAULT_LAYOUT_CONFIG)
  const layoutSaveTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pendingLayoutSaveRef = useRef<{ id: number; config: ResumeLayoutConfig } | null>(null)
  const [previewTotalPages, setPreviewTotalPages] = useState(0)
  const [isSmartFitting, setIsSmartFitting] = useState(false)
  const smartFitTriggerRef = useRef<(() => Promise<any>) | null>(null)

  const {
    autoSaveStatus,
    syncResumeSnapshot,
    updateDraft,
    performAutoSave,
    resumeRef,
    hasUnsavedChangesRef,
  } = useResumeAutoSave({
    setResume,
    // 用于保存简历。
    saveResume: async (draftResume) => (
      resumeApi.updateResume(draftResume.id, {
        revision: draftResume.revision,
        title: draftResume.title,
        content: draftResume.content,
      })
    ),
  })

  /**
   * 首次进入页面时先读本地布局缓存，避免服务端快照回来前出现闪烁。
   */
  useEffect(() => {
    if (!resumeId) return
    setLayoutConfig(loadLayoutConfig(parseInt(resumeId, 10)))
  }, [resumeId])

  // 用于立即提交防抖中的布局配置，避免刷新页面时丢失密度设置。
  const flushPendingLayoutSave = useCallback(() => {
    const pending = pendingLayoutSaveRef.current
    if (!pending) return
    pendingLayoutSaveRef.current = null
    if (layoutSaveTimeoutRef.current) {
      clearTimeout(layoutSaveTimeoutRef.current)
      layoutSaveTimeoutRef.current = null
    }
    void saveLayoutConfigToServer(pending.id, pending.config, { keepalive: true })
  }, [])

  /**
   * 组件卸载或页面刷新前提交布局保存防抖队列。
   */
  useEffect(() => {
    window.addEventListener('pagehide', flushPendingLayoutSave)
    return () => {
      window.removeEventListener('pagehide', flushPendingLayoutSave)
      flushPendingLayoutSave()
    }
  }, [flushPendingLayoutSave])

  /**
   * 拉取服务端简历并同步本地编辑快照。
   */
  const fetchResume = useCallback(async () => {
    if (!resumeId || !isAuthenticated) return

    try {
      setResumeLoading(true)
      const data = await resumeApi.getResume(parseInt(resumeId, 10))
      const id = parseInt(resumeId, 10)
      if (hasUnsavedChangesRef.current && resumeRef.current?.id === id) return
      setResume(data)
      syncResumeSnapshot(data, { saved: true })
      const serverConfig = deserializeLayoutConfig(data.layout_config as Record<string, unknown> | null)
      if (isLayoutConfigDirty(id)) {
        const cachedConfig = loadLayoutConfig(id)
        setLayoutConfig(cachedConfig)
        void saveLayoutConfigToServer(id, cachedConfig)
      } else {
        setLayoutConfig(serverConfig)
        saveLayoutConfig(id, serverConfig)
      }
    } catch {
      toast.error(t('editor.fetchError'))
      router.push('/dashboard')
    } finally {
      setResumeLoading(false)
    }
  }, [isAuthenticated, resumeId, router, syncResumeSnapshot])

  /**
   * 更新布局配置并在防抖后同步到服务端，避免每次拖拽都立即发请求。
   */
  const handleLayoutConfigChange = useCallback((newConfig: ResumeLayoutConfig, options: LayoutConfigChangeOptions = {}) => {
    setLayoutConfig(newConfig)
    if (options.persist === false) return
    if (!resumeId) return
    const id = parseInt(resumeId, 10)
    saveLayoutConfig(id, newConfig, { dirty: true })
    pendingLayoutSaveRef.current = { id, config: newConfig }
    if (layoutSaveTimeoutRef.current) {
      clearTimeout(layoutSaveTimeoutRef.current)
    }
    layoutSaveTimeoutRef.current = setTimeout(() => {
      pendingLayoutSaveRef.current = null
      layoutSaveTimeoutRef.current = null
      void saveLayoutConfigToServer(id, newConfig)
    }, 800)
  }, [resumeId])

  /**
   * 触发预览区的智能一页能力，并把结果反馈给用户。
   */
  const handleSmartFitHeaderClick = useCallback(async () => {
    if (!smartFitTriggerRef.current || isSmartFitting) return
    setIsSmartFitting(true)
    try {
      const result = await smartFitTriggerRef.current()
      if (!result) return
      if (result.status === 'already_fits') {
        toast(t('editor.alreadyOnePage'), { icon: '✅' })
      } else if (result.status === 'too_much_content') {
        toast.error(t('editor.tooManyPages', { pages: result.pages }))
      } else if (result.status === 'success') {
        toast.success(t('editor.fitSuccess', {
          oldScale: result.oldScale.toFixed(2),
          newScale: result.newScale.toFixed(2),
        }))
      }
    } finally {
      setIsSmartFitting(false)
    }
  }, [isSmartFitting])

  // 返回和导出都要等在途保存及后续输入落库。失败提示和冲突恢复由自动保存处理。
  const ensureSaved = useCallback(async () => {
    try {
      await performAutoSave()
      return !hasUnsavedChangesRef.current && resumeRef.current?.id === resume?.id
    } catch {
      return false
    }
  }, [performAutoSave, hasUnsavedChangesRef, resumeRef, resume?.id])

  // 服务端从数据库读取正文，保存失败时不发起下载。
  const handleExportPDF = useCallback(async () => {
    if (!resume) {
      toast.error(t('editor.missing'))
      return
    }

    if (exporting) return
    let toastId: string | undefined
    try {
      setExporting(true)
      if (!await ensureSaved()) return
      toastId = toast.loading(t('editor.exporting'))
      await downloadResume(resume.id, layoutConfig, locale)
      toast.success(t('editor.exportSuccess'), { id: toastId })
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t('editor.exportError'), { id: toastId })
    } finally {
      setExporting(false)
    }
  }, [layoutConfig, resume, t, locale, exporting, ensureSaved])

  /**
   * 更新指定简历模块内容，并交给自动保存 Hook 处理脏数据状态。
   */
  const updateResumeContent = useCallback((section: string, data: unknown) => {
    updateDraft((previousResume) => ({
      ...previousResume,
      content: {
        ...previousResume.content,
        [section]: data,
      },
    }))
  }, [updateDraft])

  /**
   * 更新简历标题，并交给自动保存 Hook 处理脏数据状态。
   */
  const updateResumeTitle = useCallback((title: string) => {
    updateDraft((previousResume) => ({
      ...previousResume,
      title,
    }))
  }, [updateDraft])

  /**
   * 识别 JD 图片中的文字，供页面把 OCR 能力注入给编辑组件。
   */
  const recognizeJobDescriptionImage = useCallback(async (file: File) => {
    const result = await resumeApi.ocrJobDescriptionImage(file)
    return result.text
  }, [])

  const [backups, setBackups] = useState<Resume[]>([])

  // 明确恢复时保留请求期间最后一次输入，允许用户对照最新版手工合并。
  const recoverDraft = useCallback(async () => {
    const draft = resumeRef.current
    if (!draft) return
    try {
      const latest = await resumeApi.getResume(draft.id)
      if (!Number.isInteger(latest.revision)) throw new Error()
      const current = resumeRef.current
      if (!current || current.id !== latest.id || current.owner_id !== latest.owner_id) return
      setBackups(previous => [...previous, current])
      syncResumeSnapshot(latest, { saved: true })
      setResume(latest)
    } catch {
      toast.error(t('editor.fetchError'))
    }
  }, [resumeRef, syncResumeSnapshot, t])

  // 流事件可能回放或延迟，始终从同一次 GET 获取正文、标题和版本。
  const applyAgentResumeContent = useCallback(async (content: Resume['content']) => {
    const base = resumeRef.current
    if (!base || hasUnsavedChangesRef.current) return
    try {
      const latest = await resumeApi.getResume(base.id)
      if (resumeRef.current !== base || hasUnsavedChangesRef.current || !Number.isInteger(latest.revision) || latest.revision < base.revision) return
      syncResumeSnapshot(latest, { saved: true })
      setResume(latest)
      const visible = (content as Record<string, unknown>)._visible_modules
      if (Array.isArray(visible)) {
        const visibleModules = new Set(visible.map(String)) as typeof layoutConfig.visibleModules
        setLayoutConfig({ ...layoutConfig, visibleModules })
      }
    } catch {
      toast.error(t('editor.fetchError'))
    }
  }, [resumeRef, hasUnsavedChangesRef, syncResumeSnapshot, layoutConfig, t])

  const moduleOrder = useMemo<ModuleConfig[]>(
    () => buildModuleConfig(layoutConfig.moduleOrder, layoutConfig.visibleModules),
    [layoutConfig],
  )

  const editorSections = useMemo(() => {
    return buildResumeEditorSections(layoutConfig, t)
  }, [layoutConfig, t])

  /**
   * 当当前编辑模块被隐藏时，自动切到仍然可见的第一个模块。
   */
  useEffect(() => {
    const activeModule = EDITOR_SECTION_TO_MODULE[activeSection]
    if (!activeModule || layoutConfig.visibleModules.has(activeModule)) {
      return
    }
    const fallbackSection = editorSections[0]?.key || 'job_application'
    if (fallbackSection !== activeSection) {
      setActiveSection(fallbackSection)
    }
  }, [activeSection, editorSections, layoutConfig.visibleModules])

  return {
    resume,
    resumeLoading,
    exporting,
    autoSaveStatus: autoSaveStatus as AutoSaveStatus,
    backups: backups.filter(item => item.id === resume?.id && item.owner_id === resume.owner_id),
    recoverDraft,
    clearBackups: () => setBackups([]),
    activeSection,
    setActiveSection,
    layoutConfig,
    previewTotalPages,
    setPreviewTotalPages,
    isSmartFitting,
    smartFitTriggerRef,
    moduleOrder,
    editorSections,
    fetchResume,
    performAutoSave,
    ensureSaved,
    handleLayoutConfigChange,
    handleSmartFitHeaderClick,
    handleExportPDF,
    recognizeJobDescriptionImage,
    updateResumeContent,
    updateResumeTitle,
    applyAgentResumeContent,
  }
}

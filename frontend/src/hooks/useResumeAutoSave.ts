/**
 * 简历自动保存 Hook
 *
 * 用于把编辑页里的自动保存状态机和定时器集中管理，降低页面复杂度。
 */

'use client'
// 用于提供 hooks/useResumeAutoSave.ts 模块。

import { useCallback, useEffect, useRef, useState } from 'react'
import toast from 'react-hot-toast'
import { useTranslations } from 'next-intl'

import { ResumeConflictError, type Resume } from '@/lib/api'

export type AutoSaveStatus = 'idle' | 'pending' | 'saving' | 'success' | 'error' | 'conflict'

const AUTO_SAVE_DELAY = 1500

interface UseResumeAutoSaveOptions {
  setResume: React.Dispatch<React.SetStateAction<Resume | null>>
  saveResume: (resume: Resume) => Promise<Resume>
}

/**
 * 提供简历自动保存所需的状态、草稿更新和手动触发保存能力。
 */
// 用于封装简历自动保存相关状态和行为。
export function useResumeAutoSave({ setResume, saveResume }: UseResumeAutoSaveOptions) {
  const t = useTranslations('resume.editor')
  const [autoSaveStatus, setAutoSaveStatus] = useState<AutoSaveStatus>('idle')
  const autoSaveTimeoutRef = useRef<NodeJS.Timeout | null>(null)
  const statusResetTimeoutRef = useRef<NodeJS.Timeout | null>(null)
  const resumeRef = useRef<Resume | null>(null)
  const hasUnsavedChangesRef = useRef(false)
  const conflictRef = useRef(false)
  const savePromiseRef = useRef<Promise<void> | null>(null)

  /**
   * 在组件卸载时清理自动保存相关定时器，避免状态泄漏。
   */
  useEffect(() => {
    // 离开页面前提醒用户备份尚未保存的修改。
    const warn = (event: BeforeUnloadEvent) => {
      if (hasUnsavedChangesRef.current) event.preventDefault()
    }
    window.addEventListener('beforeunload', warn)
    return () => {
      window.removeEventListener('beforeunload', warn)
      if (autoSaveTimeoutRef.current) clearTimeout(autoSaveTimeoutRef.current)
      if (statusResetTimeoutRef.current) clearTimeout(statusResetTimeoutRef.current)
    }
  }, [])

  /**
   * 同步服务端或外部更新后的简历快照，避免误触发自动保存。
   */
  const syncResumeSnapshot = useCallback((resume: Resume | null, options: { saved?: boolean } = {}) => {
    resumeRef.current = resume
    if (options.saved) {
      conflictRef.current = false
      hasUnsavedChangesRef.current = false
      setAutoSaveStatus('idle')
    }
  }, [])

  /**
   * 在保存成功后短暂显示成功状态，再自动回到 idle。
   */
  const scheduleStatusReset = useCallback(() => {
    if (statusResetTimeoutRef.current) {
      clearTimeout(statusResetTimeoutRef.current)
    }
    statusResetTimeoutRef.current = setTimeout(() => {
      setAutoSaveStatus((status) => (status === 'success' ? 'idle' : status))
    }, 2000)
  }, [])

  /**
   * 执行一次真实保存，并把服务端返回的新快照同步回页面状态。
   */
  const performAutoSave = useCallback(async ({ showSuccessToast = false }: { showSuccessToast?: boolean } = {}) => {
    if (!resumeRef.current || !hasUnsavedChangesRef.current) return
    if (savePromiseRef.current) return savePromiseRef.current

    if (autoSaveTimeoutRef.current) {
      clearTimeout(autoSaveTimeoutRef.current)
      autoSaveTimeoutRef.current = null
    }

    if (conflictRef.current) throw new ResumeConflictError()

    // 请求期间继续输入时，只继承自己成功保存的版本，按顺序提交最新草稿。
    const saveTask = (async () => {
      setAutoSaveStatus('saving')
      try {
        while (resumeRef.current && hasUnsavedChangesRef.current) {
          const snapshot: Resume = resumeRef.current
          const saved = await saveResume(snapshot)
          const current: Resume | null = resumeRef.current
          if (!current || current.id !== saved.id) return
          hasUnsavedChangesRef.current = current !== snapshot
          resumeRef.current = current === snapshot ? saved : { ...current, revision: saved.revision }
          setResume(resumeRef.current)
        }
        setAutoSaveStatus('success')
        scheduleStatusReset()
        if (showSuccessToast) toast.success(t('saveSuccess'))
      } catch (error) {
        conflictRef.current = error instanceof ResumeConflictError
        setAutoSaveStatus(conflictRef.current ? 'conflict' : 'error')
        if (!conflictRef.current) toast.error(t('autoSaveError'))
        throw error
      } finally {
        savePromiseRef.current = null
      }
    })()

    savePromiseRef.current = saveTask
    return saveTask
  }, [saveResume, scheduleStatusReset, setResume, t])

  /**
   * 标记当前简历已有未保存修改，并启动防抖保存。
   */
  const scheduleAutoSave = useCallback(() => {
    if (conflictRef.current) return
    if (autoSaveTimeoutRef.current) {
      clearTimeout(autoSaveTimeoutRef.current)
    }
    setAutoSaveStatus('pending')
    autoSaveTimeoutRef.current = setTimeout(() => {
      void performAutoSave().catch(() => {
        // 自动保存失败已在 performAutoSave 内更新状态和 toast；这里消费 Promise，
        // 避免浏览器控制台出现 unhandledRejection。
      })
    }, AUTO_SAVE_DELAY)
  }, [performAutoSave])

  /**
   * 用统一入口更新本地草稿，避免页面手动维护多个 ref。
   */
  const updateDraft = useCallback((updater: (resume: Resume) => Resume) => {
    if (!resumeRef.current) return
    resumeRef.current = updater(resumeRef.current)
    hasUnsavedChangesRef.current = true
    setResume(resumeRef.current)
    scheduleAutoSave()
  }, [scheduleAutoSave, setResume])

  return {
    autoSaveStatus,
    resumeRef,
    syncResumeSnapshot,
    updateDraft,
    performAutoSave,
    scheduleAutoSave,
    hasUnsavedChangesRef,
  }
}

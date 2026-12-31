/**
 * 简历 Agent 聊天面板 Hook
 *
 * 用于集中管理聊天历史、流式消息、滚动行为和清空逻辑。
 */

'use client'
// 用于提供 hooks/useResumeChatPanel.ts 模块。

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import toast from 'react-hot-toast'
import { conversationMessages } from './conversationMessages'
import { useTranslations } from 'next-intl'

import { chatHistoryApi } from '@/lib/api'
import { ChatMessage, StreamEvent, useStreamingChat } from '@/hooks/useStreamingChat'

interface UseResumeChatPanelOptions {
  resumeId: string
  userId?: number
  onFirstEditComplete: () => void
  visibleModules: string[]
  performAutoSave: () => Promise<void> | Promise<undefined> | undefined
  onResumeUpdate: (content: Record<string, unknown>) => void
  enabled: boolean
}

/**
 * 提供简历 Agent 面板需要的消息状态、滚动控制和交互方法。
 */
// 用于封装简历聊天面板相关状态和行为。
export function useResumeChatPanel({
  resumeId,
  userId,
  onFirstEditComplete,
  visibleModules,
  performAutoSave,
  onResumeUpdate,
  enabled,
}: UseResumeChatPanelOptions) {
  const t = useTranslations('resume.editor')
  const interruptionKey = userId ? `resume-reply:${userId}:${resumeId}` : null
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [isSending, setIsSending] = useState(false)
  const [isClearingMessages, setIsClearingMessages] = useState(false)
  const [apiError, setApiError] = useState<string | null>(null)
  const messagesEndRef = useRef<HTMLDivElement>(null)
  const messagesContainerRef = useRef<HTMLDivElement>(null)
  const shouldStickToBottomRef = useRef(true)
  const previousMessageCountRef = useRef(0)

  /**
   * 向当前消息列表追加一条新消息，统一处理本地更新。
   */
  const appendMessage = useCallback((message: ChatMessage) => {
    setMessages((previousMessages) => [...previousMessages, message])
  }, [])

  /**
   * 用完整消息数组替换当前历史，供历史加载和清空复用。
   */
  const replaceMessages = useCallback((nextMessages: ChatMessage[]) => {
    setMessages(nextMessages)
  }, [])

  // 同一标签页刷新时只保留“已保存但未收到回复终帧”标记，不缓存简历或重发确认。
  const markSavedEdit = useCallback((saved: boolean, language?: string) => {
    if (!interruptionKey) return
    try {
      if (saved) sessionStorage.setItem(interruptionKey, language || '1')
      else sessionStorage.removeItem(interruptionKey)
    } catch { /* 禁用浏览器存储时仍可正常使用当前页面。 */ }
  }, [interruptionKey])

  useEffect(() => {
    if (!enabled || !interruptionKey) return
    try {
      const language = sessionStorage.getItem(interruptionKey)
      if (language) setApiError(language === '1' ? t('savedReplyInterrupted') : conversationMessages(language).savedReplyInterrupted)
    } catch { /* 无存储权限时跳过恢复。 */ }
  }, [enabled, interruptionKey, t])

  const {
    isStreaming,
    currentStreamingMessage,
    streamEvents,
    sendStreamingMessage,
    stopStreaming,
    confirmTool,
    restorePendingConfirmation,
    userInputRequest,
    clearUserInputRequest,
  } = useStreamingChat(parseInt(resumeId || '0', 10), {
    visibleModules,
    agentType: 'resume',
    // 用于处理on消息。
    onMessage: (message) => {
      appendMessage(message)
      if (resumeId) {
        void chatHistoryApi.appendMessages(parseInt(resumeId, 10), [
          {
            role: 'assistant',
            content: message.content,
            stream_events: message.streamEvents || null,
          },
        ])
      }
    },
    onError: setApiError,
    onEditSaved: markSavedEdit,
    onResumeUpdate,
  })

  /**
   * 加载已保存的聊天历史，保证刷新页面后还能看到上下文。
   */
  const loadChatHistory = useCallback(async () => {
    if (!resumeId || !enabled) return
    try {
      const records = await chatHistoryApi.getMessages(parseInt(resumeId, 10))
      if (records.length > 0) {
        replaceMessages(records.map((record) => ({
          id: record.id.toString(),
          type: record.role === 'user' ? 'user' : 'ai',
          content: record.content,
          timestamp: new Date(),
          streamEvents: (record as { stream_events?: StreamEvent[] }).stream_events || undefined,
        })))
      }
    } catch (error) {
      console.error('Failed to load chat history:', error)
    }
  }, [enabled, replaceMessages, resumeId])

  /**
   * 当消息区域被用户滚离底部时，记录当前粘底状态，避免打断阅读。
   */
  const updateStickToBottom = useCallback(() => {
    const container = messagesContainerRef.current
    if (!container) return
    const distanceFromBottom = container.scrollHeight - container.scrollTop - container.clientHeight
    shouldStickToBottomRef.current = distanceFromBottom <= 48
  }, [])

  /**
   * 把消息区域滚动到底部，供新消息和流式更新复用。
   */
  const scrollToBottom = useCallback((behavior: ScrollBehavior = 'auto') => {
    const container = messagesContainerRef.current
    if (container) {
      container.scrollTo({ top: container.scrollHeight, behavior })
      return
    }
    messagesEndRef.current?.scrollIntoView({ behavior })
  }, [])

  /**
   * 处理消息区滚动事件，实时更新是否应自动贴底。
   */
  const handleMessagesScroll = useCallback(() => {
    updateStickToBottom()
  }, [updateStickToBottom])

  /**
   * 切换面板或首次进入时重新计算粘底状态。
   */
  useEffect(() => {
    updateStickToBottom()
  }, [enabled, updateStickToBottom])

  const lastApproval = useRef<string | undefined>(undefined)

  /**
   * 当消息列表或流式内容变化时，按当前粘底策略自动滚动。
   */
  useLayoutEffect(() => {
    const hasNewMessage = messages.length > previousMessageCountRef.current
    previousMessageCountRef.current = messages.length

    // 新确认卡必须进入视口，普通文本流仍尊重用户的阅读位置。
    const pending = streamEvents.find(event => event.type === 'tool_pending')
    const newApproval = pending && pending.callId !== lastApproval.current
    lastApproval.current = pending?.callId
    if (!shouldStickToBottomRef.current && !hasNewMessage && !newApproval) {
      return
    }
    const behavior: ScrollBehavior = isStreaming ? 'auto' : (hasNewMessage ? 'smooth' : 'auto')
    scrollToBottom(behavior)
  }, [currentStreamingMessage, isStreaming, messages.length, scrollToBottom, streamEvents])

  /**
   * 仅用于同步上一轮消息数量，辅助判断是否出现新消息。
   */
  useEffect(() => {
    previousMessageCountRef.current = messages.length
  }, [messages.length])

  /**
   * 在启用简历 Agent 面板后自动加载聊天历史。
   */
  useEffect(() => {
    if (!enabled) return
    void loadChatHistory()
  }, [enabled, loadChatHistory])

  /**
   * 发送一条指定消息，并在发送前确保当前简历草稿已保存。
   */
  const dispatchMessage = useCallback(async (messageContent: string, first = false) => {
    const trimmedMessage = messageContent.trim()
    if (!trimmedMessage || isSending || isStreaming) return
    clearUserInputRequest()

    try {
      await performAutoSave()
    } catch {
      setApiError(t('chatSaveError'))
      return
    }

    const userMessage: ChatMessage = {
      id: Date.now().toString(),
      type: 'user',
      content: trimmedMessage,
      timestamp: new Date(),
    }
    appendMessage(userMessage)
    // The server stores onboarding messages atomically with the quota reservation.
    if (resumeId && !first) {
      void chatHistoryApi.appendMessages(parseInt(resumeId, 10), [
        { role: 'user', content: userMessage.content },
      ])
    }

    setIsSending(true)
    setApiError(null)
    try {
      markSavedEdit(false)
      const completedEdit = await sendStreamingMessage(trimmedMessage, messages, first)
      if (first && completedEdit) onFirstEditComplete()
    } catch {
      setApiError(t('chatSendError'))
    } finally {
      setIsSending(false)
    }
  }, [appendMessage, isSending, isStreaming, messages, performAutoSave, resumeId, sendStreamingMessage, markSavedEdit, onFirstEditComplete])

  /**
   * 把选中的简历上下文和用户输入合并成发送给 Agent 的消息。
   */
  const buildMessageContent = useCallback((messageContent: string, context = '') => {
    const selectedContext = context.trim()
    const userRequest = messageContent.trim()
    if (!selectedContext) return userRequest
    if (!userRequest) return `选中的简历内容：\n${selectedContext}`
    return `选中的简历内容：\n${selectedContext}\n\n用户要求：\n${userRequest}`
  }, [])

  /**
   * 直接发送一条带指定简历上下文的消息，供选区快速优化使用。
   */
  const sendMessageWithContext = useCallback(async (context: string, messageContent: string, first = false) => {
    await dispatchMessage(buildMessageContent(messageContent, context), first)
  }, [buildMessageContent, dispatchMessage])

  /**
   * 清空当前聊天历史，并同步删除服务端已保存的消息。
   */
  const handleClearMessages = useCallback(async () => {
    if (!resumeId || isStreaming || isSending || isClearingMessages || messages.length === 0) return
    if (!window.confirm(t('clearConfirm'))) return

    try {
      setIsClearingMessages(true)
      await chatHistoryApi.clearMessages(parseInt(resumeId, 10))
      markSavedEdit(false)
      replaceMessages([])
      setApiError(null)
      toast.success(t('clearSuccess'))
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t('clearError'))
    } finally {
      setIsClearingMessages(false)
    }
  }, [isClearingMessages, isSending, isStreaming, messages.length, replaceMessages, resumeId])

  return {
    messages,
    isSending,
    isClearingMessages,
    apiError,
    setApiError,
    messagesEndRef,
    messagesContainerRef,
    isStreaming,
    currentStreamingMessage,
    streamEvents,
    confirmTool,
    userInputRequest,
    clearUserInputRequest,
    stopStreaming,
    restorePendingConfirmation,
    dispatchMessage,
    handleMessagesScroll,
    handleClearMessages,
    sendMessageWithContext,
  }
}

'use client'
// 用于提供 app/[locale]/resume/[id]/interview/page.tsx 模块。

import { useCallback, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { useParams, useSearchParams } from 'next/navigation'
import { useRouter } from '@/i18n/navigation'
import { Link } from '@/i18n/navigation'
import {
  ArrowLeftIcon,
  MicrophoneIcon,
  PhoneXMarkIcon,
  Cog6ToothIcon,
} from '@heroicons/react/24/outline'
import { useAuth } from '@/lib/auth'
import { digitalHumanApi, resumeApi } from '@/lib/api'
import type { DigitalHumanConversation, InterviewSession, Resume } from '@/lib/api'
import { useInterviewSession } from '@/hooks/useInterviewSession'
import { useTranslations } from 'next-intl'

const API_BASE_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'
const SEND_SAMPLE_RATE = 16000
const SEND_CHUNK_FRAMES = 1600

declare global {
  interface Window {
    __chatResumeVoiceCleanup?: () => void
  }
}

type VoiceStatus = 'idle' | 'connecting' | 'connected' | 'error'
type TurnStatus = 'idle' | 'interviewer' | 'user'
type ConversationMessage = {
  id: string
  role: 'candidate' | 'interviewer'
  content: string
  isFinal?: boolean
}
type LiveMessagesByRole = Partial<Record<ConversationMessage['role'], ConversationMessage>>

// 用于从当前实时消息集合中移除指定角色的临时气泡。
function withoutLiveMessage(
  current: LiveMessagesByRole,
  role: ConversationMessage['role'],
): LiveMessagesByRole {
  const { [role]: _removed, ...remaining } = current
  return remaining
}


interface VoicePanelProps {
  sessionId: string | undefined
  interviewSession?: InterviewSession | null
  onPersistMessage?: (role: ConversationMessage['role'], content: string) => void
  autoStart?: boolean
  onStatusChange?: (status: VoiceStatus) => void
  canEndInterview?: boolean
  isEndingInterview?: boolean
  onEndInterview?: () => void
}


// 用于渲染 VoicePanel 组件。
function VoicePanel({
  sessionId,
  interviewSession,
  onPersistMessage,
  autoStart = false,
  onStatusChange,
  canEndInterview = false,
  isEndingInterview = false,
  onEndInterview,
}: VoicePanelProps) {
  const t = useTranslations('interview.session')
  const [status, setStatus] = useState<VoiceStatus>('idle')
  const [inputLevel, setInputLevel] = useState(0)
  const [audioDevices, setAudioDevices] = useState<MediaDeviceInfo[]>([])
  const [selectedDeviceId, setSelectedDeviceId] = useState('')
  const [messages, setMessages] = useState<ConversationMessage[]>([])
  const [liveMessages, setLiveMessages] = useState<LiveMessagesByRole>({})
  const [showDeviceMenu, setShowDeviceMenu] = useState(false)
  const [turnStatus, setTurnStatus] = useState<TurnStatus>('idle')

  const wsRef = useRef<WebSocket | null>(null)
  const audioCtxRef = useRef<AudioContext | null>(null)
  const streamRef = useRef<MediaStream | null>(null)
  const processorRef = useRef<ScriptProcessorNode | null>(null)
  const sourceRef = useRef<MediaStreamAudioSourceNode | null>(null)
  const gainRef = useRef<GainNode | null>(null)
  const playbackQueueRef = useRef<Float32Array<ArrayBuffer>[]>([])
  const captureQueueRef = useRef<number[]>([])
  const sendQueueRef = useRef<ArrayBuffer[]>([])
  const sendTimerRef = useRef<number | null>(null)
  const candidateFinalizeTimerRef = useRef<number | null>(null)
  const isPlayingRef = useRef(false)
  const userStoppedRef = useRef(false)
  const liveTextRef = useRef<Record<ConversationMessage['role'], string>>({
    candidate: '',
    interviewer: '',
  })
  const messagesEndRef = useRef<HTMLDivElement>(null)

  const updateStatus = useCallback(
    (s: VoiceStatus) => {
      setStatus(s)
      onStatusChange?.(s)
    },
    [onStatusChange],
  )

  const normalizeTranscriptText = useCallback((content: string) => (
    content.replace(/\s+/g, '').trim()
  ), [])

  const isNoiseTranscript = useCallback((text: string) => (
    !text || text === '?' || text === '？' || /^[，,。.!！、；;：:\s]+$/.test(text)
  ), [])



  const persistedText = useRef<string | null>(null)
  const appendMessage = useCallback((role: ConversationMessage['role'], content: string) => {
    const text = content.trim()
    if (isNoiseTranscript(text)) return
    setMessages((current) => {
      const lastMessage = current[current.length - 1]
      if (
        lastMessage?.role === role &&
        normalizeTranscriptText(lastMessage.content) === normalizeTranscriptText(text)
      ) {
        return current
      }
      return [
        ...current,
        {
          id: `${role}-${Date.now()}-${current.length}`,
          role,
          content: text,
          isFinal: true,
        },
      ]
    })
    setTurnStatus(role === 'interviewer' ? 'user' : 'interviewer')
    if (persistedText.current !== role + text) onPersistMessage?.(role, text)
    persistedText.current = null
  }, [isNoiseTranscript, normalizeTranscriptText, onPersistMessage])

  const clearCandidateFinalizeTimer = useCallback(() => {
    if (candidateFinalizeTimerRef.current) {
      window.clearTimeout(candidateFinalizeTimerRef.current)
      candidateFinalizeTimerRef.current = null
    }
  }, [])

  const handleStreamingText = useCallback((
    role: ConversationMessage['role'],
    content: string,
    isFinal = false,
  ) => {
    const text = content.trim()
    if (isNoiseTranscript(text)) return

    const previousText = liveTextRef.current[role]
    const normalizedPrevious = normalizeTranscriptText(previousText)
    const normalizedNext = normalizeTranscriptText(text)
    const nextText = previousText
      ? (
          normalizedNext.startsWith(normalizedPrevious)
            ? text
            : `${previousText}${text}`
        )
      : text

    liveTextRef.current[role] = nextText
    setLiveMessages((current) => ({
      ...current,
      [role]: { id: `${role}-live`, role, content: nextText },
    }))
    setTurnStatus(role === 'candidate' ? 'user' : 'interviewer')

    if (isFinal) {
      appendMessage(role, liveTextRef.current[role])
      liveTextRef.current[role] = ''
      setLiveMessages((current) => withoutLiveMessage(current, role))
    }
  }, [appendMessage, isNoiseTranscript, normalizeTranscriptText])

  const flushLiveText = useCallback((role: ConversationMessage['role']) => {
    if (role === 'candidate') {
      clearCandidateFinalizeTimer()
    }
    appendMessage(role, liveTextRef.current[role])
    liveTextRef.current[role] = ''
    setLiveMessages((current) => withoutLiveMessage(current, role))
  }, [appendMessage, clearCandidateFinalizeTimer])

  const handleCandidateText = useCallback((content: string, isFinal = false) => {
    const text = content.trim()
    if (isNoiseTranscript(text)) return

    const previousText = liveTextRef.current.candidate
    const normalizedPrevious = normalizeTranscriptText(previousText)
    const normalizedNext = normalizeTranscriptText(text)
    const nextText = (
      !previousText ||
      normalizedNext === normalizedPrevious ||
      normalizedNext.includes(normalizedPrevious) ||
      normalizedPrevious.includes(normalizedNext)
    )
      ? text
      : `${previousText}${text}`

    liveTextRef.current.candidate = nextText
    setLiveMessages((current) => ({
      ...current,
      candidate: { id: 'candidate-live', role: 'candidate', content: nextText },
    }))
    setTurnStatus('user')

    clearCandidateFinalizeTimer()
    if (isFinal) {
      flushLiveText('candidate')
      return
    }
    candidateFinalizeTimerRef.current = window.setTimeout(() => {
      flushLiveText('candidate')
    }, 1200)
  }, [
    clearCandidateFinalizeTimer,
    flushLiveText,
    isNoiseTranscript,
    normalizeTranscriptText,
  ])

  const stopAll = useCallback((manual = false) => {
    if (manual) {
      userStoppedRef.current = true
    }
    if (processorRef.current) {
      processorRef.current.disconnect()
      processorRef.current = null
    }
    if (sourceRef.current) {
      sourceRef.current.disconnect()
      sourceRef.current = null
    }
    if (gainRef.current) {
      gainRef.current.disconnect()
      gainRef.current = null
    }
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => t.stop())
      streamRef.current = null
    }
    if (audioCtxRef.current && audioCtxRef.current.state !== 'closed') {
      audioCtxRef.current.close().catch(() => {})
      audioCtxRef.current = null
    }
    if (wsRef.current) {
      wsRef.current.close()
      wsRef.current = null
    }
    if (sendTimerRef.current) {
      window.clearInterval(sendTimerRef.current)
      sendTimerRef.current = null
    }
    clearCandidateFinalizeTimer()
    playbackQueueRef.current = []
    captureQueueRef.current = []
    sendQueueRef.current = []
    isPlayingRef.current = false
    setInputLevel(0)
    updateStatus('idle')
  }, [clearCandidateFinalizeTimer, updateStatus])

  useEffect(() => {
    return () => { stopAll() }
  }, [stopAll])

  useEffect(() => {
    if (!interviewSession?.turns?.length) return

    const restoredMessages = interviewSession.turns.flatMap((turn) => {
      const turnMessages: ConversationMessage[] = []
      if (turn.question) {
        turnMessages.push({
          id: `turn-${turn.id}-question`,
          role: 'interviewer',
          content: turn.question,
          isFinal: true,
        })
      }
      if (turn.answer) {
        turnMessages.push({
          id: `turn-${turn.id}-answer`,
          role: 'candidate',
          content: turn.answer,
          isFinal: true,
        })
      }
      return turnMessages
    })

    setMessages(restoredMessages)
    setLiveMessages({})
  }, [interviewSession?.turns])

  const playPcmChunk = useCallback((pcmBytes: ArrayBuffer) => {
    const ctx = audioCtxRef.current
    if (!ctx || ctx.state === 'closed') return

    const int16 = new Int16Array(pcmBytes)
    const floats = new Float32Array(int16.length)
    for (let i = 0; i < int16.length; i++) {
      floats[i] = int16[i] / 32768
    }
    playbackQueueRef.current.push(floats)

    if (!isPlayingRef.current) {
      isPlayingRef.current = true
      // 用于排空当前数据。
      const drain = () => {
        if (!ctx || ctx.state === 'closed') return
        const next = playbackQueueRef.current.shift()
        if (!next) {
          isPlayingRef.current = false
          return
        }
        const buf = ctx.createBuffer(1, next.length, 24000)
        buf.copyToChannel(next, 0)
        const src = ctx.createBufferSource()
        src.buffer = buf
        src.connect(ctx.destination)
        src.onended = drain
        src.start()
      }
      drain()
    }
  }, [])

  const enqueueInputAudio = useCallback((inputData: Float32Array, inputSampleRate: number) => {
    if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return

    let squareSum = 0
    let peak = 0
    for (let i = 0; i < inputData.length; i += 1) {
      const sample = inputData[i]
      squareSum += sample * sample
      peak = Math.max(peak, Math.abs(sample))
    }
    const rms = inputData.length ? Math.sqrt(squareSum / inputData.length) : 0
    setInputLevel(Math.max(rms, peak * 0.35))

    const ratio = inputSampleRate / SEND_SAMPLE_RATE
    const outputLength = Math.floor(inputData.length / ratio)
    for (let outputIndex = 0; outputIndex < outputLength; outputIndex += 1) {
      const inputIndex = outputIndex * ratio
      const beforeIndex = Math.floor(inputIndex)
      const afterIndex = Math.min(beforeIndex + 1, inputData.length - 1)
      const weight = inputIndex - beforeIndex
      const sample = inputData[beforeIndex] * (1 - weight) + inputData[afterIndex] * weight
      captureQueueRef.current.push(Math.max(-1, Math.min(1, sample)))
    }

    while (captureQueueRef.current.length >= SEND_CHUNK_FRAMES) {
      const chunk = captureQueueRef.current.splice(0, SEND_CHUNK_FRAMES)
      const pcm = new Int16Array(SEND_CHUNK_FRAMES)
      for (let i = 0; i < SEND_CHUNK_FRAMES; i += 1) {
        const sample = chunk[i]
        pcm[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff
      }
      sendQueueRef.current.push(pcm.buffer)
      if (sendQueueRef.current.length > 20) {
        sendQueueRef.current.splice(0, sendQueueRef.current.length - 20)
      }
    }
  }, [])

  const startVoice = useCallback(async () => {
    if (!sessionId || wsRef.current) return
    window.__chatResumeVoiceCleanup?.()
    window.__chatResumeVoiceCleanup = () => stopAll(true)
    userStoppedRef.current = false
    updateStatus('connecting')
    setMessages((current) => (current.length ? current : []))
    setLiveMessages({})
    setTurnStatus('idle')
    liveTextRef.current = { candidate: '', interviewer: '' }

    try {
      const ctx = new AudioContext()
      await ctx.resume()
      audioCtxRef.current = ctx

      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          autoGainControl: true,
          channelCount: 1,
          echoCancellation: false,
          deviceId: selectedDeviceId ? { exact: selectedDeviceId } : undefined,
          noiseSuppression: false,
        },
      })
      streamRef.current = stream
      navigator.mediaDevices.enumerateDevices()
        .then((devices) => {
          setAudioDevices(devices.filter((device) => device.kind === 'audioinput'))
        })
        .catch(() => {})

      const wsUrl = `${API_BASE_URL.replace(/^http/, 'ws')}/api/digital-human/voice-session/${sessionId}`
      const ws = new WebSocket(wsUrl)
      ws.binaryType = 'arraybuffer'
      wsRef.current = ws

      ws.onmessage = (ev) => {
        if (ev.data instanceof ArrayBuffer) {
          playPcmChunk(ev.data)
          return
        }
        try {
          const msg = JSON.parse(ev.data)
          // 仅对服务器未保存或本地补全的文本补发 HTTP 请求。
          const speaker = msg.event === 451 || msg.event === 459 ? 'candidate' : 'interviewer'
          persistedText.current = msg.persisted ? speaker + msg.text.trim() : null
          if (msg.type === 'ready') {
            updateStatus('connected')
            setTurnStatus('user')
          } else if (msg.type === 'greeting') {
            const text = msg.text || msg.content || ''
            if (text) {
              appendMessage('interviewer', text)
            }
          } else if (msg.type === 'event') {
            if (msg.event === 451) {
              const results: Array<{ text: string }> = msg.data?.results || []
              const text = msg.text || results.map((r) => r.text).join('')
              if (text) {
                handleCandidateText(text, msg.is_final)
              }
            } else if (msg.event === 459) {
              const text = msg.text || msg.data?.text || ''
              if (text) {
                handleCandidateText(text, true)
              } else {
                flushLiveText('candidate')
              }
            } else if (msg.event === 550) {
              const text = msg.text || msg.data?.content || msg.data?.text || ''
              if (text) {
                handleStreamingText('interviewer', text, msg.is_final)
              }
            } else if (msg.event === 559) {
              const text = msg.text || msg.data?.content || msg.data?.text || ''
              if (text) {
                handleStreamingText('interviewer', text, true)
              } else {
                flushLiveText('interviewer')
              }
            } else if (msg.text) {
              handleStreamingText('interviewer', msg.text, msg.is_final)
            }
          } else if (msg.type === 'error') {
            userStoppedRef.current = true
            updateStatus('error')
          }
        } catch { /* ignore non-JSON */ }
      }

      ws.onerror = () => {
        userStoppedRef.current = true
        updateStatus('error')
      }

      ws.onclose = () => {
        if (wsRef.current) {
          wsRef.current = null
          if (!userStoppedRef.current) {
            updateStatus('idle')
          }
        }
      }

      await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error(t('timeout'))), 10000)
        const origOnOpen = ws.onopen
        ws.onopen = () => {
          clearTimeout(timer)
          origOnOpen?.call(ws, {} as Event)
          resolve()
        }
      })

      sendTimerRef.current = window.setInterval(() => {
        if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return
        const nextChunk = sendQueueRef.current.shift()
        if (nextChunk) {
          wsRef.current.send(nextChunk)
        }
      }, 100)

      const source = ctx.createMediaStreamSource(stream)
      const processor = ctx.createScriptProcessor(4096, 1, 1)
      const gain = ctx.createGain()
      gain.gain.value = 0
      sourceRef.current = source
      processorRef.current = processor
      gainRef.current = gain
      processor.onaudioprocess = (e) => {
        const inputData = e.inputBuffer.getChannelData(0)
        enqueueInputAudio(inputData, ctx.sampleRate)
      }
      source.connect(processor)
      processor.connect(gain)
      gain.connect(ctx.destination)
    } catch {
      userStoppedRef.current = true
      updateStatus('error')
    }
  }, [
    enqueueInputAudio,
    flushLiveText,
    handleCandidateText,
    handleStreamingText,
    selectedDeviceId,
    sessionId,
    playPcmChunk,
    stopAll,
    updateStatus,
    appendMessage,
  ])

  useEffect(() => {
    if (!autoStart || !sessionId || status !== 'idle' || userStoppedRef.current) return
    startVoice().catch(() => {})
  }, [autoStart, sessionId, startVoice, status])

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages, liveMessages])

  const micBars = Array.from({ length: 12 }, (_, i) => {
    const threshold = (i + 1) / 12
    return inputLevel * 5 > threshold
  })
  const visibleLiveMessages = [liveMessages.interviewer, liveMessages.candidate]
    .filter((message): message is ConversationMessage => Boolean(message))
  const hasVisibleInterviewMessages = messages.length > 0 || visibleLiveMessages.length > 0
  const hasPersistedInterviewHistory = (interviewSession?.turns?.length || 0) > 0
  const hasStartedInterviewSession = Boolean(interviewSession?.started_at)
    || interviewSession?.status === 'in_progress'
    || interviewSession?.status === 'waiting_user_answer'
  const shouldContinueInterview = hasVisibleInterviewMessages
    || hasPersistedInterviewHistory
    || hasStartedInterviewSession

  return (
    <>
      <style>{`
        @keyframes soundwave {
          0%, 100% { transform: scaleY(0.25); }
          50% { transform: scaleY(1); }
        }
        @keyframes blink-cursor {
          0%, 100% { opacity: 1; }
          50% { opacity: 0; }
        }
        @keyframes fade-in-up {
          from { opacity: 0; transform: translateY(10px); }
          to   { opacity: 1; transform: translateY(0); }
        }
        @keyframes pulse-dot {
          0%, 100% { opacity: 1; }
          50% { opacity: 0.4; }
        }
        @keyframes prompt-dot {
          0%, 80%, 100% { transform: scale(0.75); opacity: 0.45; }
          40% { transform: scale(1); opacity: 1; }
        }
        .wave-bar {
          animation: soundwave 0.75s ease-in-out infinite;
          transform-origin: bottom;
        }
        .blink-cursor {
          animation: blink-cursor 1s ease-in-out infinite;
        }
        .msg-enter {
          animation: fade-in-up 0.25s ease-out forwards;
        }
        .pulse-dot {
          animation: pulse-dot 1.5s ease-in-out infinite;
        }
        .prompt-dot {
          animation: prompt-dot 1.1s ease-in-out infinite;
        }
      `}</style>

      <div className="flex flex-col h-full">

        {/* ── Conversation ──────────────────────────────── */}
        <div
          className="flex-1 overflow-y-auto bg-white"
        >
          <div className="mx-auto w-full max-w-4xl px-5 pt-6 pb-[25px] space-y-5 min-h-full">
          {status === 'connecting' ? (
            <div className="fixed inset-0 z-40 flex items-center justify-center pointer-events-none select-none">
              <div
                className="flex items-center gap-2 px-5 py-3 text-sm font-medium"
                style={{
                  backgroundColor: '#eef0f3',
                  color: '#5b616e',
                  borderRadius: '56px',
                }}
              >
                <span
                  className="w-3 h-3 rounded-full border-2 border-t-transparent animate-spin"
                  style={{ borderColor: '#0052ff', borderTopColor: 'transparent' }}
                />
                {t('connecting')}
              </div>
            </div>
          ) : messages.length === 0 && visibleLiveMessages.length === 0 ? (
            <div className="h-full" />
          ) : (
            <>
              {[...messages, ...visibleLiveMessages].map((msg, idx) => {
                const isInterviewer = msg.role === 'interviewer'
                const isLive = visibleLiveMessages.includes(msg)
                return (
                  <div
                    key={msg.id}
                    className={`msg-enter flex ${isInterviewer ? 'justify-start' : 'justify-end'}`}
                    style={{ animationDelay: `${Math.min(idx * 0.03, 0.15)}s` }}
                  >
                    {/* Bubble */}
                    <div className="flex flex-col gap-1 max-w-[72%]">
                      <div
                        className={`px-4 py-3 text-sm leading-relaxed rounded-2xl ${
                          isInterviewer
                            ? 'rounded-tl-md'
                            : 'rounded-tr-md text-white'
                        }`}
                        style={{
                          backgroundColor: isInterviewer
                            ? '#eef0f3'
                            : '#0052ff',
                          color: isInterviewer ? '#0a0b0d' : '#ffffff',
                        }}
                      >
                        <span className="whitespace-pre-wrap">{msg.content}</span>
                        {isLive && (
                          <span className="blink-cursor ml-0.5" style={{ color: '#578bfa' }}>|</span>
                        )}
                      </div>
                    </div>
                  </div>
                )
              })}
              <div ref={messagesEndRef} />
            </>
          )}
          </div>
        </div>

        {/* ── Control Bar ───────────────────────────────── */}
        <div
          className="relative border-t bg-white"
          style={{ borderColor: 'rgba(91,97,110,0.2)' }}
        >
          {status === 'connected' && turnStatus === 'user' && (
            <div
              className="absolute left-1/2 bottom-full mb-3 -translate-x-1/2"
            >
              <span className="flex items-center gap-2">
                {[0, 1, 2].map((index) => (
                  <span
                    key={index}
                    className="prompt-dot h-2 w-2 rounded-full"
                    style={{
                      backgroundColor: '#0052ff',
                      animationDelay: `${index * 0.14}s`,
                    }}
                  />
                ))}
              </span>
            </div>
          )}

          {/* Mic level + device selector */}
          <div className="absolute right-5 top-1/2 flex -translate-y-1/2 items-center justify-end gap-2 min-w-0">
            {/* Mic level bars */}
            <div className="flex h-10 items-center gap-[2px]">
              {micBars.map((active, i) => (
                <div
                  key={i}
                  className="w-[3px] rounded-full transition-all duration-75"
                  style={{
                    height: active ? `${6 + (i / 11) * 14}px` : '4px',
                    backgroundColor: active ? '#0052ff' : 'rgba(91,97,110,0.3)',
                  }}
                />
              ))}
            </div>
            {audioDevices.length > 0 && (
              <div className="relative">
                <button
                  type="button"
                  onClick={() => setShowDeviceMenu((v) => !v)}
                  className="p-2 rounded-xl transition-colors"
                  style={{ color: '#5b616e' }}
                  onMouseEnter={(e) => { e.currentTarget.style.backgroundColor = '#eef0f3' }}
                  onMouseLeave={(e) => { e.currentTarget.style.backgroundColor = 'transparent' }}
                  title={t('microphone')}
                >
                  <Cog6ToothIcon className="w-4 h-4" />
                </button>
                {showDeviceMenu && (
                  <div
                    className="absolute bottom-full right-0 mb-2 w-64 rounded-2xl overflow-hidden z-50"
                    style={{
                      backgroundColor: '#ffffff',
                      border: '1px solid rgba(91,97,110,0.2)',
                      boxShadow: '0 8px 24px rgba(0,0,0,0.08)',
                    }}
                  >
                    <p className="px-4 pt-3 pb-1 text-xs font-semibold uppercase tracking-wider" style={{ color: '#5b616e' }}>{t('microphone')}</p>
                    {[{ deviceId: '', label: t('defaultMicrophone') }, ...audioDevices].map((d, i) => (
                      <button
                        key={d.deviceId || i}
                        type="button"
                        onClick={() => { setSelectedDeviceId(d.deviceId); setShowDeviceMenu(false) }}
                        className="w-full text-left px-4 py-2.5 text-sm font-medium transition-colors"
                        style={{
                          color: selectedDeviceId === d.deviceId ? '#0052ff' : '#0a0b0d',
                          backgroundColor: selectedDeviceId === d.deviceId ? 'rgba(0,82,255,0.08)' : 'transparent',
                        }}
                        onMouseEnter={(e) => { if (selectedDeviceId !== d.deviceId) e.currentTarget.style.backgroundColor = '#eef0f3' }}
                        onMouseLeave={(e) => { if (selectedDeviceId !== d.deviceId) e.currentTarget.style.backgroundColor = 'transparent' }}
                      >
                        {d.label || `${t('microphone')} ${i}`}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="relative mx-auto flex min-h-[72px] w-full max-w-4xl items-center justify-center px-5 py-4">
            {/* Primary controls */}
            <div className="flex items-center gap-3">
              {status === 'idle' && (
                <>
                  <button
                    type="button"
                    onClick={startVoice}
                    disabled={!sessionId}
                    className="flex items-center gap-2 px-5 py-2.5 text-sm font-semibold text-white transition-all disabled:opacity-40 disabled:cursor-not-allowed focus:outline-none focus:ring-2 focus:ring-black"
                    style={{
                      backgroundColor: '#0052ff',
                      borderRadius: '56px',
                      border: '1px solid #0052ff',
                      letterSpacing: '0.01em',
                    }}
                    onMouseEnter={(e) => { if (!e.currentTarget.disabled) { e.currentTarget.style.backgroundColor = '#578bfa'; e.currentTarget.style.borderColor = '#578bfa' } }}
                    onMouseLeave={(e) => { e.currentTarget.style.backgroundColor = '#0052ff'; e.currentTarget.style.borderColor = '#0052ff' }}
                  >
                    <MicrophoneIcon className="w-3.5 h-3.5" />
                    {sessionId ? (shouldContinueInterview ? t('continue') : t('start')) : t('preparing')}
                  </button>
                  {shouldContinueInterview && canEndInterview && onEndInterview && (
                    <button
                      type="button"
                      onClick={onEndInterview}
                      disabled={isEndingInterview}
                      className="flex items-center gap-2 px-5 py-2.5 text-sm font-semibold transition-colors disabled:cursor-not-allowed disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-black"
                      style={{
                        backgroundColor: '#eef0f3',
                        borderRadius: '56px',
                        border: '1px solid #eef0f3',
                        color: '#0a0b0d',
                        letterSpacing: '0.01em',
                      }}
                      onMouseEnter={(e) => { if (!e.currentTarget.disabled) { e.currentTarget.style.backgroundColor = '#282b31'; e.currentTarget.style.borderColor = '#282b31'; e.currentTarget.style.color = '#ffffff' } }}
                      onMouseLeave={(e) => { e.currentTarget.style.backgroundColor = '#eef0f3'; e.currentTarget.style.borderColor = '#eef0f3'; e.currentTarget.style.color = '#0a0b0d' }}
                    >
                      <PhoneXMarkIcon className="w-3.5 h-3.5" />
                      {isEndingInterview ? t('endingInterview') : t('endInterview')}
                    </button>
                  )}
                </>
              )}

              {status === 'error' && (
                <button
                  type="button"
                  onClick={() => { stopAll(); startVoice() }}
                  className="flex items-center gap-2 px-6 py-3 text-base font-semibold transition-colors focus:outline-none focus:ring-2 focus:ring-black"
                  style={{
                    backgroundColor: '#eef0f3',
                    borderRadius: '56px',
                    border: '1px solid #eef0f3',
                    color: '#0a0b0d',
                    letterSpacing: '0.01em',
                  }}
                  onMouseEnter={(e) => { e.currentTarget.style.backgroundColor = '#578bfa'; e.currentTarget.style.borderColor = '#578bfa'; e.currentTarget.style.color = '#ffffff' }}
                  onMouseLeave={(e) => { e.currentTarget.style.backgroundColor = '#eef0f3'; e.currentTarget.style.borderColor = '#eef0f3'; e.currentTarget.style.color = '#0a0b0d' }}
                >
                  {t('retry')}
                </button>
              )}

              {status === 'connected' && (
                <button
                  type="button"
                  onClick={() => stopAll(true)}
                  className="flex items-center gap-2 px-5 py-2.5 text-sm font-semibold text-white transition-colors focus:outline-none focus:ring-2 focus:ring-black"
                  style={{
                    backgroundColor: '#282b31',
                    borderRadius: '56px',
                    border: '1px solid #282b31',
                    letterSpacing: '0.01em',
                  }}
                  onMouseEnter={(e) => { e.currentTarget.style.backgroundColor = '#578bfa'; e.currentTarget.style.borderColor = '#578bfa' }}
                  onMouseLeave={(e) => { e.currentTarget.style.backgroundColor = '#282b31'; e.currentTarget.style.borderColor = '#282b31' }}
                >
                  <PhoneXMarkIcon className="w-3.5 h-3.5" />
                  {t('hangup')}
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </>
  )
}

type ReportData = NonNullable<InterviewSession['report_data']>
type ReportLearningPlan = NonNullable<ReportData['learning_plan']>
type ReportLearningPriority = NonNullable<ReportLearningPlan['learning_priorities']>[number]
type ReportRoadmapPhase = NonNullable<ReportLearningPlan['improvement_roadmap']>[number]

// 报告色彩系统，与应用主色调 #0052ff 统一。
const RD = {
  bg: '#f9fafb',
  surface: '#FFFFFF',
  surface2: '#F6F6F6',
  border: 'rgba(91,97,110,0.2)',
  text: '#0a0b0d',
  textMuted: '#5b616e',
  textFaint: '#9ca3af',
  blue: '#5b616e',
  blueLight: '#eef0f3',
  green: '#0BA77A',
  greenLight: '#EAFBF3',
  amber: '#0052ff',
  amberLight: 'rgba(0,82,255,0.06)',
  red: '#F05252',
  redLight: '#FFF1F1',
  yellow: '#0052ff',
  yellowLight: 'rgba(0,82,255,0.06)',
  dark: '#282b31',
} as const

type ReportTranslator = ReturnType<typeof useTranslations<'interview.report'>>

// 用于仅从有效维度分数计算综合评分。
function computeOverallScore(dimensions: ReportData['dimensions'] = []): number | null {
  const scored = (dimensions ?? []).filter(d => typeof d.score === 'number' && d.score >= 1 && d.score <= 5)
  if (scored.length > 0) {
    const avg = scored.reduce((s, d) => s + (d.score || 0), 0) / scored.length
    return Math.round(avg * 20)
  }
  return null
}

// 用于把日期格式化为报告头部展示文本。
function formatReportDate(value?: string): string {
  if (!value) return ''
  const date = new Date(value.includes('Z') ? value : `${value}Z`)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

// 用于计算报告头部展示的面试时长。
function reportDuration(t: ReportTranslator, session?: InterviewSession): string {
  if (!session?.started_at) return '—'
  const start = new Date(session.started_at.includes('Z') ? session.started_at : `${session.started_at}Z`).getTime()
  const endValue = session.ended_at || session.started_at
  const end = new Date(endValue.includes('Z') ? endValue : `${endValue}Z`).getTime()
  if (Number.isNaN(start) || Number.isNaN(end)) return '—'
  const minutes = Math.max(1, Math.round((end - start) / 60000))
  return t('minutes', { count: minutes })
}

// 用于把报告中的首个岗位名称作为标题。
function reportTitle(t: ReportTranslator, data: ReportData, session?: InterviewSession): string {
  return data.job_match?.target_title || session?.target_title || t('general')
}

// 用于渲染报告头部的元信息行。
function ScreenshotInfoItem({ icon, label, value }: { icon: string; label: string; value: string }) {
  return (
    <div style={{ border: `1px solid ${RD.border}`, borderRadius: 8, background: RD.surface, padding: '14px 16px' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8, color: RD.textMuted, fontSize: 13 }}>
        <span style={{ width: 18, color: RD.amber, fontSize: 16 }}>{icon}</span>
        <span>{label}</span>
      </div>
      <strong style={{ display: 'block', color: RD.text, fontSize: 15, lineHeight: 1.4 }}>{value}</strong>
    </div>
  )
}


// 用于把分数映射成等级文案。
function scoreGrade(t: ReportTranslator, score: number): string {
  if (score >= 80) return t('excellent')
  if (score >= 60) return t('good')
  if (score >= 40) return t('improve')
  return t('weak')
}

// 用于渲染环形评分图，分数等级标注在圆心内。
function ScoreRing({ score }: { score: number }) {
  const t = useTranslations('interview.report')
  const size = 196
  const strokeWidth = 13
  const r = size / 2 - strokeWidth / 2 - 3
  const cx = size / 2
  const cy = size / 2
  const circumference = 2 * Math.PI * r
  const dashoffset = circumference * (1 - Math.max(0, Math.min(100, score)) / 100)
  const ringColor = score >= 70 ? RD.green : score >= 40 ? '#f59e0b' : RD.red
  const grade = scoreGrade(t, score)

  return (
    <svg
      width={size} height={size}
      viewBox={`0 0 ${size} ${size}`}
      style={{ display: 'block', filter: `drop-shadow(0 2px 14px ${ringColor}30)` }}
    >
      {/* Track */}
      <circle cx={cx} cy={cy} r={r} fill="none" stroke={RD.blueLight} strokeWidth={strokeWidth} />
      {/* Filled arc */}
      <circle
        cx={cx} cy={cy} r={r}
        fill="none"
        stroke={ringColor}
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeDasharray={circumference}
        strokeDashoffset={dashoffset}
        transform={`rotate(-90 ${cx} ${cy})`}
      />
      {/* Score number — dominantBaseline=central 确保文字块垂直居中 */}
      <text x={cx} y={cy - 12} textAnchor="middle" dominantBaseline="central"
        style={{ fontSize: 52, fontWeight: 800, fill: RD.text, fontFamily: 'inherit', letterSpacing: '-1px' }}>
        {score}
      </text>
      {/* Grade label */}
      <text x={cx} y={cy + 24} textAnchor="middle" dominantBaseline="central"
        style={{ fontSize: 14, fontWeight: 700, fill: ringColor, fontFamily: 'inherit' }}>
        {grade}
      </text>
    </svg>
  )
}

// 用于渲染报告头部右侧的得分概览。
function ScreenshotScorePanel({ score, verdict }: { score: number | null; verdict: string }) {
  const t = useTranslations('interview.report')
  const ringColor = score === null ? RD.textMuted : score >= 70 ? RD.green : score >= 40 ? '#d97706' : RD.red

  return (
    <aside style={{
      border: `1px solid ${RD.border}`,
      borderRadius: 16,
      background: '#fff',
      padding: '24px 24px 22px',
      boxShadow: '0 2px 16px rgba(10,11,13,0.06)',
      display: 'flex',
      flexDirection: 'column',
    }}>
      {/* Header row */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 0 }}>
        <span style={{ fontSize: 11, fontWeight: 600, color: RD.textFaint, letterSpacing: '0.1em', textTransform: 'uppercase' }}>
          {t('overview')}
        </span>
        <span style={{
          fontSize: 11, fontWeight: 600, padding: '3px 9px',
          borderRadius: 999,
          background: `${ringColor}14`,
          color: ringColor,
          letterSpacing: '0.04em',
        }}>
          {score === null ? t('assessment') : t('overall')}
        </span>
      </div>

      {/* Ring — flex:1 让它占满中间剩余空间并居中 */}
      <div style={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '12px 0' }}>
        {score === null ? t('unscored') : <ScoreRing score={score} />}
      </div>

      {/* Verdict pinned to bottom, centered */}
      <div style={{ textAlign: 'center' }}>
        <div style={{ height: 1, background: RD.border, marginBottom: 16 }} />
        <span style={{ display: 'block', fontSize: 11, color: RD.textFaint, letterSpacing: '0.08em', textTransform: 'uppercase', marginBottom: 6 }}>
          {t('verdict')}
        </span>
        <strong style={{ fontSize: 17, color: ringColor, lineHeight: 1.3 }}>{verdict}</strong>
      </div>
    </aside>
  )
}

// 用于渲染报告头部的简短结论文案。
function reportHeroSummary(data: ReportData): string {
  return data.candidate_verdict?.reason || data.interviewer_evaluation?.overall || data.summary || '—'
}

// 用于渲染报告头部的结论标签。
function reportVerdictLabel(t: ReportTranslator, data: ReportData): string {
  return data.candidate_verdict?.label || data.candidate_verdict?.level || t('unscored')
}

// 用于渲染报告头部的元信息网格。
function ScreenshotHeroMetaGrid({ title, session, turns }: { title: string; session?: InterviewSession; turns: InterviewSession['turns'] }) {
  const t = useTranslations('interview.report')
  return (
    <div className="report-meta-grid" style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', rowGap: 14, columnGap: 14 }}>
      <ScreenshotInfoItem icon="▱" label={t('type')} value={t('general')} />
      <ScreenshotInfoItem icon="▣" label={t('role')} value={title} />
      <ScreenshotInfoItem icon="◷" label={t('duration')} value={reportDuration(t, session)} />
      <ScreenshotInfoItem icon="▤" label={t('questions')} value={t('count', { count: turns.length })} />
      <ScreenshotInfoItem icon="□" label={t('date')} value={formatReportDate(session?.ended_at || session?.started_at) || '-'} />
    </div>
  )
}

// 用于渲染截图顶部的报告横幅。
function ScreenshotReportHero({ data, session, turns }: { data: ReportData; session?: InterviewSession; turns: InterviewSession['turns'] }) {
  const t = useTranslations('interview.report')
  const title = reportTitle(t, data, session)
  const score = computeOverallScore(data.dimensions)
  const verdict = reportVerdictLabel(t, data)
  return (
    <section style={{ position: 'relative', padding: '54px 56px 46px', overflow: 'hidden', background: 'linear-gradient(180deg, #FFFFFF 0%, #FAFAFA 100%)', borderBottom: `1px solid ${RD.border}` }}>
      <div aria-hidden="true" style={{ position: 'absolute', left: 0, top: 0, width: 8, height: '100%', background: RD.yellow }} />
      <div aria-hidden="true" style={{ position: 'absolute', right: 48, top: 40, width: 96, height: 96, borderRadius: '50%', background: RD.yellowLight }} />
      <div className="report-hero-grid" style={{ display: 'grid', gridTemplateColumns: '1fr 390px', gap: 44, position: 'relative', alignItems: 'stretch' }}>
        <div>
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 8, border: `1px solid ${RD.border}`, borderRadius: 999, background: '#fff', color: RD.textMuted, fontSize: 13, fontWeight: 800, padding: '7px 12px', marginBottom: 22 }}>
            <span style={{ width: 8, height: 8, borderRadius: '50%', background: RD.yellow }} />
            {t('title')}
          </div>
          <h1 style={{ margin: '0 0 18px', fontSize: 36, lineHeight: 1.2, fontWeight: 800, color: RD.text }}>{title}</h1>
          <p style={{ margin: '0 0 30px', maxWidth: 720, color: RD.textMuted, fontSize: 16, lineHeight: 1.8 }}>{reportHeroSummary(data)}</p>
          <ScreenshotHeroMetaGrid title={title} session={session} turns={turns} />
        </div>
        <ScreenshotScorePanel score={score} verdict={verdict} />
      </div>
    </section>
  )
}

// 用于渲染截图风格的区块标题。
function ScreenshotSectionTitle({ icon, title }: { icon: string; title: string }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 18 }}>
      <span style={{ fontSize: 26, color: RD.text }}>{icon}</span>
      <h2 style={{ margin: 0, fontSize: 26, lineHeight: 1.2, fontWeight: 800, color: RD.text }}>{title}</h2>
    </div>
  )
}

// 用于渲染带标题的彩色列表卡片。
function ScreenshotListCard({ title, icon, items, tone }: { title: string; icon: string; items: string[]; tone: 'amber' | 'green' }) {
  const t = useTranslations('interview.report')
  const color = tone === 'green' ? RD.green : RD.amber
  const bg = tone === 'green' ? RD.greenLight : RD.amberLight
  const border = tone === 'green' ? '#A8EFD2' : 'rgba(0,82,255,0.24)'
  return (
    <div style={{ background: bg, border: `1px solid ${border}`, borderRadius: 10, padding: '22px 24px', minHeight: 212 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 14, color }}>
        <span style={{ fontSize: 18 }}>{icon}</span>
        <strong style={{ fontSize: 16 }}>{title}</strong>
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        {(items.length > 0 ? items : [t('none')]).map((item, index) => (
          <div key={index} style={{ display: 'flex', gap: 10, color: RD.textMuted, fontSize: 14, lineHeight: 1.65 }}>
            <span style={{ color, flexShrink: 0 }}>•</span>
            <span>{item}</span>
          </div>
        ))}
      </div>
    </div>
  )
}

// 用于给学习优先级标签选择报告色彩。
function learningLevelStyle(level: string): { bg: string; color: string } {
  if (level === '高' || level === 'High') return { bg: RD.redLight, color: RD.red }
  if (level === '低' || level === 'Low') return { bg: RD.blueLight, color: RD.blue }
  return { bg: RD.yellowLight, color: RD.amber }
}

// 用于把旧报告中的训练建议兜底转成学习规划。
function reportLearningPlan(t: ReportTranslator, data: ReportData): ReportLearningPlan {
  const priorities = data.learning_plan?.learning_priorities || []
  const roadmap = data.learning_plan?.improvement_roadmap || []
  if (priorities.length > 0 || roadmap.length > 0) return { learning_priorities: priorities, improvement_roadmap: roadmap }
  if ((data.next_training_plan || []).length === 0) return { learning_priorities: [], improvement_roadmap: [] }
  return {
    learning_priorities: [],
    improvement_roadmap: [{ phase: t('immediate'), timeframe: '', items: data.next_training_plan || [] }],
  }
}

// 用于渲染学习重点标签。
function ScreenshotLearningPriority({ priority }: { priority: ReportLearningPriority }) {
  const t = useTranslations('interview.report')
  const style = learningLevelStyle(priority.level)
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', borderRadius: 999, background: style.bg, color: style.color, fontSize: 15, fontWeight: 800, padding: '8px 16px' }}>
      {priority.topic}{priority.level && t('parentheses', { value: priority.level })}
    </span>
  )
}

// 用于渲染学习路线图中的一个阶段。
function ScreenshotRoadmapPhase({ phase, isLast }: { phase: ReportRoadmapPhase; isLast: boolean }) {
  const t = useTranslations('interview.report')
  return (
    <div style={{ display: 'grid', gridTemplateColumns: '44px 1fr', gap: 12, position: 'relative' }}>
      {!isLast && <div style={{ position: 'absolute', left: 20, top: 34, bottom: -24, width: 3, background: RD.yellow }} />}
      <div style={{ position: 'relative', zIndex: 1, width: 26, height: 26, borderRadius: '50%', border: `3px solid ${RD.yellow}`, background: RD.surface, marginTop: 2 }} />
      <div style={{ paddingBottom: isLast ? 0 : 22 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: 12 }}>
          <strong style={{ color: RD.text, fontSize: 17 }}>{phase.phase}</strong>
          <span style={{ color: RD.textFaint, fontSize: 14 }}>{phase.timeframe && t('parentheses', { value: phase.timeframe })}</span>
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {(phase.items || []).map((item, index) => (
            <div key={index} style={{ display: 'flex', gap: 10, color: RD.textMuted, fontSize: 14, lineHeight: 1.75 }}>
              <span style={{ color: RD.yellow, flexShrink: 0 }}>•</span>
              <span>{item}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}

// 用于渲染学习规划右侧的轻量插画。
function ScreenshotLearningIllustration() {
  return (
    <div aria-hidden="true" style={{ position: 'relative', minHeight: 300 }}>
      <div style={{ position: 'absolute', right: 52, top: 42, width: 170, height: 120, borderRadius: 24, background: RD.yellowLight }} />
      <div style={{ position: 'absolute', right: 86, top: 78, width: 100, height: 70, border: `2px solid ${RD.textMuted}`, background: '#fff' }} />
      <div style={{ position: 'absolute', right: 110, top: 100, color: RD.text, fontSize: 30, fontWeight: 900 }}>{'</>'}</div>
      <div style={{ position: 'absolute', right: 246, top: 72, width: 150, height: 10, background: '#DADDE0' }} />
      <div style={{ position: 'absolute', right: 206, top: 104, width: 190, height: 10, background: RD.yellow }} />
      <div style={{ position: 'absolute', right: 236, top: 136, width: 160, height: 10, background: '#DADDE0' }} />
      <div style={{ position: 'absolute', right: 128, bottom: 34, width: 300, height: 22, borderRadius: '50%', background: '#DADDE0' }} />
      <div style={{ position: 'absolute', right: 178, bottom: 70, width: 132, height: 96, borderRadius: '60px 60px 18px 18px', background: RD.yellow }} />
      <div style={{ position: 'absolute', right: 210, bottom: 102, width: 64, height: 64, borderRadius: '50%', background: RD.dark, color: '#fff', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 24, fontWeight: 900 }}>{'</>'}</div>
    </div>
  )
}

// 用于渲染报告中的学习规划与建议。
function ScreenshotLearningPlanSection({ plan }: { plan: ReportLearningPlan }) {
  const t = useTranslations('interview.report')
  if ((plan.learning_priorities || []).length === 0 && (plan.improvement_roadmap || []).length === 0) return null
  return (
    <section style={{ marginBottom: 46 }}>
      <ScreenshotSectionTitle icon="▱" title={t('plan')} />
      {(plan.learning_priorities || []).length > 0 && (
        <>
          <h3 style={{ margin: '8px 0 14px', color: RD.text, fontSize: 17 }}>{t('focus')}</h3>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 14, marginBottom: 30 }}>
            {(plan.learning_priorities || []).map((priority, index) => (
              <ScreenshotLearningPriority key={`${priority.topic}-${index}`} priority={priority} />
            ))}
          </div>
        </>
      )}
      <div className="report-hero-grid" style={{ display: 'grid', gridTemplateColumns: '1fr 420px', gap: 36, alignItems: 'center' }}>
        <div>
          <h3 style={{ margin: '0 0 18px', color: RD.text, fontSize: 17 }}>{t('roadmap')}</h3>
          {(plan.improvement_roadmap || []).map((phase, index, phases) => (
            <ScreenshotRoadmapPhase key={`${phase.phase}-${index}`} phase={phase} isLast={index === phases.length - 1} />
          ))}
        </div>
        <ScreenshotLearningIllustration />
      </div>
    </section>
  )
}

// 用于渲染截图风格的灰底说明块。
function ScreenshotTextBlock({ icon, title, children }: { icon: string; title: string; children: ReactNode }) {
  return (
    <section style={{ background: RD.surface2, borderRadius: 8, borderLeft: `4px solid ${RD.yellow}`, padding: '20px 22px', marginBottom: 22 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 14, color: RD.text }}>
        <span style={{ color: RD.yellow, fontSize: 18 }}>{icon}</span>
        <strong style={{ fontSize: 16 }}>{title}</strong>
      </div>
      <div style={{ color: RD.textMuted, fontSize: 14, lineHeight: 1.85 }}>{children}</div>
    </section>
  )
}

// 用于渲染截图风格的单题报告。
function ScreenshotQuestionReview({ turn, index, rewrite }: { turn: InterviewSession['turns'][number]; index: number; rewrite?: NonNullable<ReportData['answer_rewrites']>[number] }) {
  const t = useTranslations('interview.report')
  const thinking = turn.evaluation?.advice || '—'
  return (
    <article style={{ borderTop: `1px solid ${RD.border}`, padding: '28px 30px 38px' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 26 }}>
        <span style={{ background: RD.yellowLight, color: RD.amber, borderRadius: 4, padding: '6px 12px', fontSize: 14, fontWeight: 800 }}>{t('question', { count: index + 1 })}</span>
      </div>
      <p style={{ margin: '0 0 22px', color: RD.text, fontSize: 16, lineHeight: 1.8, fontWeight: 700 }}>{turn.question}</p>
      <div style={{ marginBottom: 22 }}>
        <strong style={{ display: 'block', marginBottom: 10, color: RD.text, fontSize: 15 }}>{t('answer')}</strong>
        <div style={{ background: '#F3F3F3', borderRadius: 8, padding: '18px 20px', color: RD.textMuted, fontSize: 15, lineHeight: 1.8 }}>
          {turn.answer || t('unanswered')}
        </div>
      </div>
      <ScreenshotTextBlock icon="□" title={t('feedback')}>
        {turn.evaluation?.summary || rewrite?.original_problem || t('missing')}
      </ScreenshotTextBlock>
      <ScreenshotTextBlock icon="○" title={t('approach')}>
        <div>{thinking}</div>
        {(turn.expected_points || []).length > 0 && (
          <div style={{ marginTop: 14 }}>
            <strong style={{ display: 'block', color: RD.text, marginBottom: 8 }}>{t('keyPoints')}</strong>
            {(turn.expected_points || []).map((point, pointIndex) => (
              <div key={pointIndex} style={{ display: 'flex', gap: 10, marginTop: 8 }}>
                <span style={{ color: RD.yellow }}>•</span>
                <span>{point}</span>
              </div>
            ))}
          </div>
        )}
      </ScreenshotTextBlock>
      {rewrite?.recommended_answer && (
        <ScreenshotTextBlock icon="▤" title={t('example')}>
          {rewrite.recommended_answer}
        </ScreenshotTextBlock>
      )}
    </article>
  )
}

// 用于渲染截图风格的完整面试报告。
function ScreenshotReportPreview({ report, turns, session }: { report: InterviewSession['report_data']; turns: InterviewSession['turns']; session?: InterviewSession }) {
  const t = useTranslations('interview.report')
  if (!report) return null

  const data = report as ReportData
  const evaluation = data.interviewer_evaluation
  const observations = evaluation?.key_observations || data.interviewer_risks || []
  const recommendations = evaluation?.core_recommendations || data.next_training_plan || []
  const learningPlan = reportLearningPlan(t, data)
  const rewrites = data.answer_rewrites || []
  const rewriteByIndex = Object.fromEntries(
    rewrites.filter(rewrite => typeof rewrite.turn_index === 'number').map(rewrite => [rewrite.turn_index!, rewrite]),
  ) as Record<number, NonNullable<ReportData['answer_rewrites']>[number]>

  return (
    <>
      <style>{`
        @media (max-width: 960px) {
          .report-hero-grid,
          .report-meta-grid,
          .report-two-column {
            grid-template-columns: 1fr !important;
          }
          .report-main {
            padding-left: 22px !important;
            padding-right: 22px !important;
          }
        }
      `}</style>
      <div style={{ width: '100%', maxWidth: 1366, margin: '0 auto', background: RD.surface, color: RD.text, boxShadow: '0 14px 45px rgba(0,0,0,0.08)' }}>
      <ScreenshotReportHero data={data} session={session} turns={turns} />
      <main className="report-main" style={{ padding: '58px 54px 70px' }}>
        <section style={{ marginBottom: 40 }}>
          <ScreenshotSectionTitle icon="▣" title={t('evaluation')} />
          <p style={{ margin: '0 0 26px', color: RD.text, fontSize: 15, lineHeight: 1.9 }}>
            {evaluation?.overall || data.candidate_verdict?.reason || data.summary || '—'}
          </p>
          <div className="report-two-column" style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 24 }}>
            <ScreenshotListCard title={t('observations')} icon="◎" items={observations} tone="amber" />
            <ScreenshotListCard title={t('recommendations')} icon="✓" items={recommendations} tone="green" />
          </div>
        </section>
        <ScreenshotLearningPlanSection plan={learningPlan} />
        {turns.map((turn, index) => (
          <ScreenshotQuestionReview
            key={turn.id}
            turn={turn}
            index={index}
            rewrite={rewriteByIndex[turn.turn_index]}
          />
        ))}
      </main>
      <footer style={{ display: 'flex', justifyContent: 'center', gap: 52, padding: '0 0 44px' }}>
        <button type="button" style={{ border: `1px solid ${RD.yellow}`, borderRadius: 8, background: RD.yellow, color: '#ffffff', padding: '10px 22px', fontSize: 16, fontWeight: 700 }}>{t('download')}</button>
      </footer>
    </div>
    </>
  )
}

// 用于在完成态展示已经生成的报告。
function CompletedInterviewReview({ session }: { session: InterviewSession }) {
  const t = useTranslations('interview.report')
  const report = session.report_data
  return (
    <div className="flex-1 overflow-y-auto" style={{ background: RD.bg }}>
      <div style={{ width: '100%', padding: '30px 0 64px' }}>
        {report ? (
          <ScreenshotReportPreview report={report} turns={session.turns || []} session={session} />
        ) : (
          <div style={{ background: RD.surface, border: `1px solid ${RD.border}`, borderRadius: 8, color: RD.textMuted, fontSize: 14, margin: '0 auto', maxWidth: 960, padding: 24, textAlign: 'center' }}>
            {t('pending')}
          </div>
        )}
      </div>
    </div>
  )
}

// ── InterviewPage ──────────────────────────────────────────────────────────

// 用于渲染 InterviewPage 组件。
import InterviewArchive from '@/components/InterviewArchive'

// Only expose saved sessions while the live interview service is paused.
export default function InterviewPage() {
  return process.env.NEXT_PUBLIC_INTERVIEWS_ENABLED === 'true' ? <LiveInterviews /> : <InterviewArchive />
}

// Existing live session UI, mounted only when explicitly enabled.
function LiveInterviews() {
  const params = useParams()
  const router = useRouter()
  const searchParams = useSearchParams()
  const t = useTranslations('interview.session')
  const resumeId = Number(params?.id as string)
  const requestedSessionId = Number(searchParams?.get('session') || 0)

  const { isAuthenticated, isLoading: authLoading } = useAuth()
  const [mounted, setMounted] = useState(false)
  const [resume, setResume] = useState<Resume | null>(null)
  const [resumeLoading, setResumeLoading] = useState(true)
  const [digitalHuman, setDigitalHuman] = useState<DigitalHumanConversation | null>(null)
  const [isRedirectingAfterEnd, setIsRedirectingAfterEnd] = useState(false)

  const {
    session,
    isSending,
    error: sessionError,
    endInterview,
  } = useInterviewSession({
    resume,
    enabled: !!resume && isAuthenticated,
    requestedSessionId: requestedSessionId || undefined,
  })
  const shouldAutoStartVoice = (session?.turns?.length || 0) === 0
  const isCompletedSession = session?.status === 'completed'
  const canEndInterview = Boolean(session && !isCompletedSession)

  const handleEndInterview = useCallback(async () => {
    setIsRedirectingAfterEnd(true)
    window.__chatResumeVoiceCleanup?.()
    const ended = await endInterview()
    if (ended) router.push('/interviews')
    if (!ended) setIsRedirectingAfterEnd(false)
  }, [endInterview, router])


  const handlePersistMessage = useCallback((
    role: ConversationMessage['role'],
    content: string,
  ) => {
    if (!session?.id) return
    resumeApi
      .recordInterviewMessage(session.id, { role, text: content })
      .catch(() => {})
  }, [session?.id])

  useEffect(() => { setMounted(true) }, [])

  useEffect(() => {
    if (!resumeId) return
    setResumeLoading(true)
    resumeApi
      .getResume(resumeId)
      .then(setResume)
      .catch(() => setResume(null))
      .finally(() => setResumeLoading(false))
  }, [resumeId])

  useEffect(() => {
    if (!session?.id || session.status === 'completed') return
    if (digitalHuman?.session_id) return
    digitalHumanApi
      .createConversation(session.id)
      .then(setDigitalHuman)
      .catch(() => {})
  }, [digitalHuman?.session_id, session?.id, session?.status])


  if (!mounted || authLoading || resumeLoading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-white">
        <div className="h-8 w-8 animate-spin rounded-full border-2" style={{ borderColor: '#eef0f3', borderTopColor: '#0052ff' }} />
      </div>
    )
  }

  if (!isAuthenticated) {
    router.push('/login')
    return null
  }

  if (!resume) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center gap-4 bg-white">
        <p style={{ color: '#5b616e' }}>{t('resumeMissing')}</p>
        <Link href="/dashboard" className="text-sm font-semibold" style={{ color: '#0052ff' }}>
          {t('home')}
        </Link>
      </div>
    )
  }

  if (isRedirectingAfterEnd) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center gap-3 bg-white">
        <div className="h-8 w-8 animate-spin rounded-full border-2" style={{ borderColor: '#eef0f3', borderTopColor: '#0052ff' }} />
        <p style={{ color: '#5b616e', fontSize: 14, fontWeight: 650 }}>正在返回面试中心...</p>
      </div>
    )
  }

  const interviewTitle = [
    t('title'),
    resume.content.job_application?.target_company,
    resume.content.job_application?.target_title,
  ].filter(Boolean).join(' · ')

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-white">
      {/* Header */}
      <header
        className="flex-shrink-0 flex items-center justify-between gap-3 px-4 sm:px-5 border-b bg-white"
        style={{ borderColor: 'rgba(91,97,110,0.2)', height: 56 }}
      >
        <div className="flex min-w-0 flex-1 items-center gap-2 sm:gap-3">
          <Link
            href="/interviews"
            className="p-2 rounded-xl transition-colors"
            style={{ color: '#5b616e' }}
            onMouseEnter={(e) => { e.currentTarget.style.backgroundColor = '#eef0f3' }}
            onMouseLeave={(e) => { e.currentTarget.style.backgroundColor = 'transparent' }}
          >
            <ArrowLeftIcon className="h-4 w-4" />
          </Link>
          <div className="min-w-0 flex-1">
            <span
              className="text-sm font-semibold leading-tight truncate"
              style={{ color: '#0a0b0d', letterSpacing: '0.01em' }}
            >
              {interviewTitle}
            </span>
          </div>
        </div>

      </header>

      {/* Error banner */}
      {sessionError && (
        <div
          className="flex-shrink-0 px-5 py-2.5 text-xs font-medium border-b"
          style={{
            color: '#0a0b0d',
            backgroundColor: '#eef0f3',
            borderColor: 'rgba(91,97,110,0.2)',
          }}
        >
          {sessionError}
        </div>
      )}

      {/* Voice panel fills remaining height */}
      <div className="flex-1 flex flex-col min-h-0">
        {isCompletedSession && session ? (
          <CompletedInterviewReview session={session} />
        ) : (
          <VoicePanel
            sessionId={digitalHuman?.session_id}
            interviewSession={session}
            onPersistMessage={handlePersistMessage}
            autoStart={shouldAutoStartVoice}
            canEndInterview={canEndInterview}
            isEndingInterview={isSending}
            onEndInterview={handleEndInterview}
          />
        )}
      </div>
    </div>
  )
}

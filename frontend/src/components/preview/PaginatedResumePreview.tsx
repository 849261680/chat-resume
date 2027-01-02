'use client'
// 用于提供 components/preview/PaginatedResumePreview.tsx 模块。

import React, { ReactNode, useCallback, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react'
import { pageFragments, useLineBasedPagination, measureRenderableLines, A4_HEIGHT, A4_WIDTH, PAGE_PADDING } from './hooks/useLineBasedPagination'
import { useSmartFit } from './hooks/useSmartFit'
import ResumePage from './ResumePage'
import PersonalInfoPreview from './sections/PersonalInfoPreview'
import SummaryPreview from './sections/SummaryPreview'
import EducationPreview from './sections/EducationPreview'
import WorkExperiencePreview from './sections/WorkExperiencePreview'
import SkillsPreview from './sections/SkillsPreview'
import ProjectsPreview from './sections/ProjectsPreview'
import type { ResumeContent } from '@/types/resume'
import type { ModuleConfig, ResumeModule, ResumeTemplateStyle } from '@/types/resumeLayout'
import { DEFAULT_LAYOUT_CONFIG, buildModuleConfig, buildVisibleModuleConfig } from '@/lib/resumeLayoutConfig'
import { useTranslations } from 'next-intl'

const SECTION_ID_MAP: Record<ResumeModule, string> = {
  personal: 'personal-info-section',
  summary: 'summary-section',
  education: 'education-section',
  work: 'work-experience-section',
  skills: 'skills-section',
  projects: 'projects-section',
  open_source: 'open-source-section'
}
const PAGE_CONTENT_WIDTH = A4_WIDTH - PAGE_PADDING * 2
const SECTION_GAP_STYLE = 'calc(9px + var(--spacing-scale, 1) * 3px)'

// 用于按预览容器宽度计算 A4 页面缩放比例。
function calculatePreviewScale(container: HTMLElement, viewportPadding: number) {
  const availableWidth = container.clientWidth - viewportPadding * 2
  const widthScale = availableWidth / A4_WIDTH
  return Math.min(3.0, Math.max(0.3, widthScale))
}


interface PaginatedResumePreviewProps {
  content: ResumeContent
  moduleOrder?: ModuleConfig[]
  spacingScale?: number
  templateStyle?: ResumeTemplateStyle
  onSpacingScaleChange?: (scale: number) => void
  onTotalPagesChange?: (n: number) => void
  onRenderReady?: (ready: boolean) => void
  smartFitTriggerRef?: React.MutableRefObject<(() => Promise<import('./hooks/useSmartFit').SmartFitResult>) | null>
  thumbnail?: boolean
  viewportPadding?: number
  isContainerResizing?: boolean
}

// 用于渲染 PaginatedResumePreview 组件。
export default function PaginatedResumePreview({
  content,
  moduleOrder = buildModuleConfig(DEFAULT_LAYOUT_CONFIG.moduleOrder, DEFAULT_LAYOUT_CONFIG.visibleModules),
  spacingScale = 1,
  templateStyle = 'classic',
  onSpacingScaleChange,
  onTotalPagesChange,
  onRenderReady,
  smartFitTriggerRef,
  thumbnail = false,
  viewportPadding = 8,
  isContainerResizing = false,
}: PaginatedResumePreviewProps) {
  const t = useTranslations('resume.layout')
  const previewT = useTranslations('resume.preview')
  const containerRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const smartFitPageRef = useRef<HTMLDivElement>(null)
  const scaleFrameRef = useRef<number | null>(null)
  const [scale, setScale] = React.useState(1)
  const paginationSpacingScale = useDeferredValue(spacingScale)

  // 独立的测量容器 scale state，仅供 SmartFit 二分搜索时切换，不跟随手动拖动重渲染。
  const [measureScale, setMeasureScale] = useState(spacingScale)
  const measureScaleRef = useRef(spacingScale)
  // 每次 measureScale 变化后 resolve 所有等待中的 Promise
  const measureScaleResolversRef = useRef<Array<() => void>>([])
  // SmartFit 调用：切换 measureScale 并等待 React 渲染完成
  const waitForMeasureScale = useCallback((targetScale: number): Promise<void> => {
    if (smartFitPageRef.current && measureScaleRef.current === targetScale) return Promise.resolve()
    return new Promise(resolve => {
      measureScaleResolversRef.current.push(resolve)
    })
  }, [])

  // 按order排序并过滤可见模块
  const moduleOrderKey = JSON.stringify(moduleOrder.map(m => ({ type: m.type, visible: m.visible, order: m.order })))
  const visibleModules = useMemo(() => {
    return buildVisibleModuleConfig({
      ...DEFAULT_LAYOUT_CONFIG,
      moduleOrder: moduleOrder.map((module) => module.type),
      visibleModules: new Set(moduleOrder.filter((module) => module.visible).map((module) => module.type)),
    })
  }, [moduleOrderKey])
  const isFullBleedTemplate = templateStyle === 'emerald'
  const pageContentWidth = isFullBleedTemplate ? A4_WIDTH : PAGE_CONTENT_WIDTH


  // 检查是否有任何内容
  const hasContent = content.personal_info ||
    content.summary?.text ||
    (content.education && content.education.length > 0) ||
    (content.work_experience && content.work_experience.length > 0) ||
    (content.skills && content.skills.length > 0) ||
    (content.projects && content.projects.length > 0) ||
    (content.open_source && content.open_source.length > 0)

  const { pages, totalPages, isCalculating } = useLineBasedPagination({
    enabled: Boolean(hasContent) && !thumbnail,
    containerRef,
    contentRef,
    fullBleed: isFullBleedTemplate,
  })

  const handleSmartFitComplete = useCallback((newScale: number) => {
    onSpacingScaleChange?.(newScale)
  }, [onSpacingScaleChange])

  const measureSmartFitLines = useCallback(() => {
    return measureRenderableLines(smartFitPageRef.current)
  }, [])

  const { runSmartFit, isRunning } = useSmartFit({
    currentScale: spacingScale,
    fullBleed: isFullBleedTemplate,
    onComplete: handleSmartFitComplete,
    setMeasureScale,
    waitForMeasureScale,
    measureLines: measureSmartFitLines,
  })

  // 试算节点实际挂载后才读取尺寸，同一比例无需额外等待两帧。
  useEffect(() => {
    measureScaleRef.current = measureScale
    if (isRunning) measureScaleResolversRef.current.splice(0).forEach(resolve => resolve())
  }, [isRunning, measureScale])

  // 将 runSmartFit 暴露给父组件
  React.useEffect(() => {
    if (smartFitTriggerRef) {
      smartFitTriggerRef.current = runSmartFit
    }
  }, [smartFitTriggerRef, runSmartFit])

  // 将 totalPages 回调给父组件
  React.useEffect(() => {
    onTotalPagesChange?.(totalPages)
  }, [totalPages, onTotalPagesChange])

  // 用于把预览容器缩放计算合并到浏览器下一帧，避免拖拽分隔条时频繁 setState。
  const scheduleScaleCalculation = useCallback(() => {
    if (isContainerResizing) return
    if (scaleFrameRef.current !== null) return

    scaleFrameRef.current = requestAnimationFrame(() => {
      scaleFrameRef.current = null
      if (isContainerResizing) return
      if (!containerRef.current) return

      const nextScale = calculatePreviewScale(containerRef.current, viewportPadding)
      setScale(currentScale => (
        Math.abs(currentScale - nextScale) < 0.001 ? currentScale : nextScale
      ))
    })
  }, [isContainerResizing, viewportPadding])

  // 通知打印页真实分页内容已经渲染，避免 Playwright 抢在测量完成前打印空白页。
  React.useEffect(() => {
    const hasRenderedPages = !isCalculating && pages.some(page => page.lines.length > 0)
    onRenderReady?.(hasRenderedPages)
  }, [isCalculating, pages, onRenderReady])

  // 计算合适的缩放比例
  React.useEffect(() => {
    scheduleScaleCalculation()

    // 用于处理尺寸变化。
    window.addEventListener('resize', scheduleScaleCalculation)

    const resizeObserver = new ResizeObserver(scheduleScaleCalculation)
    if (containerRef.current) {
      resizeObserver.observe(containerRef.current)
    }

    return () => {
      window.removeEventListener('resize', scheduleScaleCalculation)
      resizeObserver.disconnect()
      if (scaleFrameRef.current !== null) {
        cancelAnimationFrame(scaleFrameRef.current)
        scaleFrameRef.current = null
      }
    }
  }, [scheduleScaleCalculation])

  // 分页完成后再次校准缩放，避免数据后加载时沿用旧页面比例。
  React.useEffect(() => {
    if (isCalculating) return

    scheduleScaleCalculation()
  }, [isCalculating, pages.length, totalPages, scheduleScaleCalculation])

  // 根据模块类型渲染组件
  const renderSection = (sectionId: string, children: ReactNode): JSX.Element => (
    <section
      data-section-id={sectionId}
      style={{ marginBottom: SECTION_GAP_STYLE }}
    >
      {children}
    </section>
  )

  // 用于渲染模块。
  const renderModule = (moduleType: ResumeModule, renderLines?: number[]): JSX.Element | null => {
    const sectionId = SECTION_ID_MAP[moduleType]

    switch (moduleType) {
      case 'personal':
        return content.personal_info
          ? renderSection(sectionId, <PersonalInfoPreview data={content.personal_info} renderLines={renderLines} templateStyle={templateStyle} />)
          : null
      case 'summary':
        // 显隐只由开关（visibleModules）控制：开关已开则渲染，空内容时只显示标题
        return renderSection(sectionId, <SummaryPreview data={content.summary} renderLines={renderLines} templateStyle={templateStyle} />)
      case 'education':
        return content.education && content.education.length > 0
          ? renderSection(sectionId, <EducationPreview data={content.education} renderLines={renderLines} templateStyle={templateStyle} />)
          : null
      case 'work':
        return content.work_experience && content.work_experience.length > 0
          ? renderSection(sectionId, <WorkExperiencePreview data={content.work_experience} renderLines={renderLines} templateStyle={templateStyle} />)
          : null
      case 'skills':
        return content.skills && content.skills.length > 0
          ? renderSection(sectionId, <SkillsPreview data={content.skills} renderLines={renderLines} templateStyle={templateStyle} />)
          : null
      case 'projects':
        return content.projects && content.projects.length > 0
          ? renderSection(sectionId, <ProjectsPreview data={content.projects} renderLines={renderLines} templateStyle={templateStyle} />)
          : null
      case 'open_source':
        return content.open_source && content.open_source.length > 0
          ? renderSection(sectionId, <ProjectsPreview data={content.open_source} renderLines={renderLines} templateStyle={templateStyle} title={t('modules.openSource')} descriptionLabel={previewT('openSourceDescription')} secondaryLinkLabel={previewT('openSourceLink')} inlineSecondaryLink />)
          : null
      default:
        return null
    }
  }

  // 用于渲染当前可见模块的完整内容树。
  const renderVisibleModules = () => visibleModules.map((module) => {
    const sectionElement = renderModule(module.type)
    if (!sectionElement) {
      return null
    }
    return React.cloneElement(sectionElement, { key: module.type })
  })


  // 渲染所有内容用于正式分页测量
  const paginationMeasurementContent = useMemo(() => !thumbnail && (
    <div
      ref={contentRef}
      className={`${isFullBleedTemplate ? 'resume-page ' : ''}resume-template-${templateStyle} invisible absolute -top-[9999px] left-0 pointer-events-none`}
      style={{
        width: `${pageContentWidth}px`,
        boxSizing: 'border-box',
        ['--spacing-scale' as string]: String(paginationSpacingScale)
      }}
    >
      {renderVisibleModules()}
    </div>
  // eslint-disable-next-line react-hooks/exhaustive-deps
  ), [thumbnail, content, visibleModules, moduleOrderKey, paginationSpacingScale, templateStyle, pageContentWidth])

  // 智能一页试算专用页面；保留真实页面盒模型，但不裁剪溢出内容，避免误判为一页。
  const smartFitMeasurementContent = useMemo(() => isRunning && (
    <div
      className={`resume-page resume-template-${templateStyle} invisible absolute -top-[9999px] left-0 pointer-events-none bg-white border border-gray-200 print:hidden`}
      style={{
        width: `${A4_WIDTH}px`,
        aspectRatio: `${A4_WIDTH / A4_HEIGHT}`,
        paddingTop: `${isFullBleedTemplate ? 0 : PAGE_PADDING}px`,
        paddingBottom: `${PAGE_PADDING}px`,
        paddingLeft: `${isFullBleedTemplate ? 0 : PAGE_PADDING}px`,
        paddingRight: `${isFullBleedTemplate ? 0 : PAGE_PADDING}px`,
        boxSizing: 'border-box',
        ['--spacing-scale' as string]: String(measureScale),
      }}
    >
      <div className="relative z-10 h-full">
        <div
          ref={smartFitPageRef}
          className={`resume-template-${templateStyle} absolute left-0 top-0`}
          style={{ width: `${pageContentWidth}px` }}
        >
          {renderVisibleModules()}
        </div>
      </div>
    </div>
  // eslint-disable-next-line react-hooks/exhaustive-deps
  ), [isRunning, content, visibleModules, moduleOrderKey, measureScale, templateStyle, pageContentWidth])

  // 用于按行断点渲染页面切片。
  const renderPageSlice = (pageIndex: number) => {
    const page = pages[pageIndex]
    if (!page || page.lines.length === 0) {
      return null
    }

    const { sections, offset } = pageFragments(page.lines, pageIndex === 0 ? 0 : page.startOffset)
    const sliceHeight = pageIndex === 0 ? page.endOffset : page.height

    return (
      <div
        className="absolute left-0 top-0 overflow-hidden"
        style={{
          width: `${pageContentWidth}px`,
          height: `${sliceHeight}px`,
        }}
      >
        <div
          className={`resume-template-${templateStyle}`}
          style={{
            width: `${pageContentWidth}px`,
            transform: `translateY(-${offset}px)`,
            ['--spacing-scale' as string]: String(spacingScale),
          }}
        >
          {visibleModules.map(({ type }) => {
            const indexes = sections.get(SECTION_ID_MAP[type])
            const section = indexes && renderModule(type, indexes)
            return section ? React.cloneElement(section, { key: type }) : null
          })}
        </div>
      </div>
    )
  }

  if (!hasContent) {
    return (
      <div className="h-full flex items-center justify-center text-gray-500">
        <div className="text-center">
          <div className="text-6xl mb-4">📄</div>
          <p className="text-lg font-medium mb-2">{t('emptyTitle')}</p>
          <p className="text-sm">{t('emptyDescription')}</p>
        </div>
      </div>
    )
  }

  // 列表卡片只显示首页顶部，不创建分页与试算的隐藏文档。
  if (thumbnail) {
    return (
      <div ref={containerRef} className="w-full overflow-hidden">
        <div style={{ transform: 'scale(' + scale + ')', transformOrigin: 'top left', ['--spacing-scale' as string]: String(spacingScale) }}>
          <ResumePage pageNumber={1} totalPages={1} templateStyle={templateStyle}>
            {renderVisibleModules()}
          </ResumePage>
        </div>
      </div>
    )
  }

  return (
    <div id="resume-preview-content" ref={containerRef} className="w-full h-full flex flex-col items-center">
      {/* 用于分页测量的隐藏内容 */}
      {paginationMeasurementContent}

      {/* 加载状态 */}
      {isCalculating && (
        <div className="flex items-center justify-center py-8">
          <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-blue-600"></div>
          <span className="ml-2 text-sm text-gray-600">{t('calculatingPages')}</span>
        </div>
      )}

      {/* 分页显示 */}
      {!isCalculating && pages.length > 0 && (
        <div className="flex-1 w-full overflow-x-hidden overflow-y-auto hide-scrollbar relative">
          <div className="w-full flex justify-center">
            <div
              id="resume-export-content"
              className="flex flex-col items-center print:transform-none"
              style={{
                transform: `scale(${scale})`,
                transformOrigin: 'top center',
                ['--spacing-scale' as string]: String(spacingScale)
              }}
            >
              {pages.map((_, pageIndex) => (
                <ResumePage
                  key={pageIndex}
                  pageNumber={pageIndex + 1}
                  totalPages={totalPages}
                  className={pageIndex < pages.length - 1 ? 'print:break-after-page' : ''}
                  templateStyle={templateStyle}
                >
                  {renderPageSlice(pageIndex)}
                </ResumePage>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* 简单回退：如果分页计算失败，显示原始内容 */}
      {!isCalculating && pages.length === 0 && (
        <div className="flex-1 w-full overflow-x-hidden overflow-y-auto hide-scrollbar">
          <div className="w-full flex justify-center">
            <div
              className="flex flex-col items-center"
              style={{
                transform: `scale(${scale})`,
                transformOrigin: 'top center',
                ['--spacing-scale' as string]: String(spacingScale)
              }}
            >
              <ResumePage pageNumber={1} totalPages={1} templateStyle={templateStyle}>
                <div>
                  {renderVisibleModules()}
                </div>
              </ResumePage>
            </div>
          </div>
        </div>
      )}

      {/* 用于智能一页试算的隐藏页面，放在可见预览后面，避免影响通用 .resume-page 查询。 */}
      {smartFitMeasurementContent}
    </div>
  )
}

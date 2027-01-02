import { startTransition, useState, useEffect, useCallback, useRef } from 'react'

// A4纸张尺寸常量。
export const A4_WIDTH = 794
export const A4_HEIGHT = Math.floor(A4_WIDTH * 297 / 210)
export const PAGE_PADDING = 40
export const SAFETY_MARGIN = 20 // 容错余量，防止累计误差导致内容被切

const LINE_BOX_TOLERANCE = 2
const MIN_VISIBLE_RECT_SIZE = 0.5

// 可渲染的视觉行元素类型
export interface RenderableLine {
  id: string
  sectionType: string
  lineIndex: number
  visualIndex: number
  top: number
  bottom: number
  height: number
  element: HTMLElement
  elementTop?: number
}

// 页面内容结构
export interface PageContent {
  lines: RenderableLine[]
  height: number
  startOffset: number
  endOffset: number
}

// 同一条目可能跨页，页内只渲染一次，并扣除上一页已显示的高度。
export function pageFragments(lines: RenderableLine[], startOffset: number) {
  const ids = new Map<string, Set<number>>()
  for (const line of lines) {
    const indexes = ids.get(line.sectionType) ?? new Set<number>()
    indexes.add(line.lineIndex)
    ids.set(line.sectionType, indexes)
  }
  const sections = new Map<string, number[]>()
  ids.forEach((values, key) => sections.set(key, Array.from(values)))
  const offset = Math.max(0, startOffset - (lines[0]?.elementTop ?? startOffset))
  return { sections, offset }
}

interface VisualLineBox {
  top: number
  bottom: number
}

// 用于合并同一视觉行上的多个文本矩形。
function mergeLineBox(boxes: VisualLineBox[], top: number, bottom: number) {
  const existing = boxes[boxes.length - 1]
  if (!existing || top - existing.top > LINE_BOX_TOLERANCE) {
    boxes.push({ top, bottom })
    return
  }

  existing.top = Math.min(existing.top, top)
  existing.bottom = Math.max(existing.bottom, bottom)
}

// 用于读取元素内每一条真实换行后的视觉文本行。
function measureElementLineBoxes(element: HTMLElement, contentTop: number): VisualLineBox[] {
  const rects: VisualLineBox[] = []
  const range = document.createRange()
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
  const elementRect = element.getBoundingClientRect()
  let node: Node | null
  while ((node = walker.nextNode())) {
    if (!node.textContent?.trim()) continue
    range.selectNodeContents(node)
    for (const rect of Array.from(range.getClientRects())) {
      if (rect.width <= MIN_VISIBLE_RECT_SIZE || rect.height <= MIN_VISIBLE_RECT_SIZE) continue
      rects.push({ top: rect.top - contentTop, bottom: rect.bottom - contentTop })
    }
  }

  const boxes: VisualLineBox[] = []
  rects.sort((a, b) => a.top - b.top)
  for (const rect of rects) mergeLineBox(boxes, rect.top, rect.bottom)
  if (boxes.length === 0) {
    return [{ top: elementRect.top - contentTop, bottom: elementRect.bottom - contentTop }]
  }

  boxes[0].top = Math.min(boxes[0].top, elementRect.top - contentTop)
  boxes[boxes.length - 1].bottom = Math.max(boxes[boxes.length - 1].bottom, elementRect.bottom - contentTop)
  return boxes
}

// 用于测量真实视觉行，长项目不会再被当成不可拆分的大块。
export function measureRenderableLines(contentElement: HTMLElement | null): RenderableLine[] {
  if (!contentElement) return []

  const contentTop = contentElement.getBoundingClientRect().top
  const measuredLines: RenderableLine[] = []
  const lineElements = contentElement.querySelectorAll('[data-line-index]')

  lineElements.forEach((lineElement, lineElementIndex) => {
    const element = lineElement as HTMLElement
    const section = element.closest('[data-section-id]') as HTMLElement | null
    const sectionType = section?.getAttribute('data-section-id') || `section-${lineElementIndex}`
    const lineIndex = parseInt(element.getAttribute('data-line-index') || '0', 10)
    const elementRect = element.getBoundingClientRect()
    if (elementRect.width <= MIN_VISIBLE_RECT_SIZE || elementRect.height <= MIN_VISIBLE_RECT_SIZE) {
      return
    }


    measureElementLineBoxes(element, contentTop).forEach((box, visualIndex) => {
      measuredLines.push({
        id: `${sectionType}-line-${lineIndex}-${visualIndex}`,
        sectionType,
        lineIndex,
        visualIndex,
        top: box.top,
        bottom: box.bottom,
        height: box.bottom - box.top,
        element,
        elementTop: elementRect.top - contentTop,
      })
    })
  })

  measuredLines.sort((a, b) => a.top - b.top)
  return measuredLines.map((line, index) => {
    const nextLine = measuredLines[index + 1]
    const end = nextLine?.top ?? Math.max(line.bottom, contentElement.scrollHeight)
    return { ...line, height: Math.max(end - line.top, line.bottom - line.top) }
  })
}

interface LineBasedPaginationOptions {
  enabled?: boolean
  containerRef: React.RefObject<HTMLElement>
  contentRef: React.RefObject<HTMLElement>
  pageHeight?: number
  fullBleed?: boolean
}

interface PageContentHeightOptions {
  pageHeight?: number
  fullBleed?: boolean
}

// 用于计算固定页边距下的页面可用内容高度。
export function getPageContentHeight(options: PageContentHeightOptions = {}): number {
  if (typeof options.pageHeight === 'number') return options.pageHeight
  const verticalPadding = options.fullBleed ? PAGE_PADDING : PAGE_PADDING * 2
  return A4_HEIGHT - verticalPadding - SAFETY_MARGIN
}

// 用于计算页面切片结尾，最后一页保留文末尾部间距。
export function getPageLineEndOffset(
  line: Pick<RenderableLine, 'top' | 'bottom' | 'height'>,
  isLastContentLine: boolean,
) {
  if (!isLastContentLine) return line.bottom
  return Math.max(line.bottom, line.top + line.height)
}

// 用于封装行based分页相关状态和行为。
export function useLineBasedPagination({
  enabled = true,
  containerRef,
  contentRef,
  pageHeight,
  fullBleed = false
}: LineBasedPaginationOptions) {
  const effectivePageHeight = getPageContentHeight({ pageHeight, fullBleed })
  const [pages, setPages] = useState<PageContent[]>([])
  const [totalPages, setTotalPages] = useState(1)
  const [contentHeight, setContentHeight] = useState(0)
  const [isCalculating, setIsCalculating] = useState(false)
  const frame = useRef<number | null>(null)
  const hasCalculatedPagesRef = useRef(false)

  // 测量所有可分页的视觉行元素。
  const measureLines = useCallback((): RenderableLine[] => {
    return measureRenderableLines(contentRef.current)
  }, [contentRef])

  // 按视觉行坐标分页，断点始终落在下一行开始处。
  const calculatePages = useCallback((lines: RenderableLine[]): PageContent[] => {
    if (lines.length === 0) {
      return [{ lines: [], height: 0, startOffset: 0, endOffset: 0 }]
    }

    const pages: PageContent[] = []
    let startIndex = 0

    while (startIndex < lines.length) {
      const pageStart = lines[startIndex].top
      const pageLimit = pageStart + effectivePageHeight
      let endIndex = startIndex

      while (endIndex + 1 < lines.length && lines[endIndex + 1].bottom <= pageLimit) {
        endIndex += 1
      }

      const pageLines = lines.slice(startIndex, endIndex + 1)
      const lastLine = pageLines[pageLines.length - 1]
      const pageEndOffset = getPageLineEndOffset(lastLine, endIndex === lines.length - 1)
      pages.push({
        lines: pageLines,
        height: Math.max(pageEndOffset - pageStart, 0),
        startOffset: pageStart,
        endOffset: pageEndOffset,
      })
      startIndex = endIndex + 1
    }

    return pages.length > 0 ? pages : [{ lines: [], height: 0, startOffset: 0, endOffset: 0 }]
  }, [effectivePageHeight])

  // 合并同一帧的布局变化，读取完成后再更新 React。
  const recalculatePagination = useCallback(() => {
    if (frame.current !== null) return
    if (!hasCalculatedPagesRef.current) setIsCalculating(true)
    frame.current = requestAnimationFrame(() => {
      frame.current = null
      if (!containerRef.current || !contentRef.current) return
      const lines = measureLines()
      const next = calculatePages(lines)
      const height = lines.reduce((sum, line) => sum + line.height, 0)
      const publish = () => {
        setPages(next)
        setTotalPages(next.length)
        setContentHeight(height)
        setIsCalculating(false)
      }
      if (hasCalculatedPagesRef.current) startTransition(publish)
      else publish()
      hasCalculatedPagesRef.current = true
    })
  }, [containerRef, contentRef, measureLines, calculatePages])

  // 即使整体高度不变，替换文字或字体也会移动分页点。
  useEffect(() => {
    const node = contentRef.current
    if (!enabled || !node) return
    const resize = new ResizeObserver(recalculatePagination)
    resize.observe(node)
    const changes = new MutationObserver(recalculatePagination)
    changes.observe(node, { subtree: true, childList: true, characterData: true, attributes: true })
    document.fonts.addEventListener('loadingdone', recalculatePagination)
    recalculatePagination()
    return () => {
      resize.disconnect()
      changes.disconnect()
      document.fonts.removeEventListener('loadingdone', recalculatePagination)
      if (frame.current !== null) cancelAnimationFrame(frame.current)
      frame.current = null
    }
  }, [enabled, contentRef, recalculatePagination])

  return {
    pages,
    totalPages,
    contentHeight,
    isCalculating,
    recalculatePagination,
    measureLines,
    pageHeight: effectivePageHeight,
    A4_WIDTH,
    PAGE_PADDING
  }
}

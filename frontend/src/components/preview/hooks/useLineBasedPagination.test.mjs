// Tests line-based pagination sizing helpers.
import assert from 'node:assert/strict'
import { test } from 'node:test'

const {
  A4_HEIGHT,
  PAGE_PADDING,
  SAFETY_MARGIN,
  getPageLineEndOffset,
  getPageContentHeight,
} = await import('./useLineBasedPagination.ts')

test('page padding uses 40px resume margins', () => {
  assert.equal(PAGE_PADDING, 40)
})

test('getPageContentHeight uses fixed page margins', () => {
  assert.equal(getPageContentHeight(), A4_HEIGHT - PAGE_PADDING * 2 - SAFETY_MARGIN)
  assert.equal(getPageContentHeight({ pageHeight: 720 }), 720)
})

test('getPageContentHeight keeps a fixed bottom margin for full-bleed templates', () => {
  assert.equal(
    getPageContentHeight({ fullBleed: true }),
    A4_HEIGHT - PAGE_PADDING - SAFETY_MARGIN,
  )
})

test('getPageLineEndOffset preserves trailing space only on the final content line', () => {
  const line = { top: 100, bottom: 140, height: 72 }

  assert.equal(getPageLineEndOffset(line, false), 140)
  assert.equal(getPageLineEndOffset(line, true), 172)
})

test('a continued entry stays aligned without rendering earlier modules', async () => {
  const { pageFragments } = await import('./useLineBasedPagination.ts')
  const lines = [
    { sectionType: 'work', lineIndex: 8, top: 1100, elementTop: 1040 },
    { sectionType: 'work', lineIndex: 8, top: 1120, elementTop: 1040 },
    { sectionType: 'work', lineIndex: 9, top: 1180, elementTop: 1180 },
    { sectionType: 'skills', lineIndex: 0, top: 1230, elementTop: 1230 },
  ]
  const { offset, sections } = pageFragments(lines, 1100)
  assert.equal(offset, 60)
  assert.deepEqual([...sections], [['work', [8, 9]], ['skills', [0]]])
})

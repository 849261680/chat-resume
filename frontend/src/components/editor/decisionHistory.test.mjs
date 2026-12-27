// Render persisted approval events, including older duplicate result rows.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { test } from 'node:test'
import { createElement as element } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

const require = createRequire(import.meta.url)
const { NextIntlClientProvider } = require('next-intl')
const { AgentStreamEventList } = require('./AgentStreamEventList.tsx')
const resume = JSON.parse(readFileSync(new URL('../../../locales/en/resume.json', import.meta.url)))

// Recreate the activity row, decision card and old localized status text.
function renderDecision(type, content, mode = 'history') {
  const tool = { callId: 'edit', toolName: 'update_bullet' }
  const events = [
    { ...tool, type: 'tool_result' },
    { ...tool, type, diffItems: [{ before: 'Old wording', after: 'New wording' }] },
    { type: 'text', content },
  ]
  return renderToStaticMarkup(element(NextIntlClientProvider, { locale: 'en', messages: { resume }, timeZone: 'UTC' },
    element(AgentStreamEventList, { events, mode })))
}

test('declined edit history has no success indicator and translates only the status prefix', () => {
  const html = renderDecision('tool_rejected', '已取消这处修改。The original is intact.')
  assert.doesNotMatch(html, /Tool result|<svg[^>]*text-emerald-600|已取消这处修改/)
  assert.match(html, /<svg[^>]*text-red-500/)
  assert.match(html, /This change was rejected\. The original is intact\./)
  assert.match(renderDecision('tool_rejected', '已收到反馈，我会重新生成修改。'), /revise this edit using your feedback/)
  assert.match(renderDecision('tool_confirmed', 'Done.'), /Tool result/)
})

test('English notices are separated from follow-ups without changing punctuation elsewhere', () => {
  assert.match(renderDecision('tool_rejected', 'This change was rejected.Both attempts stopped.', 'live'), /rejected\. Both/)
  assert.match(renderDecision('tool_rejected', "I'll revise this edit using your feedback.Next step."), /feedback\. Next/)
})

test('hide repeated opening and internal review attribution while retaining the reason', () => {
  const opening = 'I’ll review the reporting bullet.'
  const html = renderDecision('tool_confirmed', opening + '\n\n' + opening + '\n\nThe tool flagged that the metric is missing.')
  assert.equal(html.split(opening).length, 2)
  assert.doesNotMatch(html, /The tool flagged/)
  assert.match(html, /The metric is missing/)
  const live = renderDecision('tool_confirmed', opening + opening + ' Keep both metrics.', 'live')
  assert.equal(live.split(opening).length, 2)
  assert.match(live, /Keep both metrics/)
  const distinct = renderDecision('tool_confirmed', 'Sales grew 5%. Sales grew 6%.')
  assert.match(distinct, /Sales grew 5%. Sales grew 6%./)
})

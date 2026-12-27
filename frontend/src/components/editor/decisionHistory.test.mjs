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
function renderDecision(type, content) {
  const tool = { callId: 'edit', toolName: 'update_bullet' }
  const events = [
    { ...tool, type: 'tool_result' },
    { ...tool, type, diffItems: [{ before: 'Old wording', after: 'New wording' }] },
    { type: 'text', content },
  ]
  return renderToStaticMarkup(element(NextIntlClientProvider, { locale: 'en', messages: { resume }, timeZone: 'UTC' },
    element(AgentStreamEventList, { events, mode: 'history' })))
}

test('declined edit history has no success indicator and translates only the status prefix', () => {
  const html = renderDecision('tool_rejected', '已取消这处修改。The original is intact.')
  assert.doesNotMatch(html, /Tool result|<svg[^>]*text-emerald-600|已取消这处修改/)
  assert.match(html, /<svg[^>]*text-red-500/)
  assert.match(html, /This change was rejected\. The original is intact\./)
  assert.match(renderDecision('tool_rejected', '已收到反馈，我会重新生成修改。'), /revise this edit using your feedback/)
  assert.match(renderDecision('tool_confirmed', 'Done.'), /Tool result/)
})

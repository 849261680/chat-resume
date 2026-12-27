// Render the shared print/preview component with two imported jobs.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readFileSync } from 'node:fs'
import { createElement as element } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createRequire } from 'node:module'

// Use the same module instance for the provider and the compiled component.
const require = createRequire(import.meta.url)
const { NextIntlClientProvider, createTranslator } = require('next-intl')
const { default: WorkExperiencePreview } = require('./WorkExperiencePreview.tsx')

const resume = JSON.parse(readFileSync(new URL('../../../../locales/en/resume.json', import.meta.url)))
const messages = { resume }

test('all print templates preserve job locations and separate bullets', () => {
  const data = [
    { company: 'Northwind', location: 'Seattle, WA', highlights: [{text: 'SQL'}, {text: 'Reports'}, {text: 'Cohorts'}] },
    { company: 'Cedar', location: 'Tacoma, WA', highlights: [{text: 'Excel'}, {text: 'Returns'}] },
  ]
  for (const templateStyle of ['classic', 'formal', 'emerald']) {
    const html = renderToStaticMarkup(element(NextIntlClientProvider, { locale: 'en', messages, timeZone: 'UTC' },
      element(WorkExperiencePreview, { data, templateStyle })))
    assert.match(html, /Northwind.*Seattle, WA.*SQL.*Reports.*Cohorts.*Cedar.*Tacoma, WA.*Excel.*Returns/s)
    assert.equal(html.match(/<li\b/g).length, 5)
  }
})

test('English resume counts use the correct singular on both plans', () => {
  const t = createTranslator({ locale: 'en', messages, namespace: 'resume.center' })
  for (const key of ['listSummary', 'listSummaryPlus']) {
    assert.match(t(key, { total: 1, limit: 3 }), /^1 resume ·/)
    assert.match(t(key, { total: 2, limit: 3 }), /^2 resumes ·/)
  }
})

test('skill section shows its heading once and preserves named categories in print and preview', () => {
  const { default: SkillsPreview } = require('./SkillsPreview.tsx')
  const data = [{ category: ' skills ', items: ['SQL'] }, { category: 'Languages', items: ['English'] }]
  for (const templateStyle of ['classic', 'formal', 'emerald']) {
    const html = renderToStaticMarkup(element(NextIntlClientProvider, { locale: 'en', messages, timeZone: 'UTC' },
      element(SkillsPreview, { data, templateStyle })))
    assert.equal(html.match(/skills/gi)?.length, 1)
    assert.match(html, /Languages/)
    assert.match(html, /SQL/)
  }
})

// Exercise independent providers without making checkout requests.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { watchQuotes, validMonthlyPlan } from './planQuotes.ts'

const plan = { currency_code: 'USD', interval: 'MONTH', price: '10.00' }

test('invalid intervals, currencies and malformed amounts are rejected', () => {
  assert.ok(validMonthlyPlan(plan))
  for (const patch of [{ interval: 'YEAR' }, { currency_code: 'EUR' }, { price: 'Infinity' }, { price: '0' }]) {
    assert.equal(validMonthlyPlan({ ...plan, ...patch }), false)
  }
})

test('each channel works while the other is delayed or rejects', async () => {
  for (const provider of ['paypal', 'creem']) {
    const other = provider === 'paypal' ? 'creem' : 'paypal'
    const results = []
    let rejectLater
    const pending = new Promise((_, reject) => { rejectLater = reject })
    watchQuotes({ [provider]: Promise.resolve(plan), [other]: pending }, value => results.push(value))
    await Promise.resolve()
    assert.deepEqual(results, [{ [provider]: plan }])
    rejectLater(new Error('unavailable'))
    await Promise.resolve()
    assert.deepEqual(results.at(-1), { [provider]: plan, [other]: null })
  }
})

test('late mismatched quotes cannot replace the displayed price', async () => {
  const results = []
  watchQuotes({ paypal: Promise.resolve(plan), creem: Promise.resolve({ ...plan, price: '11' }) },
    value => results.push(value))
  await Promise.resolve()
  assert.deepEqual(results.at(-1), { paypal: plan, creem: null })
})

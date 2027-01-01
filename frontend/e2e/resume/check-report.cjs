// CI must fail if the isolated fixture was skipped or an attempt had to be retried.
const assert = require('node:assert/strict')
const { stats, suites } = require(process.env.PLAYWRIGHT_JSON_OUTPUT_FILE)
const count = Number(process.argv[2])
const specs = suites.flatMap(suite => suite.specs)
assert.equal(stats.expected, count)
assert.equal(stats.skipped + stats.flaky + stats.unexpected, 0)
assert.equal(new Set(specs.map(spec => spec.title)).size, count)
for (const spec of specs) {
  assert.deepEqual(spec.tests.map(t => t.projectName), ['chromium'])
  assert.deepEqual(spec.tests[0].results.map(r => r.status), ['passed'])
}

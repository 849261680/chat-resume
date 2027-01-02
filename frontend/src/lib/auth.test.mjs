// 登录页应处理预期的验证提示，保留意外故障的错误日志。
import assert from 'node:assert/strict'
import test from 'node:test'
import { isExpectedAuthError } from './auth.tsx'

test('旧账号邮箱验证属于可恢复的登录状态', (t) => {
  globalThis.document = { cookie: '' }
  t.after(() => { delete globalThis.document })
  assert.equal(isExpectedAuthError(new Error('verify_via_password_reset')), true)
  assert.equal(isExpectedAuthError(new Error('Internal server error')), false)
})

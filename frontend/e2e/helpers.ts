/**
 * 测试辅助工具
 *
 * 封装测试中常用的注册/登录/初始化操作，避免每个 spec 文件重复写相同逻辑。
 */

import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import type { Page } from '@playwright/test'

// 测试 Cookie 和资源地址跟随本次运行的前后端配置。
export const cookieDomain = new URL(process.env.BASE_URL || 'http://localhost:3000').hostname
export const apiBase = (process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000').replace(/\/+$/, '')

/** 生成不重复的测试邮箱（基于时间戳 + 随机数） */
export function uniqueEmail(prefix = 'e2e'): string {
  return `${prefix}_${Date.now()}_${Math.floor(Math.random() * 9999)}@test.example`
}

export const DEFAULT_PASSWORD = 'Test@12345'

/**
 * 通过 UI 注册新用户。
 * 填写：邮箱、密码×2、服务条款复选框，然后提交。
 * 注意：不在此函数内等待跳转，由调用方负责。
 */
// 用于处理register用户。
export async function registerUser(page: Page, email: string, password = DEFAULT_PASSWORD, current = false) {
  if (!current) await page.goto('/zh/register')
  await page.fill('input[type="email"]', email)
  const pwInputs = page.locator('input[type="password"]')
  await pwInputs.nth(0).fill(password)
  await pwInputs.nth(1).fill(password)
  // 勾选服务条款复选框
  const checkbox = page.locator('input[type="checkbox"]').first()
  if (await checkbox.count() > 0) {
    await checkbox.check()
  }
  const dir = process.env.RESUME_E2E_DIR
  if (!dir) throw new Error('Registration requires the isolated email fixture')
  const sent = page.waitForResponse(r => r.url().endsWith('/auth/registration-code') && r.ok())
  await page.getByTestId('send-code').click()
  await sent
  const file = createHash('sha256').update(email).digest('hex')
  await page.locator('input[autocomplete="one-time-code"]').fill(readFileSync(dir + '/' + file, 'utf8'))
  await page.click('button[type="submit"]')
}

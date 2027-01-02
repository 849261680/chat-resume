// 用于提供 proxy.ts 模块。
import type { NextRequest } from 'next/server'
import { NextResponse } from 'next/server'
import createIntlProxy from 'next-intl/middleware'
import { isAppLocale, routing, type AppLocale } from './i18n/routing'
import { apiUrl } from '@/lib/httpClient'
const PROTECTED_PREFIXES = ['/dashboard', '/settings', '/interviews', '/resume', '/resumes']
const PUBLIC_PATHS = new Set(['/login', '/register', '/', '/resume/print'])
const CANONICAL_ORIGIN = 'https://www.chatresume.tech'
const CANONICAL_REDIRECT_HOSTS = new Set(['chatresu.vercel.app', 'chatresume.tech'])
const intlProxy = createIntlProxy(routing)

// 这里通过后端 /auth/me 校验 token 真伪，避免只凭 cookie 存在就放行受保护页面。
async function hasValidSession(accessToken: string): Promise<boolean> {
  try {
    const response = await fetch(apiUrl('/api/auth/me'), {
      headers: { Authorization: `Bearer ${accessToken}` },
      cache: 'no-store',
    })
    return response.ok
  } catch {
    return false
  }
}

// 用于处理proxy。
export async function proxy(request: NextRequest) {
  const canonicalRedirect = getCanonicalRedirect(request)
  if (canonicalRedirect) {
    return canonicalRedirect
  }

  const { pathname, search } = request.nextUrl
  const accessToken = request.cookies.get('access_token')?.value
  const refreshToken = request.cookies.get('refresh_token')?.value
  const locale = getPathLocale(pathname)
  const pathnameWithoutLocale = stripLocalePrefix(pathname)

  if (pathname.startsWith('/resume/print')) {
    return NextResponse.next()
  }

  if (!locale) {
    const preferredLocale = getPreferredLocale(request)
    const localizedPathname = pathname === '/' ? '' : pathname
    const redirectUrl = new URL(`/${preferredLocale}${localizedPathname}${search}`, request.url)
    const response = NextResponse.redirect(redirectUrl)
    response.cookies.set('NEXT_LOCALE', preferredLocale, {
      path: '/',
      sameSite: 'lax',
      maxAge: 60 * 60 * 24 * 365,
    })
    return response
  }

  const intlResponse = intlProxy(request)
  if (isRedirect(intlResponse)) {
    return intlResponse
  }

  if (PUBLIC_PATHS.has(pathnameWithoutLocale)) {
    return intlResponse
  }

  const requiresAuth = PROTECTED_PREFIXES.some(
    (prefix) => pathnameWithoutLocale === prefix || pathnameWithoutLocale.startsWith(`${prefix}/`)
  )

  if (!requiresAuth) {
    return intlResponse
  }

  if (accessToken && await hasValidSession(accessToken)) {
    return intlResponse
  }

  if (refreshToken) {
    return intlResponse
  }

  const loginUrl = new URL(`/${locale || routing.defaultLocale}/login`, request.url)
  const nextPath = `${pathnameWithoutLocale}${search}`
  loginUrl.searchParams.set('next', nextPath)
  const response = NextResponse.redirect(loginUrl)
  response.cookies.delete('access_token')
  return response
}

// 用于将线上旧域名规范化到正式域名。
function getCanonicalRedirect(request: NextRequest) {
  const host = getRequestHost(request)
  if (!CANONICAL_REDIRECT_HOSTS.has(host)) {
    return undefined
  }

  const redirectUrl = new URL(`${request.nextUrl.pathname}${request.nextUrl.search}`, CANONICAL_ORIGIN)
  return NextResponse.redirect(redirectUrl, 308)
}

// 用于读取代理后的真实请求host。
function getRequestHost(request: NextRequest) {
  const forwardedHost = request.headers.get('x-forwarded-host') || ''
  const host = forwardedHost || request.headers.get('host') || request.nextUrl.hostname
  return host.split(',')[0].trim().toLowerCase().replace(/:\d+$/, '')
}

// 用于获取路径语言环境。
function getPathLocale(pathname: string) {
  // Reads the first URL segment and treats it as locale only when supported.
  const firstSegment = pathname.split('/')[1]
  return isAppLocale(firstSegment) ? firstSegment : undefined
}

// 用于获取preferred语言环境。
function getPreferredLocale(request: NextRequest) {
  // Prefers an explicit user cookie, then falls back to browser language.
  const cookieLocale = request.cookies.get('NEXT_LOCALE')?.value
  if (isAppLocale(cookieLocale)) return cookieLocale

  const acceptLanguage = request.headers.get('accept-language')?.toLowerCase() || ''
  return parseAcceptedLocales(acceptLanguage)[0] ?? 'en'
}

// 用于按 Accept-Language 权重解析支持的应用语言。
function parseAcceptedLocales(header: string): AppLocale[] {
  const seen = new Set<AppLocale>()
  return header
    .split(',')
    .map(parseAcceptedLanguageItem)
    .filter((item): item is { locale: AppLocale; q: number; index: number } => Boolean(item))
    .sort((left, right) => right.q - left.q || left.index - right.index)
    .map((item) => item.locale)
    .filter((locale) => {
      if (seen.has(locale)) return false
      seen.add(locale)
      return true
    })
}

// 用于解析单个 Accept-Language 项。
function parseAcceptedLanguageItem(value: string, index: number) {
  const [rawTag, ...rawParams] = value.trim().split(';')
  const locale = normalizeLanguageTag(rawTag)
  if (!locale) return undefined

  const q = parseQualityValue(rawParams)
  if (q <= 0) return undefined
  return { locale, q, index }
}

// 用于把浏览器语言标签归一成应用支持的语言。
function normalizeLanguageTag(tag: string): AppLocale | undefined {
  const baseLocale = tag.trim().split('-')[0]
  return isAppLocale(baseLocale) ? baseLocale : undefined
}

// 用于读取 Accept-Language 中的 q 权重。
function parseQualityValue(params: string[]) {
  const qParam = params.find((param) => param.trim().startsWith('q='))
  if (!qParam) return 1

  const q = Number(qParam.trim().slice(2))
  if (Number.isNaN(q)) return 1
  return Math.min(Math.max(q, 0), 1)
}

// 用于去除语言环境prefix。
function stripLocalePrefix(pathname: string) {
  // Normalizes localized paths so auth checks can keep their old route list.
  const locale = getPathLocale(pathname)
  if (!locale) return pathname
  const stripped = pathname.slice(locale.length + 1)
  return stripped || '/'
}

// 用于判断redirect。
function isRedirect(response: NextResponse) {
  // Identifies next-intl redirect responses before running auth checks.
  return response.status >= 300 && response.status < 400
}

export const config = {
  matcher: ['/((?!api|_next/static|_next/image|favicon.ico|.*\\..*).*)'],
}

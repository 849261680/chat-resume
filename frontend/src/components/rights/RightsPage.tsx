'use client'
// Shared public policies and contact paths.
import { useLocale } from 'next-intl'
import { Link } from '@/i18n/navigation'
import { POLICY_VERSION } from '@/lib/policy'
import SupportForm from './SupportForm'

const titles = {
  terms: ['服务条款', 'Terms of service'],
  privacy: ['隐私政策', 'Privacy policy'],
  refund: ['退款申请', 'Request a refund'],
  support: ['联系客服', 'Contact support'],
}

const copy = {
  terms: [
    ['使用服务', 'Using the service',
      '请使用本人有权提供的资料，妥善保管登录凭证。请勿冒用他人身份、绕过使用限制或干扰服务。发现账号被盗，请立即修改密码并联系客服。',
      'Only submit material you have permission to use. Keep your credentials private. Do not impersonate others, bypass usage limits or disrupt the service. If your account is compromised, change your password and contact support.'],
    ['你的内容与 AI 建议', 'Your content and AI suggestions',
      '你保留原有内容的权利，允许我们为提供简历编辑、岗位匹配、模拟面试和导出功能处理这些内容。AI 可能生成错误信息。投递前请核对经历、数字和格式。我们不保证面试或录用结果。',
      'You retain your rights in your content and allow us to process it for editing, job matching, interview practice and export. AI can make mistakes. Check facts, figures and formatting before applying. Interviews and employment are not guaranteed.'],
    ['订阅与取消', 'Subscriptions and cancellation',
      '免费额度与付费权益以套餐页为准。请在支付页面确认金额、币种与续费周期。订阅会自动续费，直到取消。在设置中取消成功后，付费权益立即结束。退款需另行申请。遇到支付异常或无法取消，请联系客服。',
      'Review plan limits and benefits on the pricing page. Check the price, currency and renewal interval at checkout. Subscriptions renew automatically until cancelled. Successful cancellation in Settings ends paid access immediately. Request a refund separately. Contact support for payment or cancellation problems.'],
    ['停止使用', 'Leaving the service',
      '注销前请保存需要的副本并处理所有订阅。注销后无法恢复账号。条款更新会标注版本。适用法律规定的消费者权益不受影响。',
      'Save copies and resolve outstanding subscriptions before deleting your account in Settings. Deletion is irreversible. Updates are versioned. These terms do not limit mandatory consumer rights.'],
  ],
  privacy: [
    ['收集与用途', 'What we process and why',
      '邮箱、姓名、密码摘要或 Google 登录标识用于登录及账号管理。我们记录注册协议版本和时间，使用必要的会话 Cookie 和浏览器存储维持登录与编辑偏好。使用记录、技术日志和请求计数用于额度、安全与排障。',
      'We use email, name, password hashes or Google identifiers for account access. We record signup policy version and time. Session cookies and browser storage maintain login and editor preferences. Usage records, technical logs and request counts support quotas, security and troubleshooting.'],
    ['简历和 AI 处理', 'Resumes and AI processing',
      '上传文件、照片、简历、岗位描述、聊天、修改记录和面试回答会用于解析、保存、生成建议及导出。根据功能，相关文字或图像可能提交给 DeepSeek、OpenRouter 及其路由的模型服务商（如智谱）处理。请先移除证件号、银行信息及不必要的敏感资料。',
      'We process uploads, photos, resumes, job descriptions, chats, edits and interview answers to parse, save, suggest improvements and export. Depending on the feature, relevant text or images may go to DeepSeek or OpenRouter and model providers it routes to, such as Z.ai. Remove ID numbers, bank details and unnecessary sensitive data first.'],
    ['存储及服务商', 'Storage and providers',
      'Vercel 托管网页，Railway 运行后端、数据库和文件服务。Google 提供可选登录，所选的 Creem 或 PayPal 处理付款，我们接收订阅标识、状态和支付通知。Resend 和 Gmail 处理邮件及客服请求。数据可能在中国和你所在地区以外的服务商设施处理。',
      'Vercel hosts the web app. Railway hosts the API, database and files. Google sign-in is optional. Your selected provider (Creem or PayPal) processes payments and sends subscription identifiers, status and payment events. Resend and Gmail process messages and support requests. Processing may occur in China and at provider facilities outside your region.'],
    ['保留与注销', 'Retention and deletion',
      '账号存续期间保存工作内容。在设置中注销会移除在线账号资料、简历、聊天、面试和可归属的文件，并使会话失效。停用的内部编号、协议记录和必要交易记录可用于对账及争议处理。加密本地备份随最近 30 次成功备份滚动替换。支付、邮件和技术日志可能按相应服务商的保留规则另行保存。',
      'Workspace content is stored while your account exists. Deletion in Settings removes live profile data, resumes, chats, interviews and attributable files, and revokes sessions. A disabled internal ID, acceptance records and necessary transaction records may remain for reconciliation and disputes. Encrypted local backups rotate over the latest 30 successful snapshots. Payment, email and technical logs may remain under provider retention policies.'],
    ['你的选择', 'Your choices',
      '可在账号内编辑或导出简历。查阅、更正、复制、删除、撤回同意或投诉，请通过客服选择隐私请求。我们会先核实身份。请勿通过表单发送密码或验证码。',
      'Edit or export resumes in your account. For access, correction, copies, deletion, withdrawal of consent or complaints, select Privacy in support. We verify identity before acting. Never send passwords or codes.'],
  ],
  refund: [
    ['如何申请', 'How to request a review',
      '请填写可联系的邮箱、Creem 或 PayPal 交易号或订阅号、扣款日期和申请原因。提交后由人工核实并通过邮件回复。提交申请不会自动退款或取消续费。适用法律赋予你的权利不受影响。',
      'Provide a contact email, Creem or PayPal transaction or subscription ID, charge date and reason. We review requests manually and respond by email. Submitting a request does not automatically issue a refund or cancel renewal. Your statutory rights are unaffected.'],
  ],
  support: [],
}

// Keep the visible mailbox and email link identical.
export function SupportEmail() {
  const address = 'support@chatresume.tech'
  return <a className="break-all text-sm text-blue-700 underline underline-offset-2" href={`mailto:${address}`}>{address}</a>
}

// Link to all public pages without requiring an account.
export function RightsLinks() {
  const index = useLocale() === 'zh' ? 0 : 1
  return <nav className="flex flex-wrap justify-center gap-x-5 gap-y-2 py-4 text-sm text-blue-700">
    {Object.entries(titles).map(([slug, title]) =>
      <Link className="hover:underline" key={slug} href={'/' + slug}>{title[index]}</Link>)}
  </nav>
}

// Display policy text in the visitor's locale.
export function RightsPage({ section }: { section: keyof typeof titles }) {
  const zh = useLocale() === 'zh'
  const index = zh ? 0 : 1
  return <main className="mx-auto max-w-2xl px-6 py-12 text-slate-900">
    <Link href="/" className="font-semibold text-blue-700">← Chat Resume</Link>
    <h1 className="mt-10 text-3xl font-bold">{titles[section][index]}</h1>
    <p className="my-5 text-sm leading-6 text-slate-600">
      {zh ? 'Chat Resume 由中国境内的独立开发者运营，主要面向海外用户。' :
        'Chat Resume is operated by an independent developer in China, primarily for international users.'}
      {' · '}{POLICY_VERSION}
    </p>
    {(section === 'support' || section === 'refund') && <p className="mb-5 text-sm">
      {zh ? '可填写下方表单，或发送邮件至 ' : 'Use the form below or email us at '}
      <SupportEmail />
    </p>}
    {copy[section].map(row => <section key={row[0]} className="mb-6">
      <h2 className="mb-2 text-lg font-semibold">{row[index]}</h2>
      <p className="leading-7 text-slate-700">{row[index + 2]}</p>
    </section>)}
    {(section === 'refund' || section === 'support') && <SupportForm refund={section === 'refund'} />}
    <RightsLinks />
  </main>
}

// Share the localized PDF download across both entry points.
import { resumeApi } from './api'
import { serializeLayoutConfig, type ResumeLayoutConfig } from './resumeLayoutConfig'

// Keep the selected template and the preview language together.
export async function downloadResume(id: number, layout: ResumeLayoutConfig, locale: string) {
  const result = await resumeApi.exportResume(id, 'pdf', layout.templateStyle, serializeLayoutConfig(layout), locale)
  const apiBaseUrl = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'
  const downloadUrl = `${apiBaseUrl}${result.download_url}`
  const link = document.createElement('a')
  link.href = downloadUrl
  link.download = result.filename
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
}

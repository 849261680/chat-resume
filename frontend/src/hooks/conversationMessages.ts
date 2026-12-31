// Use the saved conversation language for assistant interruptions, including after reload.
import en from '../../locales/en/resume.json'
import zh from '../../locales/zh/resume.json'

// Old sessions have only the editor locale.
export function conversationMessages(language: string) {
  return language === 'en' ? en.editor : zh.editor
}

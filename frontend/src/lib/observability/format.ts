import { formatDateTimeValue } from '../datetime'
import { truncate } from '../utils'
import {
  EXECUTION_MODE_LABELS,
  RELATION_TYPE_LABELS,
  RETRIEVAL_MODE_LABELS,
  STATUS_LABELS,
  STATUS_TONES,
  mapLabel
} from './labels'

/** 字符串截断，统一从 lib/utils 复用（避免多份实现）。 */
export { truncate }

/** 观测端口径：空值/非法值统一 "无"，不替换斜杠。实现见 lib/datetime.ts。 */
export function formatDateTime(value: string | number | Date | null | undefined): string {
  return formatDateTimeValue(value, { fallback: '无' })
}

export function formatChatMode(value: string | null | undefined): string {
  if (value === 'DOCUMENT') {
    return '当前文档问答'
  }
  if (value === 'AUTO_DOCUMENT') {
    return '自动知识问答'
  }
  if (value === 'OPEN_CHAT') {
    return '开放式提问'
  }
  return value || '未知模式'
}

export function formatStatusLabel(value: string | null | undefined): string {
  return (value && STATUS_LABELS[value as keyof typeof STATUS_LABELS]) || value || '未知状态'
}

export function statusTone(value: string | null | undefined): string {
  return (value && STATUS_TONES[value as keyof typeof STATUS_TONES]) || 'idle'
}

export function formatExecutionMode(value: string | null | undefined): string {
  return mapLabel(value, EXECUTION_MODE_LABELS)
}

export function formatRelationType(value: string | null | undefined): string {
  return mapLabel(value, RELATION_TYPE_LABELS)
}

export function formatRetrievalMode(value: string | null | undefined): string {
  return mapLabel(value, RETRIEVAL_MODE_LABELS)
}

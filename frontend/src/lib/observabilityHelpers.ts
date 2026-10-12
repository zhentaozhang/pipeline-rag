import type { ChatSession, SessionDetail } from '../types/api'
import { chatModeLabel } from './chatModes'
import { formatDateTimeValue } from './datetime'
import { sessionTitle as buildSessionTitle } from './sessionUtils'

/**
 * 观测/追踪页的展示口径（状态、执行模式、路由关系、检索策略的中文名与色调）。
 *
 * 历史上这里是一个 barrel + 4 个实现文件（format / labels / session / exchange），
 * 但全部内容只有约 190 行、且只被 5 个页面消费 —— 拆分带来的是 5 次跳转而不是隔离。
 * 合并成一个模块：外部 import 路径（'../../lib/observabilityHelpers'）保持不变。
 *
 * 注意与 lib/format.ts 的分工：那边是**通用**数字/时间格式化，
 * 这里是**观测页特有**的枚举翻译与状态色调。
 */

const STATUS_LABELS: Record<string, string> = {
  RUNNING: '进行中',
  COMPLETED: '已完成',
  FAILED: '失败',
  STOPPED: '已停止',
  SKIPPED: '跳过',
  WARNING: '警告',
}

const STATUS_TONES: Record<string, string> = {
  RUNNING: 'running',
  COMPLETED: 'completed',
  FAILED: 'failed',
  STOPPED: 'stopped',
  SKIPPED: 'idle',
  WARNING: 'warning',
}

const EXECUTION_MODE_LABELS: Record<string, string> = {
  RAG_CHAT: '文档检索问答',
  REACT_AGENT: 'Agent 自主执行',
  CLARIFICATION: '路由澄清',
}

const RELATION_TYPE_LABELS: Record<string, string> = {
  FOLLOW_UP: '承接上文追问',
  TOPIC_SWITCH: '切换到新主题',
  FRESH_TOPIC: '独立新问题',
  UNKNOWN: '未识别',
}

const RETRIEVAL_MODE_LABELS: Record<string, string> = {
  DIRECT_QUERY: '直接检索',
  SECTION_FOCUSED: '定向查章节',
  ANALYTIC_DECOMPOSITION: '拆成多个子问题',
  UNKNOWN: '未识别',
}

function mapLabel(value: string | null | undefined, mapping: Record<string, string>, fallback = '未识别'): string {
  if (!value) return fallback
  return mapping[value] || value
}

/** 观测端口径：空值/非法值统一 "无"，不替换斜杠。实现见 lib/datetime.ts。 */
export function formatDateTime(value: string | number | Date | null | undefined): string {
  return formatDateTimeValue(value, { fallback: '无' })
}

/** 模式名与聊天端共用一份词表（lib/chatModes.ts），避免同一产品里出现三种叫法。 */
export function formatChatMode(value: string | null | undefined): string {
  return chatModeLabel(value)
}

export function formatStatusLabel(value: string | null | undefined): string {
  return (value && STATUS_LABELS[value]) || value || '未知状态'
}

export function statusTone(value: string | null | undefined): string {
  return (value && STATUS_TONES[value]) || 'idle'
}

/** 状态徽标的语义色调。与 components/admin/AdminStatusBadge 的 TONE_STYLE 一一对应。 */
export type StatusBadgeTone = 'success' | 'warning' | 'destructive' | 'primary' | 'default'

/**
 * 观测流（running/completed/failed/…）→ 徽标色调。
 * 这段映射之前以 TONE_MAP 的形式在两个文件里各抄一份，调用点还手写三元链
 * （`tone === 'error' ? 'destructive' : tone === 'failed' ? …`），现在只存在这里。
 */
export function statusToneOf(value: string | null | undefined): StatusBadgeTone {
  const tone = statusTone(value)
  if (tone === 'success' || tone === 'completed') return 'success'
  if (tone === 'warning') return 'warning'
  if (tone === 'failed' || tone === 'error') return 'destructive'
  if (tone === 'running') return 'primary'
  return 'default'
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

/**
 * 观测详情页拿到的是后端 debug 视图（页面里按 `Record<string, unknown>` 传递），
 * 字段宽度远超聊天侧的 `ExchangeItem`，也不保证一定存在。因此入口收 `unknown`
 * 并在内部逐层收窄：只读摘要真正需要的几个字段，读不到就当缺省。
 */
function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null ? (value as Record<string, unknown>) : null
}

function asString(value: unknown): string | undefined {
  return typeof value === 'string' && value ? value : undefined
}

/** 一轮 exchange 的自然语言摘要，用在观测详情页顶部。 */
export function buildExchangeStatusNarrative(exchange?: unknown): string {
  const root = asRecord(exchange)
  if (!root) return ''

  const trace = asRecord(root.debugTrace) ?? {}
  const intent = asRecord(trace.intentResolution) ?? {}

  const parts = [
    `当前查看的是 exchange ${String(root.exchangeId ?? '')}。`,
    `执行路径是“${formatExecutionMode(asString(trace.executionMode))}”。`,
  ]

  const relationType = asString(intent.relationType)
  const retrievalMode = asString(intent.retrievalMode)
  if (relationType) parts.push(`系统把这句判定为“${formatRelationType(relationType)}”。`)
  if (retrievalMode) parts.push(`检索策略是“${formatRetrievalMode(retrievalMode)}”。`)

  const status = asString(root.status)
  const errorMessage = asString(root.errorMessage)
  if (status === 'FAILED' && errorMessage) {
    parts.push(`当前结束原因：${errorMessage}`)
  } else if (status === 'COMPLETED') {
    parts.push('这轮已经成功完成，默认先看“结果与诊断”和“执行过程”两块。')
  }
  return parts.join(' ')
}

/**
 * 后台列表用的会话标题：28 字上限 + 「未命名会话」兜底。
 * 真正的实现（后端 AI 标题 → 最近提问 → 最近回答 → 兜底）在 lib/sessionUtils.ts，
 * 聊天侧用 22 字、认后端标题，两边靠参数区分而不是两份代码。
 */
export function sessionTitle(session: ChatSession | SessionDetail | null | undefined): string {
  return buildSessionTitle(session, { fallback: '未命名会话', maxLength: 28 })
}

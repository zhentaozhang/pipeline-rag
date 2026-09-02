import { formatExecutionMode, formatRelationType, formatRetrievalMode } from './format'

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
  if (!root) {
    return ''
  }
  const trace = asRecord(root.debugTrace) ?? {}
  const intent = asRecord(trace.intentResolution) ?? {}

  const parts = [
    `当前查看的是 exchange ${String(root.exchangeId ?? '')}。`,
    `执行路径是“${formatExecutionMode(asString(trace.executionMode))}”。`
  ]

  const relationType = asString(intent.relationType)
  const retrievalMode = asString(intent.retrievalMode)
  if (relationType) {
    parts.push(`系统把这句判定为“${formatRelationType(relationType)}”。`)
  }
  if (retrievalMode) {
    parts.push(`检索策略是“${formatRetrievalMode(retrievalMode)}”。`)
  }
  const status = asString(root.status)
  const errorMessage = asString(root.errorMessage)
  if (status === 'FAILED' && errorMessage) {
    parts.push(`当前结束原因：${errorMessage}`)
  } else if (status === 'COMPLETED') {
    parts.push('这轮已经成功完成，默认先看“结果与诊断”和“执行过程”两块。')
  }
  return parts.join(' ')
}

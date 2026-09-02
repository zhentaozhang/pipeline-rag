/**
 * 日期时间展示的**唯一实现**。
 *
 * 后台管理面板与观测面板对"空值/非法值"的文案要求不同（"-" vs "无"），
 * 对斜杠是否替换成横杠也不同，所以这里只保留一个按选项渲染的函数，
 * 两处调用方各自提供口径——避免第二份 Intl.DateTimeFormat 配置漂移
 * （历史上两份实现的年/月/日选项就已经各自维护过一轮）。
 */

export interface DateTimeOptions {
  /** 空值时的文案。 */
  fallback: string;
  /** true：解析失败时原样回显输入；false：回落到 fallback。 */
  preserveInvalid?: boolean;
  /** true：把 zh-CN 输出里的 "/" 换成 "-"（表格里与后端时间格式对齐）。 */
  normalizeSlashes?: boolean;
}

export function formatDateTimeValue(value: unknown, options: DateTimeOptions): string {
  if (!value) {
    return options.fallback;
  }

  const date = new Date(value as string | number | Date);
  if (Number.isNaN(date.getTime())) {
    return options.preserveInvalid ? String(value) : options.fallback;
  }

  const text = new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).format(date);

  return options.normalizeSlashes ? text.replace(/\//g, '-') : text;
}

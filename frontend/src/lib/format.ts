/**
 * 展示格式化的**唯一实现**（数字 / 百分比 / 文件大小 / 金额 / 耗时）。
 *
 * 历史上这些函数分在三处：(a) lib/manageFormat.ts、(b) components/admin/adminFormat.ts、
 * (c) 各页面里的局部写法。三份对"空值"给不同结果（"—" / "0" / "无"）——
 * 同一个字段在列表页显示 "—"、在详情页显示 "0"，用户会以为是两个不同的数。
 *
 * 口径：**无法解析 → fallback（默认 "—"）**；解析成功 → 按类型格式化。
 * 0 是合法值，永远显示 0，不要和"缺失"混为一谈。
 */

const DEFAULT_FALLBACK = '—';

function toFiniteNumber(value: unknown): number | null {
  // Number(null) === 0、Number('') === 0 —— 直接转型会把"没数据"显示成真实的 0。
  // 缺失只认 null / undefined / 空串；0 本身是合法测量值。
  if (value === null || value === undefined) return null;
  if (typeof value === 'string' && value.trim() === '') return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
}

/** 计数场景专用：缺失按 0 计（列表页要写"0 条"，不是"— 条"） */
function toCountNumber(value: unknown): number {
  if (value === null || value === undefined) return 0;
  if (typeof value === 'string' && value.trim() === '') return 0;
  const num = Number(value);
  return Number.isFinite(num) ? num : 0;
}

/** 通用数字：千分位。不能用 Number(value || 0) —— 空串会变成 0。 */
export function formatNumber(value: unknown, fallback = DEFAULT_FALLBACK): string {
  const num = toFiniteNumber(value);
  if (num === null) return fallback;
  return num.toLocaleString('zh-CN');
}

/** 计数类：缺失按 0 计（与 formatNumber 的"—"口径不同，这是刻意的）。 */
export function formatCount(value: unknown, fallback = '0'): string {
  const num = toCountNumber(value);
  if (num === 0 && value === null) return fallback;
  return num.toLocaleString('zh-CN');
}

/** 比例 → 百分比。value 是 0–1 的小数，0.9234 → "92.3%" */
export function formatRatio(value: unknown, digits = 1, fallback = DEFAULT_FALLBACK): string {
  const num = toFiniteNumber(value);
  if (num === null) return fallback;
  return `${(num * 100).toFixed(digits)}%`;
}

/** 耗时（毫秒）。0 与非法值都显示 fallback —— "0 ms" 会被误读成"瞬间完成"。 */
export function formatMs(value: unknown, fallback = DEFAULT_FALLBACK): string {
  const num = toFiniteNumber(value);
  return num !== null && num > 0 ? `${Math.round(num)} ms` : fallback;
}

/** 字节数 → B / KB / MB / GB（1024 进制，展示保留一位小数） */
export function formatFileSize(value: unknown, fallback = DEFAULT_FALLBACK): string {
  const size = toFiniteNumber(value);
  if (size === null || size < 0) return fallback;
  if (size < 1024) return `${Math.round(size)} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  if (size < 1024 * 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`;
  return `${(size / 1024 / 1024 / 1024).toFixed(1)} GB`;
}

/** 金额。后端成本字段是美元计价，这里只做展示格式化，不做汇率换算。 */
export function formatCost(value: unknown, fallback = DEFAULT_FALLBACK): string {
  const num = toFiniteNumber(value);
  return num === null ? fallback : `$${num.toFixed(4)}`;
}

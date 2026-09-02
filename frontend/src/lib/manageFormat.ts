import { formatCount, formatFileSize } from './format';
import { formatDateTimeValue } from './datetime';

/**
 * 后台管理面板的展示工具。
 * 格式化本体已统一到 lib/format.ts 与 lib/datetime.ts，这里只保留"管理端口径"的薄封装，
 * 免得 20 多个页面同时改 import。
 */

export { formatCount, formatFileSize };

/** ID 字段统一成字符串：后端有时给数字、有时给字符串，直接比较会漏。 */
export function normalizeCode(value: unknown): string {
  if (value === null || value === undefined) return '';
  return String(value).trim();
}

/** 两个 code 是否指向同一对象（都转字符串后比较，空值永远不等） */
export function hasCode(value: unknown, expected: unknown): boolean {
  const left = normalizeCode(value);
  const right = normalizeCode(expected);
  return Boolean(left) && left === right;
}

/** 管理端时间口径：空值显示 "-"，斜杠换成横杠（与后端时间格式对齐） */
export function formatDateTime(value: unknown): string {
  return formatDateTimeValue(value, { fallback: '-', normalizeSlashes: true });
}

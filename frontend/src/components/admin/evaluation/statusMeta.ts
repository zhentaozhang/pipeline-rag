import type { StatusBadgeTone } from '../../../lib/observabilityHelpers';

/** 后端 status：1 待评估 / 2 已评估 / 3 评估中。指标页与评估页共用这一份映射。 */
export function evaluationStatusMeta(value: unknown): { label: string; tone: StatusBadgeTone } {
  const code = Number(value ?? 1);
  if (code === 2) return { label: '已评估', tone: 'success' };
  if (code === 3) return { label: '评估中', tone: 'primary' };
  if (code === 1) return { label: '待评估', tone: 'default' };
  return { label: '未知', tone: 'default' };
}

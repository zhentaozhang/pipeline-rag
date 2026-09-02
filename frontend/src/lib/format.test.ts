import { describe, expect, it } from 'vitest';

import { formatCost, formatCount, formatFileSize, formatMs, formatNumber, formatRatio } from './format';

describe('format 统一口径', () => {
  it('数字：0 显示 0，缺失显示 fallback（不能混为一谈）', () => {
    expect(formatNumber(0)).toBe('0');
    expect(formatNumber(null)).toBe('—');
    expect(formatNumber(undefined)).toBe('—');
    expect(formatNumber('abc')).toBe('—');
    // 空串是"没填"，不是 0 —— Number('') === 0 这个坑必须挡住
    expect(formatNumber('')).toBe('—');
    expect(formatNumber('42')).toBe('42');
  });

  it('计数：缺失回落到 0（列表页要显示"0 条"而不是"— 条"）', () => {
    expect(formatCount(undefined)).toBe('0');
    expect(formatCount(1234)).toBe('1,234');
  });

  it('比例：0.9234 → 92.3%，0 → 0.0%', () => {
    expect(formatRatio(0.9234)).toBe('92.3%');
    expect(formatRatio(0)).toBe('0.0%');
    expect(formatRatio(null)).toBe('—');
    expect(formatRatio(undefined)).toBe('—');
    expect(formatRatio(0.5, 0)).toBe('50%');
  });

  it('耗时：0 与非法值都显示 fallback（"0 ms" 会被误读为瞬间完成）', () => {
    expect(formatMs(0)).toBe('—');
    expect(formatMs(1234.6)).toBe('1235 ms');
    expect(formatMs('x')).toBe('—');
  });

  it('文件大小按 1024 进制进位', () => {
    expect(formatFileSize(512)).toBe('512 B');
    expect(formatFileSize(1536)).toBe('1.5 KB');
    expect(formatFileSize(3 * 1024 * 1024)).toBe('3.0 MB');
    expect(formatFileSize(2 * 1024 ** 3)).toBe('2.0 GB');
    expect(formatFileSize(-1)).toBe('—');
  });

  it('金额保留 4 位小数，不做汇率换算', () => {
    expect(formatCost(0.0123456)).toBe('$0.0123');
    expect(formatCost(null)).toBe('—');
  });
});

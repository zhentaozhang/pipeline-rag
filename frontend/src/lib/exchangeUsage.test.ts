import { describe, expect, it } from 'vitest';
import { totalUsageOfExchanges, usageOfExchange } from './exchangeUsage';

describe('exchange 用量的唯一口径', () => {
  it('有 modelUsageTraces 时按其累加，不叠加 tokensUsed', () => {
    const usage = usageOfExchange({
      tokensUsed: 999,
      debugTrace: { modelUsageTraces: [{ totalTokens: 10, estimatedCost: 0.5 }, { totalTokens: 5, estimatedCost: 0.25 }] },
    });
    expect(usage).toEqual({ tokens: 15, cost: 0.75 });
  });

  it('没有 modelUsageTraces 时回落到 tokensUsed（成本为 0，不臆造）', () => {
    expect(usageOfExchange({ tokensUsed: 42 })).toEqual({ tokens: 42, cost: 0 });
  });

  it('空值/异常输入不抛错', () => {
    expect(usageOfExchange(null)).toEqual({ tokens: 0, cost: 0 });
    expect(usageOfExchange({ debugTrace: { modelUsageTraces: [] } })).toEqual({ tokens: 0, cost: 0 });
  });

  it('多轮汇总等于逐轮相加', () => {
    const list = [
      { tokensUsed: 5 },
      { debugTrace: { modelUsageTraces: [{ totalTokens: 7, estimatedCost: 1 }] } },
    ];
    expect(totalUsageOfExchanges(list)).toEqual({ tokens: 12, cost: 1 });
  });
});

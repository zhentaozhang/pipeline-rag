import type { ExchangeItem } from '../types/api';

/**
 * 一轮问答的模型用量：把 debugTrace.modelUsageTraces 汇总成 {tokens, cost}。
 *
 * 这段 reduce 之前在三个地方各写一遍（观测详情页、轮次时间线、会话详情页的
 * "累计 Token"），三份的兜底各不相同：有的会把 tokensUsed 再加一次，
 * 于是同一轮的 token 在列表页和详情页显示成两个数。
 *
 * 口径：**有 modelUsageTraces 就以它为准**（服务端已按每次模型调用累加），
 * 没有才回落到 exchange.tokensUsed —— 两者是同一批数据的粗细粒度，不能相加。
 */
export interface ExchangeUsage {
  tokens: number;
  cost: number;
}

export function usageOfExchange(exchange: unknown): ExchangeUsage {
  const root = (exchange ?? {}) as Partial<ExchangeItem> & {
    debugTrace?: { modelUsageTraces?: Array<{ totalTokens?: number; estimatedCost?: number }> } | null;
  };
  const traces = Array.isArray(root.debugTrace?.modelUsageTraces) ? root.debugTrace!.modelUsageTraces! : [];

  if (traces.length === 0) {
    return { tokens: Number(root.tokensUsed ?? 0), cost: 0 };
  }

  return traces.reduce<ExchangeUsage>(
    (acc, item) => ({
      tokens: acc.tokens + Number(item?.totalTokens ?? 0),
      cost: acc.cost + Number(item?.estimatedCost ?? 0),
    }),
    { tokens: 0, cost: 0 }
  );
}

/** 多轮汇总（会话详情页的"累计 Token"） */
export function totalUsageOfExchanges(exchanges: unknown[]): ExchangeUsage {
  return exchanges.reduce<ExchangeUsage>(
    (acc, item) => {
      const usage = usageOfExchange(item);
      return { tokens: acc.tokens + usage.tokens, cost: acc.cost + usage.cost };
    },
    { tokens: 0, cost: 0 }
  );
}

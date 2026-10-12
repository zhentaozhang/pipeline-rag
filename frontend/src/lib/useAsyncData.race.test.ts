import { describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { useAsyncData } from './useAsyncData';

describe('useAsyncData 重取契约', () => {
  it('refetch 后旧请求的响应不会把状态写回旧 key', async () => {
    let call = 0;
    const fetcher = vi.fn(async () => {
      call += 1;
      const mine = call;
      // 第一次请求慢、第二次快：旧结果后到，不能覆盖新结果
      await new Promise((r) => setTimeout(r, mine === 1 ? 80 : 10));
      return { value: mine };
    });

    const { result } = renderHook(() => useAsyncData(fetcher, []));
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    act(() => result.current.refetch());

    await waitFor(() => expect(result.current.data).toEqual({ value: 2 }));
    await new Promise((r) => setTimeout(r, 120));
    // 慢的第一次回来后不得覆盖
    expect(result.current.data).toEqual({ value: 2 });
    expect(result.current.loading).toBe(false);
  });
});

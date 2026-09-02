import { describe, expect, it, vi } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';

import { useAsyncData } from './useAsyncData';

describe('useAsyncData 轮询', () => {
  it('pollUntil 返回 false 时不启动轮询', async () => {
    const fetcher = vi.fn(async () => ({ running: false }));
    renderHook(() => useAsyncData(fetcher, [], { pollInterval: 10, pollUntil: (d) => Boolean(d?.running) }));
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 60));
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('pollUntil 为真时持续轮询', async () => {
    const fetcher = vi.fn(async () => ({ running: true }));
    renderHook(() => useAsyncData(fetcher, [], { pollInterval: 10, pollUntil: (d) => Boolean(d?.running) }));
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 80));
    expect(fetcher.mock.calls.length).toBeGreaterThan(1);
  });

  it('上一轮请求未完成时不叠加新请求', async () => {
    let inFlight = 0;
    let maxInFlight = 0;
    const fetcher = vi.fn(async () => {
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise((r) => setTimeout(r, 40));
      inFlight -= 1;
      return { running: true };
    });
    renderHook(() => useAsyncData(fetcher, [], { pollInterval: 5, pollUntil: (d) => Boolean(d?.running) }));
    await new Promise((r) => setTimeout(r, 120));
    expect(maxInFlight).toBe(1);
  });

  it('未设置 pollInterval 时只请求一次', async () => {
    const fetcher = vi.fn(async () => 1);
    renderHook(() => useAsyncData(fetcher, []));
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 50));
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('卸载后停止轮询（不再调用 fetcher）', async () => {
    const fetcher = vi.fn(async () => ({ running: true }));
    const { unmount } = renderHook(() =>
      useAsyncData(fetcher, [], { pollInterval: 10, pollUntil: (d) => Boolean(d?.running) })
    );
    await waitFor(() => expect(fetcher).toHaveBeenCalled());
    const before = fetcher.mock.calls.length;
    unmount();
    await act(async () => {
      await new Promise((r) => setTimeout(r, 60));
    });
    expect(fetcher.mock.calls.length).toBe(before);
  });
});

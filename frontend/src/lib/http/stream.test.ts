import { describe, expect, it } from 'vitest';

import type { StreamEvent } from '../../types/api';
import { consumeEventBlock } from './stream';

const collect = () => {
  const events: StreamEvent[] = [];
  return { events, handlers: { onEvent: (event: StreamEvent) => events.push(event) } };
};

describe('consumeEventBlock', () => {
  it('派发 data: 帧', () => {
    const { events, handlers } = collect();
    consumeEventBlock('data: {"type":"text","content":"hi"}\n\n', handlers);
    expect(events).toEqual([{ type: 'text', content: 'hi' }]);
  });

  it('忽略 SSE 注释帧（心跳保活不能抛错）', () => {
    const { events, handlers } = collect();
    expect(() => consumeEventBlock(': keep-alive\n\n', handlers)).not.toThrow();
    expect(events).toEqual([]);
  });

  it('忽略混在 data 帧前的注释行', () => {
    const { events, handlers } = collect();
    consumeEventBlock(': keep-alive\ndata: {"type":"done"}\n', handlers);
    expect(events).toEqual([{ type: 'done' }]);
  });

  it('忽略 event/id/retry 等非 data 字段行', () => {
    const { events, handlers } = collect();
    consumeEventBlock('event: message\nid: 7\nretry: 1000\n', handlers);
    expect(events).toEqual([]);
  });

  it('多行 data 仍然拼接成单个负载', () => {
    const { events, handlers } = collect();
    consumeEventBlock('data: {"type":"text",\ndata: "content":"multi"}\n', handlers);
    expect(events).toEqual([{ type: 'text', content: 'multi' }]);
  });
});
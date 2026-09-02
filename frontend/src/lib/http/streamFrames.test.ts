import { describe, expect, it } from 'vitest';

import { consumeEventBlock } from './stream';

const setup = () => {
  const frames = { count: 0 };
  const events: unknown[] = [];
  return {
    frames,
    events,
    handlers: {
      onFrame: () => {
        frames.count += 1;
      },
      onEvent: (event: unknown) => events.push(event),
    },
  };
};

describe('续传下标：按帧计数而不是按成功事件计数', () => {
  it('正常帧：帧数与事件数一致', () => {
    const { frames, events, handlers } = setup();
    consumeEventBlock('data: {"type":"text","content":"hi"}', handlers);
    expect(frames.count).toBe(1);
    expect(events).toHaveLength(1);
  });

  it('坏 JSON 帧也计入已消费（否则 resume 会无限重放同一帧）', () => {
    const { frames, events, handlers } = setup();
    expect(() => consumeEventBlock('data: {broken json', handlers)).toThrow();
    expect(frames.count).toBe(1);
    expect(events).toHaveLength(0);
  });

  it('心跳注释帧不计数（后端也不会把它写进缓冲）', () => {
    // 心跳走的是独立分支：consumeEventBlock 对纯注释块直接 return，不触发 onFrame。
    // 若这里改成计数，resume 下标会比后端缓冲多，重连时跳过真实事件。
    const { frames, handlers } = setup();
    consumeEventBlock(': keep-alive\n\n', handlers);
    expect(frames.count).toBe(0);
  });

  it('空块不计数', () => {
    const { frames, handlers } = setup();
    consumeEventBlock('   ', handlers);
    expect(frames.count).toBe(0);
  });

  it('一个块里多个裸 JSON 行：按块计一次', () => {
    const { frames, events, handlers } = setup();
    consumeEventBlock('{"type":"text","content":"a"}\n{"type":"text","content":"b"}', handlers);
    expect(frames.count).toBe(1);
    expect(events).toHaveLength(2);
  });
});

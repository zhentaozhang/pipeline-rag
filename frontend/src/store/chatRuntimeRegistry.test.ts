import { describe, expect, it, beforeEach } from 'vitest';

import { ChatRuntimeRegistry } from './chatRuntimeRegistry';

describe('ChatRuntimeRegistry', () => {
  let registry: ChatRuntimeRegistry;

  beforeEach(() => {
    registry = new ChatRuntimeRegistry();
  });

  it('runtimeOf 懒创建，同一会话返回同一对象', () => {
    const first = registry.runtimeOf('c1');
    expect(first).toEqual({ messages: [], draft: null, pending: '', stopping: false, handle: null });
    expect(registry.runtimeOf('c1')).toBe(first);
    expect(registry.hasRuntime('c2')).toBe(false);
    registry.runtimeOf('c2');
    expect(registry.hasRuntime('c2')).toBe(true);
  });

  it('运行标记支撑侧栏的运行状态', () => {
    registry.markRunning('c1', true);
    registry.markRunning('c2', true);
    expect(registry.isRunning('c1')).toBe(true);
    expect(registry.runningIds().sort()).toEqual(['c1', 'c2']);
    registry.markRunning('c1', false);
    expect(registry.runningIds()).toEqual(['c2']);
  });

  it('句柄可设置与清除（清除后为 null 而不是残留旧值）', () => {
    const handle = { controller: new AbortController(), done: Promise.resolve() };
    registry.setHandle('c1', handle as never);
    expect(registry.handleOf('c1')).toBe(handle);
    registry.setHandle('c1', null);
    expect(registry.handleOf('c1')).toBeNull();
  });

  it('drop 一次清空该会话的全部痕迹，不影响其他会话', () => {
    registry.runtimeOf('c1').pending = '排队的问题';
    registry.markRunning('c1', true);
    registry.markStopping('c1', true);
    registry.markDeleted('c1');
    registry.markRunning('c2', true);

    registry.drop('c1');

    expect(registry.hasRuntime('c1')).toBe(false);
    expect(registry.isRunning('c1')).toBe(false);
    expect(registry.isStopping('c1')).toBe(false);
    // deleted 是"墓碑"，由显式 unmark 管理，drop 不负责
    expect(registry.isDeleted('c1')).toBe(true);
    // c2 不受影响
    expect(registry.isRunning('c2')).toBe(true);
  });

  it('reset 清空全部（测试隔离用）', () => {
    registry.runtimeOf('c1');
    registry.markRunning('c1', true);
    registry.markDeleted('c1');
    registry.reset();
    expect(registry.hasRuntime('c1')).toBe(false);
    expect(registry.runningIds()).toEqual([]);
    expect(registry.isDeleted('c1')).toBe(false);
  });
});

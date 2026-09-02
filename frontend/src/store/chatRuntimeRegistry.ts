import type { Message } from '../components/chat/MessageList';
import type { StreamHandle } from './chatStream';

/**
 * 非当前会话的运行时缓存 + 流句柄 + 运行/停止标记。
 *
 * 这些状态此前是 chatStore.ts 里的五个模块级闭包变量
 * （runtimes / handles / running / stopping / deleted），
 * 只能通过 store action 间接验证，无法单测，也没法在测试之间干净重置。
 * 收进一个类之后：行为可单测，store 只负责"什么时候读写它"。
 */
export interface RuntimeState {
  messages: Message[];
  draft: Message | null;
  pending: string;
  stopping: boolean;
  handle: StreamHandle | null;
}

function emptyRuntime(): RuntimeState {
  return { messages: [], draft: null, pending: '', stopping: false, handle: null };
}

export class ChatRuntimeRegistry {
  private runtimes = new Map<string, RuntimeState>();
  private handles = new Map<string, StreamHandle>();
  private running = new Set<string>();
  private stopping = new Set<string>();
  private deleted = new Set<string>();

  /** 取（必要时创建）某个会话的运行时草稿区 */
  runtimeOf(conversationId: string): RuntimeState {
    let runtime = this.runtimes.get(conversationId);
    if (!runtime) {
      runtime = emptyRuntime();
      this.runtimes.set(conversationId, runtime);
    }
    return runtime;
  }

  /** 是否已有该会话的运行时缓存（不创建） */
  hasRuntime(conversationId: string): boolean {
    return this.runtimes.has(conversationId);
  }

  handleOf(conversationId: string): StreamHandle | null {
    return this.handles.get(conversationId) ?? null;
  }

  setHandle(conversationId: string, handle: StreamHandle | null): void {
    if (handle) this.handles.set(conversationId, handle);
    else this.handles.delete(conversationId);
  }

  markRunning(conversationId: string, value: boolean): void {
    if (value) this.running.add(conversationId);
    else this.running.delete(conversationId);
  }

  isRunning(conversationId: string): boolean {
    return this.running.has(conversationId);
  }

  markStopping(conversationId: string, value: boolean): void {
    if (value) this.stopping.add(conversationId);
    else this.stopping.delete(conversationId);
  }

  isStopping(conversationId: string): boolean {
    return this.stopping.has(conversationId);
  }

  /** 所有正在生成的会话 id（侧栏据此显示运行状态） */
  runningIds(): string[] {
    return Array.from(this.running);
  }

  markDeleted(conversationId: string): void {
    this.deleted.add(conversationId);
  }

  unmarkDeleted(conversationId: string): void {
    this.deleted.delete(conversationId);
  }

  isDeleted(conversationId: string): boolean {
    return this.deleted.has(conversationId);
  }

  /** 删除会话时一次性清空它的全部运行时痕迹 */
  drop(conversationId: string): void {
    this.runtimes.delete(conversationId);
    this.handles.delete(conversationId);
    this.running.delete(conversationId);
    this.stopping.delete(conversationId);
  }

  /** 测试用：整体重置（生产代码不应调用） */
  reset(): void {
    this.runtimes.clear();
    this.handles.clear();
    this.running.clear();
    this.stopping.clear();
    this.deleted.clear();
  }
}

/** 进程内单例：一个标签页一份运行时状态（与 store 生命周期一致） */
export const chatRuntimes = new ChatRuntimeRegistry();

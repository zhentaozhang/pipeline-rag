import React from 'react';
import type { ExchangeReference } from '../../types/api';
import { useChatStore } from '../../store/chatStore';
import { ChatMessageItem } from './ChatMessageItem';

export interface Message {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  thinkingSteps?: string[];
  references?: ExchangeReference[];
  recommendations?: string[];
  status?: string;
  statusText?: string;
  errorMessage?: string;
  routeExplain?: Record<string, unknown> | null;
  exchangeId?: number;
  createdAt?: string;
  updatedAt?: string;
}

/**
 * 正在流式生成的那一条单独订阅 streamingDraft。
 * 这样每来一个 token 只重渲染这一个组件，历史消息的 props 引用不变、React.memo 全部命中。
 */
const StreamingDraftItem: React.FC = () => {
  const draft = useChatStore((state) => state.streamingDraft);
  if (!draft) return null;
  return <ChatMessageItem key={draft.id} message={draft} />;
};

/**
 * role="log" 但不带 aria-live：
 *
 * 流式回答每来一个 token 都会改动流式气泡的文本节点，如果这里 aria-live="polite"，
 * 读屏器会把"整段已生成内容"当作新内容反复播报——用户听到的是同一句话被打断重念几十遍。
 * 正确的做法是：消息列表用 role="log" 提供语义与导航，播报交给
 * ChatMessageItem 里那条"生成中/已完成"的状态行（它只在状态真正变化时更新）。
 */
const MessageListImpl: React.FC<{ messages: Message[] }> = ({ messages }) => (
  <div role="log" aria-label="对话消息" className="flex flex-col gap-6">
    {messages.map((message) => (
      <ChatMessageItem key={message.id} message={message} />
    ))}
    <StreamingDraftItem />
  </div>
);

export const MessageList = React.memo(MessageListImpl);

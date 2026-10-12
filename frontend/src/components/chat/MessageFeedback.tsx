import React, { useState } from 'react';
import { Copy, ThumbsDown, ThumbsUp } from 'lucide-react';
import type { Message } from '../../types/chat';
import { Button } from '../ui/Button';
import { IconButton } from '../ui/IconButton';
import { useChatStore } from '../../store/chatStore';
import { chatApi } from '../../lib/api';
import { toast } from '../../lib/toast';
import { errorMessage } from '../../lib/utils';

/** 反馈接口要的是 exchange 号；新消息可能还没有，只能从 id 里反推 */
function resolveExchangeId(message: Message): string | null {
  if (typeof message.exchangeId === 'number') return String(message.exchangeId);
  const match = /^exchange-(\d+)-/.exec(message.id);
  return match ? match[1] : null;
}

/** 一条回答的操作行：复制、点赞、点踩（点踩展开"期望答案"表单） */
export const MessageFeedback: React.FC<{ message: Message }> = ({ message }) => {
  const currentConversationId = useChatStore((state) => state.currentConversationId);
  const [panelOpen, setPanelOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [groundTruth, setGroundTruth] = useState('');
  const fieldId = React.useId();

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(message.content);
      toast({ title: '回答已复制', variant: 'success' });
    } catch {
      // 非安全上下文下 clipboard 不可用，明确提示而不是假装成功
      toast({ title: '复制失败', description: '当前环境不允许访问剪贴板，请手动选中复制', variant: 'error' });
    }
  };

  /**
   * 三个动作走两个接口，语义不同：
   * - 点赞 / 点踩 = 评价，走 `/api/chat/rate`（进 EXCHANGE_RATING_TOTAL 指标、feedback 表）；
   * - 点踩后填的"期望答案" = ground truth，走 `/api/chat/exchange/feedback`
   *   （后端要求 groundTruth 非空，只有这条路径能带文本）。
   *
   * 之前点赞也走 feedback 接口、把**回答正文**当 groundTruth 上报：既污染了评测集
   * （模型自己的回答被当成标准答案），又让"有帮助"这条评价完全丢失。
   */
  const rate = async (rating: 1 | -1) => {
    const exchangeId = resolveExchangeId(message);
    if (!exchangeId) {
      toast({ title: '无法提交反馈', description: '这条回答还没有对应的交换记录', variant: 'error' });
      return;
    }
    setBusy(true);
    try {
      await chatApi.rateExchange(currentConversationId, exchangeId, rating);
      setDone(true);
      setPanelOpen(false);
      toast({
        title: rating === 1 ? '已记录「有帮助」' : '已提交反馈',
        description: rating === 1 ? '感谢评价，会用于调整检索与生成策略' : '感谢校对，我们会用它改进检索与生成',
        variant: 'success'
      });
    } catch (error) {
      toast({ title: '反馈提交失败', description: errorMessage(error, '请稍后重试'), variant: 'error' });
    } finally {
      setBusy(false);
    }
  };

  /** 提交期望答案：先落评测集，再记一条"踩"（评价失败不影响已经入库的样本） */
  const submitGroundTruth = async (value: string) => {
    const exchangeId = resolveExchangeId(message);
    if (!exchangeId) {
      toast({ title: '无法提交反馈', description: '这条回答还没有对应的交换记录', variant: 'error' });
      return;
    }
    setBusy(true);
    try {
      await chatApi.submitFeedback(currentConversationId, exchangeId, value);
      setDone(true);
      setPanelOpen(false);
      toast({ title: '反馈已提交', description: '已加入评测集，感谢校对', variant: 'success' });
      void chatApi.rateExchange(currentConversationId, exchangeId, -1).catch(() => undefined);
    } catch (error) {
      toast({ title: '反馈提交失败', description: errorMessage(error, '请稍后重试'), variant: 'error' });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex flex-wrap items-center gap-1 border-t border-border/40 pt-2">
      <IconButton label="复制这条回答" hint="复制" icon={<Copy size={14} />} size="sm" onClick={() => void handleCopy()} />
      <IconButton
        label="这条回答有帮助"
        hint="有帮助"
        icon={<ThumbsUp size={14} />}
        size="sm"
        disabled={busy || done}
        onClick={() => void rate(1)}
      />
      <IconButton
        label="这条回答有问题，填写正确答案"
        hint="有问题"
        icon={<ThumbsDown size={14} />}
        size="sm"
        aria-expanded={panelOpen}
        aria-controls={`${fieldId}-panel`}
        disabled={busy}
        onClick={() => setPanelOpen((open) => !open)}
      />
      {done ? <span className="text-xs text-muted-foreground">反馈已提交</span> : null}
      {panelOpen ? (
        <form
          id={`${fieldId}-panel`}
          className="mt-2 w-full space-y-2"
          onSubmit={(event) => {
            event.preventDefault();
            void submitGroundTruth(groundTruth.trim());
          }}
        >
          <label className="sr-only" htmlFor={`${fieldId}-ground-truth`}>
            期望的正确答案
          </label>
          <textarea
            id={`${fieldId}-ground-truth`}
            value={groundTruth}
            rows={3}
            placeholder="写下你期望的正确答案，帮助改进检索与生成"
            onChange={(event) => setGroundTruth(event.target.value)}
            className="w-full rounded-md border border-border bg-background px-3 py-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
          <div className="flex gap-2">
            <Button type="submit" size="sm" loading={busy} disabled={!groundTruth.trim()}>
              提交
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => setPanelOpen(false)}>
              取消
            </Button>
          </div>
        </form>
      ) : null}
    </div>
  );
};

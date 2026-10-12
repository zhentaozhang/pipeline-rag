import React, { useEffect, useState } from 'react';
import { ArrowUp, Square } from 'lucide-react';
import TextareaAutosize from 'react-textarea-autosize';
import { useShallow } from 'zustand/react/shallow';
import { Button } from '../ui/Button';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { Field, Select } from '../ui/Field';
import { IconButton } from '../ui/IconButton';
import { useChatStore } from '../../store/chatStore';
import {
  CHAT_MODES,
  CHAT_MODE_LABEL as MODE_LABEL,
  CHAT_MODE_ORDER as MODE_ORDER,
  CHAT_MODE_PLACEHOLDER as PLACEHOLDER,
  type ChatMode
} from '../../lib/chatModes';

export const ChatInput: React.FC = () => {
  const {
    sendMessage,
    isStreaming,
    isStopping,
    stopStreaming,
    chatMode,
    setChatMode,
    documentOptions,
    selectedDocumentId,
    setSelectedDocumentId,
    refreshDocumentOptions,
    startNewConversation,
    pendingQuestion,
    clearPendingQuestion,
    messageCount
  } = useChatStore(
    useShallow((state) => ({
      sendMessage: state.sendMessage,
      isStreaming: state.isStreaming,
      isStopping: state.isStopping,
      stopStreaming: state.stopStreaming,
      chatMode: state.chatMode,
      setChatMode: state.setChatMode,
      documentOptions: state.documentOptions,
      selectedDocumentId: state.selectedDocumentId,
      setSelectedDocumentId: state.setSelectedDocumentId,
      refreshDocumentOptions: state.refreshDocumentOptions,
      startNewConversation: state.startNewConversation,
      pendingQuestion: state.pendingQuestion,
      clearPendingQuestion: state.clearPendingQuestion,
      messageCount: state.messages.length
    }))
  );

  const [input, setInput] = useState('');
  /**
   * 切换模式 / 切换文档都会开新对话，先等用户确认。
   * 两种确认原来是两个 state + 两个 <ConfirmDialog>（文案、按钮、回调各写一遍），
   * 其实只有"确认后做什么"不同 —— 收成一个待确认意图。
   */
  const [pendingChange, setPendingChange] = useState<
    { kind: 'mode'; mode: ChatMode } | { kind: 'document'; documentId: string } | null
  >(null);

  useEffect(() => {
    void refreshDocumentOptions();
  }, [refreshDocumentOptions]);

  const hasConversation = messageCount > 0;

  const handleSubmit = () => {
    const text = input.trim();
    if (!text) return;
    setInput('');
    // 流式中提交不会打断当前回答：store 会把它排进 pendingQuestion，本轮结束后自动发出
    void sendMessage(text);
  };

  const requestMode = (mode: ChatMode) => {
    if (mode === chatMode) return;
    if (hasConversation) {
      setPendingChange({ kind: 'mode', mode });
      return;
    }
    setChatMode(mode);
  };

  const requestDocument = (documentId: string) => {
    if (documentId === selectedDocumentId) return;
    if (documentId && hasConversation) {
      setPendingChange({ kind: 'document', documentId });
      return;
    }
    setSelectedDocumentId(documentId);
  };

  const confirmPendingChange = () => {
    const change = pendingChange;
    setPendingChange(null);
    if (!change) return;
    startNewConversation();
    if (change.kind === 'mode') setChatMode(change.mode);
    else setSelectedDocumentId(change.documentId);
  };

  return (
    <div className="flex w-full flex-col items-center gap-2">
      {pendingQuestion ? (
        <div
          role="status"
          className="flex w-full items-center gap-2 rounded-lg border border-border/60 bg-secondary/50 px-3 py-1.5 text-xs text-foreground"
        >
          <span className="min-w-0 flex-1 truncate">
            已排队：{pendingQuestion}
            <span className="text-muted-foreground"> · 本轮结束后自动发送</span>
          </span>
          <Button size="sm" variant="ghost" onClick={clearPendingQuestion}>
            取消排队
          </Button>
        </div>
      ) : null}

      <div className="hidden w-full flex-wrap items-center gap-1 xl:flex">
        {MODE_ORDER.map((mode) => (
          <Button
            key={mode}
            size="sm"
            variant="ghost"
            aria-pressed={chatMode === mode}
            disabled={isStreaming}
            onClick={() => requestMode(mode)}
            className={`rounded-full px-4 font-medium ${
              chatMode === mode
                ? 'bg-primary/10 text-primary hover:bg-primary/15'
                : 'text-muted-foreground'
            }`}
          >
            {MODE_LABEL[mode]}
          </Button>
        ))}
      </div>

      {chatMode === CHAT_MODES.DOCUMENT ? (
        <div className="flex w-full items-center gap-2">
          {/* 用共享的 Select（Field 会自动串 label / aria-describedby / aria-invalid），
              原来这里是一份手写的原生 select，样式与校验提示都没走同一套 */}
          <Field label="选择要提问的文档" hint={selectedDocumentId ? undefined : '文档问答需要先选一篇文档'} className="max-w-xs flex-1">
            <Select
              value={selectedDocumentId}
              onChange={(event) => requestDocument(event.target.value)}
              className="h-8 text-xs"
            >
              <option value="">-- 选择文档 --</option>
              {documentOptions.map((option) => (
                <option key={option.documentId} value={option.documentId}>
                  {option.documentName}
                </option>
              ))}
            </Select>
          </Field>
        </div>
      ) : null}

      <form
        className="relative w-full rounded-2xl border border-border/50 bg-secondary/30 backdrop-blur-xl transition-colors focus-within:border-border"
        onSubmit={(event) => {
          event.preventDefault();
          handleSubmit();
        }}
      >
        <label htmlFor="chat-input" className="sr-only">
          输入你的问题
        </label>
        <TextareaAutosize
          id="chat-input"
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={(event) => {
            // 输入法组词中的 Enter 是"确认候选词"，不是"发送"。
            // 中文/日文用户用拼音或假名输入时，keydown 的 key 仍然是 'Enter'
            // 且 isComposing 为 true；不判断这一位，选词瞬间就会把半截问题发出去。
            // nativeEvent 是真实 DOM 事件，React 合成事件上没有 isComposing。
            if (event.nativeEvent.isComposing || event.keyCode === 229) {
              return;
            }
            if (event.key === 'Enter' && !event.shiftKey) {
              event.preventDefault();
              handleSubmit();
            }
          }}
          minRows={1}
          maxRows={8}
          placeholder={isStreaming ? '正在生成回答…可以直接输入，发送后排在本轮之后' : PLACEHOLDER[chatMode]}
          className="min-h-[52px] w-full resize-none bg-transparent px-4 py-3 pr-32 text-sm text-foreground placeholder:text-muted-foreground focus:outline-none"
        />
        <div className="absolute bottom-3 right-3 flex items-center gap-1">
          {isStreaming ? (
            <Button size="sm" variant="outline" loading={isStopping} onClick={() => void stopStreaming()}>
              {!isStopping ? <Square size={12} aria-hidden="true" /> : null}
              停止生成
            </Button>
          ) : null}
          <IconButton
            label="发送消息"
            hint="发送"
            icon={<ArrowUp size={16} />}
            size="md"
            variant="solid"
            disabled={!input.trim()}
            onClick={handleSubmit}
          />
        </div>
      </form>

      <ConfirmDialog
        open={pendingChange !== null}
        title={pendingChange?.kind === 'mode' ? '切换对话模式？' : '更换提问文档？'}
        description={
          pendingChange?.kind === 'mode'
            ? `切换后当前对话将清空，历史消息仍可在左侧会话列表里找回。新问题会以「${MODE_LABEL[pendingChange.mode]}」模式发起。`
            : '切换后当前对话将清空，避免把两篇文档的答案混在同一条会话里。'
        }
        confirmLabel="切换并新建对话"
        onConfirm={confirmPendingChange}
        onCancel={() => setPendingChange(null)}
      />
    </div>
  );
};

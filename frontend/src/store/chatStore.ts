import { create } from 'zustand';

import type { Message } from '../types/chat';
import type { ChatSession, DocumentOption } from '../types/api';
import { chatApi, createConversationId } from '../lib/api';
import { CHAT_MODES, type ChatMode } from '../lib/chatModes';
import { toast } from '../lib/toast';
import { errorMessage } from '../lib/utils';
import { createUserMessage, loadConversationPayload, runTurn, type StreamHandle } from './chatStream';
import { chatRuntimes, type RuntimeState } from './chatRuntimeRegistry';

// 模式常量与中文名收在 lib/chatModes.ts；这里 re-export 只为不改动既有 import 路径
export { CHAT_MODES } from '../lib/chatModes';
export type { ChatMode } from '../lib/chatModes';

/** 页面级错误的来源：决定「重试」按钮重新拉什么，避免一错就全屏提示 */
export type PageErrorScope = 'sessions' | 'conversation' | '';

interface ChatState {
  sessions: ChatSession[];
  currentConversationId: string;
  messages: Message[];
  /** 正在流式生成的那一条。与 messages 分开存：以前每来一个 token 都要复制整个
   *  messages 数组（长对话下等于每 token 一次 O(n) 拷贝 + 全列表重渲染）。 */
  streamingDraft: Message | null;
  isStreaming: boolean;
  isStopping: boolean;
  /** 所有正在生成的会话 id：侧栏据此显示每个会话的运行状态 */
  runningConversationIds: string[];
  chatMode: ChatMode;
  documentOptions: DocumentOption[];
  selectedDocumentId: string;
  selectedDocumentName: string;
  /** 流式中用户提交的问题，本轮结束后自动发出 */
  pendingQuestion: string;
  currentStreamHandle: StreamHandle | null;
  loadingSessions: boolean;
  loadingConversation: boolean;
  pageError: string;
  pageErrorScope: PageErrorScope;
  /** 需要把地址栏改成 /chat/<id> 或 /chat 时，由路由层消费一次后清空。
   *  store 不 import react-router（那会把状态层绑死在浏览器历史上），
   *  只声明"该导航到哪"，由 ChatPage 落地。 */
  pendingNavigation: string | null;

  refreshSessions: () => Promise<void>;
  refreshDocumentOptions: () => Promise<void>;
  loadConversation: (conversationId: string, force?: boolean) => Promise<void>;
  deleteSession: (conversationId: string) => Promise<void>;
  renameSession: (conversationId: string, title: string) => Promise<void>;
  pinSession: (conversationId: string, pinned: boolean) => Promise<void>;
  startNewConversation: () => void;
  setChatMode: (mode: ChatMode) => void;
  setSelectedDocumentId: (id: string) => void;
  sendMessage: (question: string) => Promise<void>;
  clearPendingQuestion: () => void;
  regenerate: (assistantMessageId: string) => Promise<void>;
  retryLast: () => Promise<void>;
  editAndResend: (userMessageId: string, newText: string) => Promise<void>;
  stopStreaming: () => Promise<void>;
  setPageError: (err: string) => void;
  clearPageError: () => void;
  retryPageError: () => Promise<void>;
  consumePendingNavigation: () => string | null;
  /** 测试用：清空运行时缓存（runtimes / 句柄 / 运行标记）。生产代码不应调用。 */
  resetRuntimes: () => void;
}

export const useChatStore = create<ChatState>((set, get) => {
  // 运行时状态在 ChatRuntimeRegistry 里（可单测、可重置）；
  // 这里只是语法糖，让原有代码读起来不变。
  const runtimeOf = (conversationId: string): RuntimeState =>
    chatRuntimes.runtimeOf(conversationId);

  // 运行态读写的薄封装。原来这里是三个 Proxy（running / stopping / handles）加一个
  // deleted 对象，把 Map/Set 伪装成 Record 让旧代码"读起来不变"——代价是每个读写都要
  // 走一遍 Proxy trap，且 Object.keys/delete 的语义全靠自己维护。既然调用点只有本文件，
  // 直接调 registry 的方法，少一层间接。
  const isRunning = (conversationId: string) => chatRuntimes.isRunning(conversationId);
  const isStopping = (conversationId: string) => chatRuntimes.isStopping(conversationId);
  const handleOf = (conversationId: string) => chatRuntimes.handleOf(conversationId);
  const runningIds = () => chatRuntimes.runningIds();
  const setRunning = (conversationId: string, value: boolean) =>
    chatRuntimes.markRunning(conversationId, value);
  const setStopping = (conversationId: string, value: boolean) =>
    chatRuntimes.markStopping(conversationId, value);
  const setHandle = (conversationId: string, handle: StreamHandle | null) =>
    chatRuntimes.setHandle(conversationId, handle);
  const isDeleted = (conversationId: string) => chatRuntimes.isDeleted(conversationId);

  /** 把当前会话的可见状态写回缓存，供切换/后台完成时使用 */
  const persistCurrent = () => {
    const state = get();
    if (!state.currentConversationId) return;
    const runtime = runtimeOf(state.currentConversationId);
    runtime.messages = state.messages;
    runtime.draft = state.streamingDraft;
    runtime.pending = state.pendingQuestion;
    runtime.stopping = state.isStopping;
    runtime.handle = state.currentStreamHandle;
  };

  /** 切换当前会话：从缓存或新加载的数据恢复可见状态 */
  const activate = (conversationId: string, messages?: Message[]) => {
    if (conversationId) {
      const runtime = runtimeOf(conversationId);
      if (messages) runtime.messages = messages;
      set({
        currentConversationId: conversationId,
        messages: runtime.messages,
        streamingDraft: runtime.draft,
        pendingQuestion: runtime.pending,
        isStreaming: isRunning(conversationId),
        isStopping: isStopping(conversationId),
        currentStreamHandle: handleOf(conversationId),
        runningConversationIds: runningIds()
      });
      return;
    }
    set({
      currentConversationId: '',
      messages: [],
      streamingDraft: null,
      pendingQuestion: '',
      isStreaming: false,
      isStopping: false,
      currentStreamHandle: null,
      runningConversationIds: runningIds()
    });
  };

  /** 会话 id → 地址栏目标。集中在一处，避免每个 action 各自拼 `/chat/${id}` 漏掉空值分支 */
  const chatPath = (conversationId: string) => (conversationId ? `/chat/${conversationId}` : '/chat');

  const syncCurrentRunning = (conversationId: string) => {
    if (get().currentConversationId !== conversationId) {
      set({ runningConversationIds: runningIds() });
      return;
    }
    set({
      isStreaming: isRunning(conversationId),
      isStopping: isStopping(conversationId),
      currentStreamHandle: handleOf(conversationId),
      runningConversationIds: runningIds()
    });
  };

  const patchDraft = (conversationId: string, updater: (draft: Message) => Message) => {
    if (get().currentConversationId === conversationId) {
      const draft = get().streamingDraft;
      if (draft) set({ streamingDraft: updater(draft) });
      return;
    }
    const runtime = runtimeOf(conversationId);
    if (runtime.draft) runtime.draft = updater(runtime.draft);
  };

  const appendMessage = (conversationId: string, message: Message) => {
    if (get().currentConversationId === conversationId) {
      set((state) => ({ messages: [...state.messages, message] }));
      return;
    }
    const runtime = runtimeOf(conversationId);
    runtime.messages = [...runtime.messages, message];
  };

  const replaceMessages = (conversationId: string, messages: Message[]) => {
    if (get().currentConversationId === conversationId) {
      set({ messages });
      return;
    }
    runtimeOf(conversationId).messages = messages;
  };

  const messagesOf = (conversationId: string): Message[] =>
    get().currentConversationId === conversationId
      ? get().messages
      : runtimeOf(conversationId).messages;

  /** 结束流式：草稿落成正式消息，再决定是否发出排队的问题 */
  const finishTurn = (conversationId: string) => {
    if (isDeleted(conversationId)) {
      setHandle(conversationId, null);
      setRunning(conversationId, false);
      setStopping(conversationId, false);
      set({ runningConversationIds: runningIds() });
      return;
    }
    const runtime = runtimeOf(conversationId);
    const draft =
      get().currentConversationId === conversationId ? get().streamingDraft : runtime.draft;
    const baseMessages = messagesOf(conversationId);
    const nextMessages = draft ? [...baseMessages, draft] : baseMessages;
    replaceMessages(conversationId, nextMessages);

    const queued =
      get().currentConversationId === conversationId ? get().pendingQuestion : runtime.pending;
    setHandle(conversationId, null);
    setRunning(conversationId, false);
    setStopping(conversationId, false);

    if (get().currentConversationId === conversationId) {
      set({
        streamingDraft: null,
        pendingQuestion: '',
        isStreaming: false,
        isStopping: false,
        currentStreamHandle: null,
        runningConversationIds: runningIds()
      });
    } else {
      runtime.draft = null;
      runtime.pending = queued || '';
      runtime.stopping = false;
      runtime.handle = null;
      set({ runningConversationIds: runningIds() });
    }

    void get().refreshSessions();
    if (queued) {
      if (get().currentConversationId === conversationId) {
        set({ pendingQuestion: '' });
        void get().sendMessage(queued);
      } else {
        // 后台会话排队的问题保留在该会话里，切回去时仍可见
        runtimeOf(conversationId).pending = queued;
      }
    }
  };

  /** 跑一轮流式；调用方负责先把用户问题放进 messages */
  const runStream = async (question: string, conversationId: string) => {
    const { chatMode, selectedDocumentId } = get();
    setRunning(conversationId, true);
    if (get().currentConversationId === conversationId) {
      set({ isStreaming: true, isStopping: false, pageError: '', pageErrorScope: '' });
    } else {
      set({ runningConversationIds: runningIds() });
    }

    await runTurn({ conversationId, chatMode, selectedDocumentId }, question, {
      setDraft: (draft) => {
        if (get().currentConversationId === conversationId) set({ streamingDraft: draft });
        else runtimeOf(conversationId).draft = draft;
      },
      patchDraft: (updater) => patchDraft(conversationId, updater),
      setStreamHandle: (handle) => {
        setHandle(conversationId, handle);
        syncCurrentRunning(conversationId);
      },
      onFinish: () => finishTurn(conversationId)
    });
  };

  /**
   * 新对话先向后端登记一个会话 id，失败再退回本地 id（离线/接口异常时仍可继续对话）。
   * 之前这里把 chatApi 强转成一个 createSession 可选的类型再判断"有没有这个方法"，
   * 但 createSession 在 api/chat.ts 里是必存在的——那段判断永远不会走 else 分支，
   * 只是把真实的失败原因（网络/鉴权）藏了起来。
   */
  const ensureConversationId = async (): Promise<string> => {
    const current = get().currentConversationId;
    if (current) return current;
    let conversationId: string;
    try {
      conversationId = (await chatApi.createSession())?.conversationId || '';
    } catch {
      conversationId = '';
    }
    // 登记失败（离线/鉴权异常）时用本地 id 兜底，本轮仍可继续，刷新后再以后端为准
    if (!conversationId) conversationId = createConversationId();
    set({ currentConversationId: conversationId });
    return conversationId;
  };

  return {
    sessions: [],
    currentConversationId: '',
    messages: [],
    streamingDraft: null,
    isStreaming: false,
    isStopping: false,
    runningConversationIds: [],
    chatMode: CHAT_MODES.AUTO_DOCUMENT,
    documentOptions: [],
    selectedDocumentId: '',
    selectedDocumentName: '',
    pendingQuestion: '',
    currentStreamHandle: null,
    loadingSessions: false,
    loadingConversation: false,
    pageError: '',
    pageErrorScope: '',
    // 空串=无需导航；'/' 表示回到 /chat（新对话）；'/chat/xxx' 表示切到该会话
    pendingNavigation: null,

    setPageError: (err) => set({ pageError: err, pageErrorScope: 'sessions' }),
    clearPageError: () => set({ pageError: '', pageErrorScope: '' }),
    retryPageError: async () => {
      const { pageErrorScope, currentConversationId } = get();
      set({ pageError: '', pageErrorScope: '' });
      if (pageErrorScope === 'conversation' && currentConversationId) await get().loadConversation(currentConversationId, true);
      else await get().refreshSessions();
    },
    refreshSessions: async () => {
      set({ loadingSessions: true });
      try {
        const data = await chatApi.listSessions();
        set({ sessions: Array.isArray(data) ? data : [] });
      } catch (error) {
        // 页面级：会话列表拿不到，侧边栏整块不可用
        set({ pageError: errorMessage(error, '加载会话列表失败，请检查网络后重试'), pageErrorScope: 'sessions' });
      } finally {
        set({ loadingSessions: false });
      }
    },

    refreshDocumentOptions: async () => {
      try {
        const data = await chatApi.listKnowledgeDocumentOptions();
        set({ documentOptions: Array.isArray(data) ? data : [] });
      } catch (error) {
        // 操作级：文档下拉失败不影响主流程，一条 toast 足够
        toast({ title: '加载可选文档失败', description: errorMessage(error, '请稍后重试'), variant: 'error' });
      }
    },

    startNewConversation: () => {
      // 正在生成的会话留在后台继续，切到新对话不打断它
      persistCurrent();
      activate('');
      set({
        selectedDocumentId: '',
        selectedDocumentName: '',
        pageError: '',
        pageErrorScope: '',
        // 地址栏必须回到 /chat：否则停在旧会话 id 上，刷新会把用户"送回"刚才那段对话
        pendingNavigation: chatPath(''),
      });
    },

    consumePendingNavigation: () => {
      const target = get().pendingNavigation;
      if (target !== null) set({ pendingNavigation: null });
      return target;
    },

    resetRuntimes: () => {
      chatRuntimes.reset();
      set({ runningConversationIds: [] });
    },

    setChatMode: (mode) => {
      if (get().isStreaming || get().chatMode === mode) return;
      // 不再静默清空对话：要不要开新对话由视图层确认后显式调 startNewConversation
      set({ chatMode: mode, pageError: '', pageErrorScope: '' });
    },

    setSelectedDocumentId: (id) => {
      const option = get().documentOptions.find((item) => item.documentId === id);
      set({ selectedDocumentId: id, selectedDocumentName: option ? option.documentName : '' });
    },

    loadConversation: async (conversationId, force = false) => {
      if (!conversationId) return;

      persistCurrent();
      // 同一标签页里已经加载/正在流式的会话：直接恢复，避免覆盖实时草稿
      const existing = chatRuntimes.hasRuntime(conversationId)
        ? chatRuntimes.runtimeOf(conversationId)
        : null;
      if (!force && existing && (existing.messages.length > 0 || existing.draft || isRunning(conversationId))) {
        activate(conversationId);
        return;
      }

      set({ loadingConversation: true, pageError: '', pageErrorScope: '' });
      try {
        const { session, messages } = await loadConversationPayload(conversationId);
        activate(conversationId, messages);
        set({
          chatMode: (session.chatMode as ChatMode) || CHAT_MODES.OPEN_CHAT,
          selectedDocumentId: session.selectedDocumentId || '',
          selectedDocumentName: session.selectedDocumentName || ''
        });
      } catch (error) {
        // 页面级：详情拿不到整页就真的没内容（例如 URL 里的会话已被删除）
        set({ pageError: errorMessage(error, '加载会话失败，可能已被删除'), pageErrorScope: 'conversation' });
      } finally {
        set({ loadingConversation: false });
      }
    },
    deleteSession: async (conversationId) => {
      if (!conversationId) return;
      const snapshot = get().sessions;
      const wasCurrent = get().currentConversationId === conversationId;

      chatRuntimes.markDeleted(conversationId);
      const handle = handleOf(conversationId);
      if (handle) handle.controller.abort();
      // 一次清空：runtime 草稿、流句柄、运行/停止标记（registry.drop）
      chatRuntimes.drop(conversationId);

      // 乐观更新：先摘掉，失败时连列表顺序一起回滚（Sidebar 的排序依赖顺序）
      set({ sessions: snapshot.filter((item) => item.conversationId !== conversationId) });
      if (wasCurrent) {
        // 先清空当前会话，避免 loadConversation 的 persistCurrent 把已删除会话写回缓存
        activate('');
        const next = get().sessions[0];
        if (next) {
          void get().loadConversation(next.conversationId);
          // 地址栏必须跟着换：否则 URL 停在已删除的会话上，刷新即失败态。
          set({ pendingNavigation: chatPath(next.conversationId) });
        } else {
          activate('');
          set({ pendingNavigation: chatPath('') });
        }
      }
      try {
        await chatApi.deleteSession(conversationId);
        toast({ title: '会话已删除', variant: 'success' });
      } catch (error) {
        chatRuntimes.unmarkDeleted(conversationId);
        set({ sessions: snapshot });
        if (wasCurrent) {
          void get().loadConversation(conversationId);
          set({ pendingNavigation: chatPath(conversationId) });
        }
        toast({ title: '删除会话失败', description: errorMessage(error, '已恢复该会话，请稍后重试'), variant: 'error' });
      } finally {
        set({ runningConversationIds: runningIds() });
      }
    },

    renameSession: async (conversationId, title) => {
      const nextTitle = title.trim();
      if (!conversationId || !nextTitle) return;
      const previous = get().sessions.find((item) => item.conversationId === conversationId)?.title ?? '';
      const patchSession = (value: string) =>
        set((state) => ({
          sessions: state.sessions.map((item) =>
            item.conversationId === conversationId ? { ...item, title: value } : item
          )
        }));
      patchSession(nextTitle);
      try {
        await chatApi.renameSession(conversationId, nextTitle);
      } catch (error) {
        patchSession(previous);
        toast({ title: '重命名失败', description: errorMessage(error, '已恢复原名，请稍后重试'), variant: 'error' });
      }
    },

    pinSession: async (conversationId, pinned) => {
      if (!conversationId) return;
      const previous = Boolean(get().sessions.find((item) => item.conversationId === conversationId)?.isPinned);
      const patchSession = (value: boolean) =>
        set((state) => ({
          sessions: state.sessions.map((item) =>
            item.conversationId === conversationId ? { ...item, isPinned: value } : item
          )
        }));
      patchSession(pinned);
      try {
        await chatApi.pinSession(conversationId, pinned);
      } catch (error) {
        patchSession(previous);
        const title = pinned ? '置顶失败' : '取消置顶失败';
        toast({ title, description: errorMessage(error, '已恢复原状态，请稍后重试'), variant: 'error' });
      }
    },

    sendMessage: async (question) => {
      const text = question.trim();
      if (!text) return;
      const currentId = get().currentConversationId;
      if (currentId && isRunning(currentId)) {
        // 流式中提交：排队等本轮结束，绝不覆盖正在流的那条
        set({ pendingQuestion: text });
        return;
      }
      if (get().chatMode === CHAT_MODES.DOCUMENT && !get().selectedDocumentId) {
        toast({ title: '请先选择文档', description: '文档问答模式需要先指定一篇文档再提问', variant: 'error' });
        return;
      }
      const conversationId = await ensureConversationId();
      appendMessage(conversationId, createUserMessage(text));
      set({ pageError: '', pageErrorScope: '' });
      await runStream(text, conversationId);
    },

    clearPendingQuestion: () => set({ pendingQuestion: '' }),

    regenerate: async (assistantMessageId) => {
      const state = get();
      const target = state.messages.findIndex((item) => item.id === assistantMessageId);
      if (target < 0) return;
      const conversationId = await ensureConversationId();
      if (isRunning(conversationId)) return;
      let userIndex = -1;
      for (let index = target - 1; index >= 0; index -= 1) {
        if (state.messages[index].role === 'user') {
          userIndex = index;
          break;
        }
      }
      if (userIndex < 0) return;
      // 丢掉这条回答及其后所有内容，问题本身保留，然后用原问题重发
      const nextMessages = state.messages.slice(0, target);
      replaceMessages(conversationId, nextMessages);
      await runStream(state.messages[userIndex].content, conversationId);
    },

    retryLast: async () => {
      const last = [...get().messages].reverse().find((item) => item.role === 'assistant');
      if (last) await get().regenerate(last.id);
    },

    editAndResend: async (userMessageId, newText) => {
      const state = get();
      const text = newText.trim();
      const index = state.messages.findIndex((item) => item.id === userMessageId);
      if (index < 0 || !text) return;
      const conversationId = await ensureConversationId();
      if (isRunning(conversationId)) return;
      // 改问题等于重开这一轮：该消息之后的旧回答全部作废
      replaceMessages(conversationId, [...state.messages.slice(0, index), createUserMessage(text)]);
      await runStream(text, conversationId);
    },
    stopStreaming: async () => {
      const conversationId = get().currentConversationId;
      if (!conversationId || !isRunning(conversationId)) return;
      const handle = handleOf(conversationId);
      if (!handle) return;
      setStopping(conversationId, true);
      if (get().currentConversationId === conversationId) set({ isStopping: true });
      const markStopped = (text?: string) =>
        patchDraft(conversationId, (current) => ({
          ...current,
          status: 'STOPPED',
          statusText: text || current.statusText || '用户已停止生成'
        }));
      try {
        const result = await chatApi.stopSession(conversationId);
        markStopped(String(result?.message || ''));
      } catch (error) {
        setStopping(conversationId, false);
        if (get().currentConversationId === conversationId) set({ isStopping: false });
        toast({ title: '停止生成失败', description: errorMessage(error, '请稍后重试'), variant: 'error' });
        return;
      }
      handle.controller.abort();
    }
  };
});

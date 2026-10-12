/**
 * 对话模式的唯一来源：常量、顺序、中文名、输入框占位符、后台筛选项。
 *
 * 之前同一组模式在 5 处各写一份文案（`Sidebar` 的"自动知识库" vs `ChatInput` 的"自动选文档"
 * vs 后台筛选的"自动文档"），用户在同一产品里看到三个名字。这里收成一份，
 * 组件只决定"在哪显示"，不再决定"叫什么"。
 */

export const CHAT_MODES = {
  DOCUMENT: 'DOCUMENT',
  AUTO_DOCUMENT: 'AUTO_DOCUMENT',
  OPEN_CHAT: 'OPEN_CHAT',
} as const;

export type ChatMode = (typeof CHAT_MODES)[keyof typeof CHAT_MODES];

/** 展示顺序：从"范围最窄"到"最宽"，和用户的心智一致 */
export const CHAT_MODE_ORDER: ChatMode[] = [
  CHAT_MODES.DOCUMENT,
  CHAT_MODES.AUTO_DOCUMENT,
  CHAT_MODES.OPEN_CHAT,
];

/**
 * 中文名以「侧栏里用户最常看到的那一套」为准，并与后端 ExecutionMode.OPEN_CHAT 的
 * "开放对话"（app/executors/_labels.py:12）对齐；后台筛选曾把它叫"自动文档/自由对话"，
 * 同一产品里三个名字是纯粹的理解成本。
 */
export const CHAT_MODE_LABEL: Record<ChatMode, string> = {
  DOCUMENT: '文档问答',
  AUTO_DOCUMENT: '自动知识库',
  OPEN_CHAT: '开放对话',
};

export const CHAT_MODE_PLACEHOLDER: Record<ChatMode, string> = {
  DOCUMENT: '就这篇文档提问，回答会附上原文出处',
  AUTO_DOCUMENT: '问点什么，我会先检索知识库再回答',
  OPEN_CHAT: '直接对话，不检索知识库',
};

/** 后台筛选用的下拉项：'ALL' 由后端约定，不在 ChatMode 里 */
export const CHAT_MODE_FILTER_OPTIONS = [
  { value: 'ALL', label: '全部模式' },
  ...CHAT_MODE_ORDER.map((mode) => ({ value: mode, label: CHAT_MODE_LABEL[mode] })),
];

/** 后端返回的模式值可能是小写或缺省，统一收口成派生的展示名 */
export function chatModeLabel(value: string | null | undefined): string {
  const key = String(value ?? '').toUpperCase();
  return (CHAT_MODE_LABEL as Record<string, string>)[key] || value || '未知模式';
}

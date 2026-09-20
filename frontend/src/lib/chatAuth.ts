/** 聊天端身份存储（与后台 admin token 分开，避免两种 token 互相覆盖） */

export const CHAT_TOKEN_KEY = 'pipeline-rag-chat-token';
export const CHAT_IDENTITY_KEY = 'pipeline-rag-chat-identity';

export interface ChatIdentity {
  tenantId: string;
  userId: string;
  username: string;
  displayName: string;
  role: string;
}

export interface ChatAuthPayload extends ChatIdentity {
  token: string;
  tokenType?: string;
  tokenExpireMinutes?: number;
}

export function getChatToken(): string {
  if (typeof window === 'undefined' || !window.localStorage) return '';
  return window.localStorage.getItem(CHAT_TOKEN_KEY) || '';
}

export function getChatIdentity(): ChatIdentity | null {
  if (typeof window === 'undefined' || !window.localStorage) return null;
  const raw = window.localStorage.getItem(CHAT_IDENTITY_KEY);
  if (!raw) return null;
  try {
    return JSON.parse(raw) as ChatIdentity;
  } catch {
    return null;
  }
}

export function saveChatAuth(payload: ChatAuthPayload): void {
  window.localStorage.setItem(CHAT_TOKEN_KEY, payload.token);
  const identity: ChatIdentity = {
    tenantId: payload.tenantId,
    userId: payload.userId,
    username: payload.username,
    displayName: payload.displayName,
    role: payload.role,
  };
  window.localStorage.setItem(CHAT_IDENTITY_KEY, JSON.stringify(identity));
}

export function clearChatAuth(): void {
  window.localStorage.removeItem(CHAT_TOKEN_KEY);
  window.localStorage.removeItem(CHAT_IDENTITY_KEY);
}

export function isChatAuthenticated(): boolean {
  return !!getChatToken();
}

export function isChatAuthRequired(): boolean {
  return import.meta.env.VITE_REQUIRE_CHAT_AUTH === 'true';
}

/** 聊天端身份存储（与后台 admin token 分开，避免两种 token 互相覆盖） */

export const CHAT_TOKEN_KEY = 'pipeline-rag-chat-token';
export const CHAT_IDENTITY_KEY = 'pipeline-rag-chat-identity';
const CHAT_TOKEN_EXPIRES_KEY = 'pipeline-rag-chat-token-expires';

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
  // 令牌只给了有效期（分钟），之前被直接丢掉：过期后接口才开始 401，
  // 用户表现为"用着用着突然被踢回登录页"，而不是登录时就知道会过期。
  window.localStorage.setItem(CHAT_TOKEN_KEY, payload.token);
  if (payload.tokenExpireMinutes) {
    const expiresAt = Date.now() + Number(payload.tokenExpireMinutes) * 60_000;
    window.localStorage.setItem(CHAT_TOKEN_EXPIRES_KEY, String(expiresAt));
  } else {
    window.localStorage.removeItem(CHAT_TOKEN_EXPIRES_KEY);
  }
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
  window.localStorage.removeItem(CHAT_TOKEN_EXPIRES_KEY);
  window.localStorage.removeItem(CHAT_IDENTITY_KEY);
}

/** 过期的本地令牌视为未登录：否则路由守卫会放行，进去之后每个接口都 401 再弹回登录页 */
export function isChatAuthenticated(): boolean {
  if (!getChatToken()) return false;
  const expiresAt = Number(window.localStorage.getItem(CHAT_TOKEN_EXPIRES_KEY) || 0);
  return !expiresAt || Date.now() < expiresAt;
}

export function isChatAuthRequired(): boolean {
  return import.meta.env.VITE_REQUIRE_CHAT_AUTH === 'true';
}

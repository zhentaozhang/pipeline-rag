import { requestApiEnvelope } from '../http/client';
import type { ChatAuthPayload } from '../chatAuth';

export interface ChatLoginPayload {
  tenantCode: string;
  username: string;
  password: string;
}

export const chatAuthApi = {
  login(payload: ChatLoginPayload): Promise<ChatAuthPayload> {
    return requestApiEnvelope<ChatAuthPayload>('/api/auth/login', {
      method: 'POST',
      body: { ...payload },
    });
  },
  me(): Promise<{
    tenantId: string;
    userId: string;
    displayName: string;
    role: string;
    authenticated: boolean;
  }> {
    return requestApiEnvelope('/api/auth/me', { method: 'GET' });
  },
};

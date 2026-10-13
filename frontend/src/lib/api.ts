/**
 * 前端 API 层 barrel：实现已按职责拆到 ./http 与 ./api 下各模块。
 * 本文件只做 re-export，保证原有 import 路径（'../lib/api' / '../../lib/api'）不变。
 */

import { documentApi } from './api/manage/documents';
import { knowledgeApi } from './api/manage/knowledge';
import { observabilityApi } from './api/manage/observability';

export { chatApi, createConversationId } from './api/chat';

export { adminAuthApi } from './api/admin-auth';

export { chatAuthApi } from './api/chat-auth';

/**
 * 管理端接口集合：三组 spread 合并。
 *
 * 这里原本 re-export './api/manage'，但 manage.ts 与 manage/ 目录同名 ——
 * './manage' 永远解析到文件，目录只能显式写 './manage/documents' 才够得着。
 * 合并进 barrel 后同名冲突消失，方法签名与拆分前一致。
 */
export const manageApi = {
  ...observabilityApi,
  ...documentApi,
  ...knowledgeApi,
};

export { APIError } from './http/client';

export type { SessionPageResult } from './http/client';

export type { StreamHandlers } from './http/stream';

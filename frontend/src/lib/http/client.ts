import { getAdminToken, clearAdminAuth } from '../adminAuth';
import { clearChatAuth, getChatToken, isChatAuthRequired } from '../chatAuth';
import type { SessionPageResponse } from '../../types/api';

/** 前端会话列表分页结果（listSessionsPage 映射后的 shape，字段为字符串形态） */
export interface SessionPageResult {
  pageNo: string;
  pageSize: string;
  totalSize: string;
  totalPages: string;
  sessions: SessionPageResponse['sessions'];
}

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || '';
const REQUEST_TIMEOUT = 30000;

/**
 * 上传超时。和普通请求分开设，因为两者差了两个数量级：
 * 后端单文件上限 200MB（app/manage/service/document_service.py:78），nginx 也放到 200m。
 * 用同一个 30s 超时意味着：1Mbps 上行传 50MB 需要 400 秒，会先被前端自己 abort，
 * 用户看到"请求失败"而不是"文件太大"。这里给足 10 分钟。
 */
export const UPLOAD_TIMEOUT = 600000;

export class APIError extends Error {
  status?: number;
  cause?: unknown;

  constructor(message: string, status?: number, cause?: unknown) {
    super(message);
    this.name = 'APIError';
    this.status = status;
    this.cause = cause;
  }
}

export function buildApiUrl(path: string): string {
  return API_BASE_URL ? new URL(path, API_BASE_URL).toString() : path;
}

export type ApiRequestBody = Record<string, unknown> | unknown[] | string | null | undefined;

export interface ApiRequestOptions extends Omit<RequestInit, 'body'> {
  body?: ApiRequestBody;
}

function getVisitorId(): string {
  if (typeof window === 'undefined' || !window.localStorage) {
    return '';
  }
  let vid = localStorage.getItem('pipeline_visitor_id');
  if (!vid) {
    vid = typeof crypto !== 'undefined' && crypto.randomUUID
      ? crypto.randomUUID()
      : 'v_' + Math.random().toString(36).substring(2, 15) + Date.now().toString(36);
    localStorage.setItem('pipeline_visitor_id', vid);
  }
  return vid;
}

function isChatPath(path: string): boolean {
  return path.startsWith('/api/chat') || path.startsWith('/api/auth');
}

export function buildAuthHeaders(
  headers: Record<string, string> = {},
  path = ''
): Record<string, string> {
  const visitorId = getVisitorId();
  const baseHeaders: Record<string, string> = { ...headers };
  if (visitorId && !baseHeaders['X-Visitor-Id']) {
    baseHeaders['X-Visitor-Id'] = visitorId;
  }
  // 聊天端与后台使用不同 token，避免把 admin token 发给聊天接口
  const token = isChatPath(path) ? getChatToken() : getAdminToken();
  if (!token) {
    return baseHeaders;
  }
  return {
    Authorization: `Bearer ${token}`,
    ...baseHeaders
  };
}

function handleUnauthorized(response: Response, path = '') {
  if (response.status !== 401) {
    return;
  }
  if (isChatPath(path)) {
    clearChatAuth();
    if (isChatAuthRequired() && window.location.pathname !== '/login') {
      window.location.href = `/login?redirect=${encodeURIComponent(window.location.pathname)}`;
    }
    return;
  }
  clearAdminAuth();
  if (window.location.pathname.startsWith('/admin') && window.location.pathname !== '/admin/login') {
    window.location.href = '/admin/login';
  }
}

export function stringifyManageValue<T>(value: T): T {
  return stringifyValue(value as unknown) as T;
}

export function stringifyValue(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map((item) => stringifyValue(item));
  }

  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>).map(([key, item]) => [
        key,
        stringifyValue(item),
      ])
    );
  }

  if (typeof value === 'number' || typeof value === 'bigint') {
    return String(value);
  }

  return value;
}

export async function parseJsonResponse(response: Response): Promise<unknown> {
  const rawText = await response.text();
  if (!rawText) {
    return null;
  }

  try {
    return JSON.parse(rawText) as unknown;
  } catch (error) {
    throw new APIError(`无法解析后端响应: ${rawText}`, response.status, error);
  }
}

export async function readResponseMessage(response: Response): Promise<string> {
  const rawText = await response.text();
  if (!rawText) {
    return `请求失败，状态码 ${response.status}`;
  }

  try {
    const payload = JSON.parse(rawText) as { message?: string; error?: string };
    return payload.message || payload.error || rawText;
  } catch {
    return rawText;
  }
}

type CoreOptions = Omit<RequestInit, 'body' | 'headers'> & {
  body?: ApiRequestBody;
  headers?: HeadersInit | Record<string, string>;
  /** 超时毫秒数，默认 REQUEST_TIMEOUT */
  timeoutMs?: number;
  /** true：不设 Content-Type（GET 与 multipart 用） */
  rawBody?: boolean;
};

/**
 * 三个请求入口的公共骨架：超时、鉴权头、401 跳登录、错误信息解析。
 *
 * 之前 requestJson / requestApiEnvelope / requestMultipartApiEnvelope 各自抄了
 * 一遍这段逻辑，三份的差异只有「body 怎么序列化」和「要不要解信封」。
 * 抄写的代价是改一处（比如新增一个 401 分支）必然漏掉另外两处 —— 历史上
 * handleUnauthorized 就先只在其中两个里出现过。
 */
async function requestCore(path: string, options: CoreOptions = {}): Promise<Response> {
  const { timeoutMs = REQUEST_TIMEOUT, rawBody = false, ...init } = options;
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), timeoutMs);

  // 外部 signal（组件卸载）与超时共用一个 controller。
  // 监听器必须在 finally 里摘掉：{ once: true } 只在真的 abort 时自动移除，
  // 正常完成的请求会把闭包一直挂在那个 AbortSignal 上（页面级 signal 尤其明显）。
  const externalSignal = init.signal;
  let forwardAbort: (() => void) | null = null;
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else {
      forwardAbort = () => controller.abort();
      externalSignal.addEventListener('abort', forwardAbort, { once: true });
    }
  }

  try {
    const body =
      init.body === undefined || init.body === null
        ? undefined
        : typeof init.body === 'string'
          ? init.body
          : JSON.stringify(init.body);

    // body/headers 单独处理（要序列化、要合并鉴权头），其余 RequestInit 字段原样透传
    const restInit: Omit<RequestInit, 'body' | 'headers'> = init;
    const requestInit: RequestInit = {
      ...restInit,
      method: init.method || 'GET',
      headers: {
        ...(rawBody ? {} : { 'Content-Type': 'application/json' }),
        ...buildAuthHeaders(
          (init.headers as Record<string, string> | undefined) || {},
          path
        )
      },
      signal: controller.signal
    };
    if (body !== undefined) requestInit.body = body;

    const response = await fetch(buildApiUrl(path), requestInit);

    if (!response.ok) {
      handleUnauthorized(response, path);
      throw new APIError(await readResponseMessage(response), response.status);
    }
    return response;
  } finally {
    clearTimeout(timeoutId);
    if (externalSignal && forwardAbort) externalSignal.removeEventListener('abort', forwardAbort);
  }
}

export async function requestJson<T = unknown>(
  path: string,
  options: ApiRequestOptions = {}
): Promise<T> {
  const response = await requestCore(path, options);
  if (response.status === 204) {
    return null as unknown as T;
  }
  return parseJsonResponse(response) as Promise<T>;
}

export function unwrapApiResponse<T>(payload: unknown, fallbackMessage = '请求失败'): T {
  const envelope = payload as { code?: unknown; message?: unknown; data?: unknown } | null;
  const code = String(envelope?.code ?? '');
  if (code !== '0') {
    throw new APIError(
      String(envelope?.message || fallbackMessage),
      Number(envelope?.code || 500),
      payload
    );
  }
  return (envelope?.data ?? null) as unknown as T;
}

export async function requestApiEnvelope<T = unknown>(
  path: string,
  options: ApiRequestOptions = {}
): Promise<T> {
  const response = await requestCore(path, { ...options, method: options.method || 'POST' });
  const payload = await parseJsonResponse(response);
  return unwrapApiResponse(payload) as T;
}

export interface UploadOptions {
  /** 上传进度回调，参数为 0–1 的比例（总大小未知时不回调）。 */
  onProgress?: (ratio: number) => void;
  /** 取消信号（组件卸载或用户点取消）。 */
  signal?: AbortSignal;
  /** 超时毫秒数，默认 UPLOAD_TIMEOUT。 */
  timeoutMs?: number;
  method?: string;
}

/**
 * multipart 上传。**必须用 XMLHttpRequest**：fetch 没有上传进度事件，
 * 而 200MB 的上传期间只转圈不给百分比，用户会以为卡死。
 *
 * 与其余请求的差异：
 * - 超时用 UPLOAD_TIMEOUT（10 分钟）而不是 30 秒；
 * - 401 处理、错误信息解析、信封解包与其他入口保持一致（复用同一批函数）。
 */
export function requestMultipartApiEnvelope<T = unknown>(
  path: string,
  formData: FormData,
  options: UploadOptions = {}
): Promise<T> {
  const { onProgress, signal, timeoutMs = UPLOAD_TIMEOUT, method = 'POST' } = options;

  return new Promise<T>((resolve, reject) => {
    const url = buildApiUrl(path);
    const xhr = new XMLHttpRequest();
    let settled = false;

    const finish = (fn: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal?.removeEventListener('abort', onAbort);
      fn();
    };

    const onAbort = () => {
      xhr.abort();
      finish(() => reject(new APIError('请求已取消', 0)));
    };

    const timer = setTimeout(() => {
      xhr.abort();
      finish(() =>
        reject(
          new APIError(
            `上传超时（${Math.round(timeoutMs / 1000)} 秒），请检查网络后重试`,
            0
          )
        )
      );
    }, timeoutMs);

    xhr.open(method, url, true);
    Object.entries(buildAuthHeaders({}, path)).forEach(([key, value]) => {
      xhr.setRequestHeader(key, value);
    });
    xhr.responseType = 'text';

    if (onProgress) {
      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable && event.total > 0) {
          onProgress(Math.min(1, event.loaded / event.total));
        }
      };
    }

    xhr.onload = () => {
      const status = xhr.status;
      const rawText = xhr.responseText || '';
      const pseudoResponse = {
        ok: status >= 200 && status < 300,
        status,
        text: async () => rawText,
        json: async () => JSON.parse(rawText),
      } as unknown as Response;

      if (status < 200 || status >= 300) {
        handleUnauthorized(pseudoResponse, path);
        finish(() =>
          reject(new APIError(rawText || `上传失败（HTTP ${status}）`, status))
        );
        return;
      }

      // 与 fetch 路径共用解析：先按 JSON 解，非 JSON 交给 readResponseMessage 兜底
      let payload: unknown;
      try {
        payload = JSON.parse(rawText);
      } catch (error) {
        finish(() => reject(new APIError(`无法解析后端响应: ${rawText.slice(0, 200)}`, status, error)));
        return;
      }
      // 先解包再 settle：unwrapApiResponse 抛错时必须走 reject。
      // 不能写成 finish(() => resolve(unwrap(...))) —— finish 会先置 settled，
      // 抛错后 catch 里的 finish 变成空操作，promise 永远不 settle（测试里表现为超时）。
      let data: T;
      try {
        data = unwrapApiResponse(payload) as T;
      } catch (error) {
        finish(() => reject(error as Error));
        return;
      }
      finish(() => resolve(data));
    };

    xhr.onerror = () => finish(() => reject(new APIError('网络错误，上传未完成', 0)));
    xhr.ontimeout = () => finish(() => reject(new APIError('上传超时', 0)));

    if (signal) {
      if (signal.aborted) {
        onAbort();
        return;
      }
      signal.addEventListener('abort', onAbort);
    }

    xhr.send(formData);
  });
}

export function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function normalizePageString(value: unknown, fallbackValue: string): string {
  const normalized = String(value ?? fallbackValue).trim();
  return normalized || String(fallbackValue);
}

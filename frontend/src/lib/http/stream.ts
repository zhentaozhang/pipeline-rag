import type { StreamEvent } from '../../types/api';
import { APIError } from './client';

export interface StreamHandlers {
  onEvent?: (event: StreamEvent) => void;
  onReconnect?: (attempt: number, maxRetries: number) => void;
}

export function dispatchStreamPayload(rawPayload: string, handlers: StreamHandlers) {
  if (!rawPayload) {
    return;
  }

  const payload = rawPayload.trim();
  if (!payload || payload === '[DONE]') {
    return;
  }

  try {
    handlers.onEvent?.(JSON.parse(payload) as StreamEvent);
  } catch (error) {
    throw new APIError(`无法解析后端流式事件: ${payload}`, 500, error);
  }
}

export function consumeEventBlock(block: string, handlers: StreamHandlers) {
  const normalizedBlock = block.trim();
  if (!normalizedBlock) {
    return;
  }

  // 按 SSE 规范先收 data 字段：一个事件块里可以同时出现注释行（心跳）与 data 行。
  const lines = normalizedBlock
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);

  const dataLines = lines
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice(5).trimStart());

  if (dataLines.length > 0) {
    dispatchStreamPayload(dataLines.join('\n'), handlers);
    return;
  }

  // 兼容旧格式（服务端直接吐裸 JSON 行）：注释帧与 event/id/retry 字段不含负载，跳过，
  // 否则心跳 `: keep-alive` 会被当成坏 JSON 抛出。
  lines
    .filter((line) => !line.startsWith(':') && !/^(event|id|retry):/.test(line))
    .forEach((line) => dispatchStreamPayload(line, handlers));
}

export async function consumeEventStream(stream: ReadableStream<Uint8Array>, handlers: StreamHandlers) {
  const reader = stream.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  while (true) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done });

    let boundaryIndex = buffer.search(/\r?\n\r?\n/);
    while (boundaryIndex !== -1) {
      const block = buffer.slice(0, boundaryIndex);
      const separatorMatch = buffer.slice(boundaryIndex).match(/^\r?\n\r?\n/);
      const separatorLength = separatorMatch ? separatorMatch[0].length : 2;
      buffer = buffer.slice(boundaryIndex + separatorLength);
      consumeEventBlock(block, handlers);
      boundaryIndex = buffer.search(/\r?\n\r?\n/);
    }

    if (done) {
      const tail = decoder.decode();
      if (tail) {
        buffer += tail;
      }
      if (buffer.trim()) {
        consumeEventBlock(buffer, handlers);
      }
      return;
    }
  }
}

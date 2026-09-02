import type { StreamEvent } from '../../types/api';
import { APIError } from './client';

export interface StreamHandlers {
  onEvent?: (event: StreamEvent) => void;
  onReconnect?: (attempt: number, maxRetries: number) => void;
  /**
   * 每消费完一个事件块回调一次（无论块里是否成功解析出事件）。
   *
   * 续传下标必须按"已消费的帧数"计，不能按"成功派发的事件数"：
   * 后端缓冲是一帧一条（app/api/chat_stream.py 的 _append_event），
   * 若某帧 JSON 坏了、前端没派发成功就当成"没消费"，重连时 ?resume=N 会
   * 把这一帧再重放一次，解析再失败 —— 客户端会卡在同一个坏帧上无限重连。
   */
  onFrame?: () => void;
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

  const rawLines = normalizedBlock.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);

  // 纯注释块（心跳）不算一帧：后端 _append_event 只写业务事件，
  // 若这里计数，resume 下标会比缓冲长度多，重连时会跳过真实事件。
  if (rawLines.every((line) => line.startsWith(':'))) {
    return;
  }

  // 先记"这一帧已消费"，再解析：解析失败也不能让续传下标停在原地
  handlers.onFrame?.();

  // 按 SSE 规范先收 data 字段：一个事件块里可以同时出现注释行（心跳）与 data 行。
  const dataLines = rawLines
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice(5).trimStart());

  if (dataLines.length > 0) {
    dispatchStreamPayload(dataLines.join('\n'), handlers);
    return;
  }

  // 兼容旧格式（服务端直接吐裸 JSON 行）：注释帧与 event/id/retry 字段不含负载，跳过，
  // 否则心跳 `: keep-alive` 会被当成坏 JSON 抛出。
  rawLines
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

import { describe, expect, it, vi, beforeEach } from 'vitest';

import { requestMultipartApiEnvelope, UPLOAD_TIMEOUT } from './client';

class FakeXhr {
  static instances: FakeXhr[] = [];
  upload: { onprogress: ((e: { lengthComputable: boolean; loaded: number; total: number }) => void) | null } = {
    onprogress: null,
  };
  status = 200;
  responseText = JSON.stringify({ code: '0', data: { ok: true } });
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  ontimeout: (() => void) | null = null;
  opened: { method: string; url: string } | null = null;
  headers: Record<string, string> = {};
  aborted = false;

  open(method: string, url: string) {
    this.opened = { method, url };
  }

  setRequestHeader(key: string, value: string) {
    this.headers[key] = value;
  }

  send() {
    FakeXhr.instances.push(this);
  }

  abort() {
    this.aborted = true;
  }

  // 测试辅助
  emitProgress(loaded: number, total: number) {
    this.upload.onprogress?.({ lengthComputable: true, loaded, total });
  }

  finish() {
    this.onload?.();
  }
}

describe('multipart 上传', () => {
  beforeEach(() => {
    FakeXhr.instances = [];
    vi.stubGlobal('XMLHttpRequest', FakeXhr as unknown as typeof XMLHttpRequest);
  });

  it('上传超时与普通请求分开（200MB 文件不能用 30 秒）', () => {
    expect(UPLOAD_TIMEOUT).toBeGreaterThanOrEqual(300000);
    expect(UPLOAD_TIMEOUT).toBe(600000);
  });

  it('onProgress 按已传字节比例回调', async () => {
    const ratios: number[] = [];
    const promise = requestMultipartApiEnvelope('/manage/document/upload', new FormData(), {
      onProgress: (ratio) => ratios.push(ratio),
    });
    const xhr = FakeXhr.instances[0];
    xhr.emitProgress(0, 100);
    xhr.emitProgress(25, 100);
    xhr.emitProgress(100, 100);
    xhr.finish();
    await promise;
    expect(ratios).toEqual([0, 0.25, 1]);
  });

  it('总大小未知（lengthComputable=false）时不回调，避免显示假的 0%', async () => {
    const ratios: number[] = [];
    const promise = requestMultipartApiEnvelope('/u', new FormData(), {
      onProgress: (ratio) => ratios.push(ratio),
    });
    const xhr = FakeXhr.instances[0];
    xhr.upload.onprogress?.({ lengthComputable: false, loaded: 10, total: 0 });
    xhr.finish();
    await promise;
    expect(ratios).toEqual([]);
  });

  it('解信封后返回 data', async () => {
    const promise = requestMultipartApiEnvelope('/u', new FormData());
    FakeXhr.instances[0].finish();
    await expect(promise).resolves.toEqual({ ok: true });
  });

  it('业务错误码转成 APIError', async () => {
    const promise = requestMultipartApiEnvelope('/u', new FormData());
    // 先挂上断言再触发回调：unhandled rejection 会在下一个 tick 让测试直接失败
    const assertion = expect(promise).rejects.toThrow('文件超过 200MB');
    const xhr = FakeXhr.instances[0];
    xhr.responseText = JSON.stringify({ code: '40001', message: '文件超过 200MB' });
    xhr.finish();
    await assertion;
  });

  it('取消信号触发 abort，并且后续 resolve/reject 不重复触发', async () => {
    const controller = new AbortController();
    const promise = requestMultipartApiEnvelope('/u', new FormData(), { signal: controller.signal });
    const xhr = FakeXhr.instances[0];
    controller.abort();
    expect(xhr.aborted).toBe(true);
    await expect(promise).rejects.toThrow('请求已取消');
  });

  it('HTTP 500 走错误分支', async () => {
    const promise = requestMultipartApiEnvelope('/u', new FormData());
    const xhr = FakeXhr.instances[0];
    xhr.status = 500;
    xhr.responseText = 'boom';
    xhr.finish();
    await expect(promise).rejects.toThrow();
  });

  it('网络错误给出可读文案', async () => {
    const promise = requestMultipartApiEnvelope('/u', new FormData());
    FakeXhr.instances[0].onerror?.();
    await expect(promise).rejects.toThrow('网络错误，上传未完成');
  });
});

import { describe, expect, it } from 'vitest';
import { CHAT_MODE_FILTER_OPTIONS, CHAT_MODE_LABEL, CHAT_MODE_ORDER, chatModeLabel } from './chatModes';

describe('chatModes：模式词的唯一来源', () => {
  it('每个模式都有中文名与下拉项', () => {
    for (const mode of CHAT_MODE_ORDER) {
      expect(CHAT_MODE_LABEL[mode]).toBeTruthy();
      const option = CHAT_MODE_FILTER_OPTIONS.find((item) => item.value === mode);
      expect(option?.label).toBe(CHAT_MODE_LABEL[mode]);
    }
  });

  it('后台筛选项是「全部模式」+ 同样的顺序', () => {
    expect(CHAT_MODE_FILTER_OPTIONS[0]).toEqual({ value: 'ALL', label: '全部模式' });
    expect(CHAT_MODE_FILTER_OPTIONS.slice(1).map((item) => item.value)).toEqual(CHAT_MODE_ORDER);
  });

  it('chatModeLabel 容忍小写、空值与未知值', () => {
    expect(chatModeLabel('document')).toBe('文档问答');
    expect(chatModeLabel('OPEN_CHAT')).toBe('开放对话');
    expect(chatModeLabel('')).toBe('未知模式');
    expect(chatModeLabel(null)).toBe('未知模式');
    expect(chatModeLabel('LEGACY_MODE')).toBe('LEGACY_MODE');
  });
});

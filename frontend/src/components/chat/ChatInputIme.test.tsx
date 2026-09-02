import { describe, expect, it, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

/** 与 ChatInput.test.tsx 同一套 store mock：ChatInput 用 useChatStore(useShallow(sel)) */
const storeMock = vi.hoisted(() => ({
  state: {
    messages: [] as { id: string; content: string }[],
    chatMode: 'AUTO_DOCUMENT',
    isStreaming: false,
    isStopping: false,
    documentOptions: [] as { documentId: string; documentName: string }[],
    selectedDocumentId: '',
    pendingQuestion: '',
    sendMessage: vi.fn(),
    stopStreaming: vi.fn(),
    setChatMode: vi.fn(),
    setSelectedDocumentId: vi.fn(),
    refreshDocumentOptions: vi.fn(),
    startNewConversation: vi.fn(),
    clearPendingQuestion: vi.fn(),
  },
}))

vi.mock('zustand/react/shallow', () => ({
  useShallow: (fn: unknown) => fn,
}))

vi.mock('../../store/chatStore', () => ({
  CHAT_MODES: {
    DOCUMENT: 'DOCUMENT',
    AUTO_DOCUMENT: 'AUTO_DOCUMENT',
    OPEN_CHAT: 'OPEN_CHAT',
  },
  useChatStore: (selector?: (state: unknown) => unknown) =>
    selector ? selector(storeMock.state) : storeMock.state,
}))

import { ChatInput } from './ChatInput'

const input = () => screen.getByLabelText('输入你的问题') as HTMLTextAreaElement

/** 构造一个带 isComposing 的 keydown（真实浏览器在组词时会置 true） */
function composingKeyDown(options: { key?: string; keyCode?: number } = {}) {
  const event = new KeyboardEvent('keydown', {
    key: options.key ?? 'Enter',
    bubbles: true,
    cancelable: true,
  })
  Object.defineProperty(event, 'isComposing', { value: true })
  if (options.keyCode !== undefined) {
    Object.defineProperty(event, 'keyCode', { value: options.keyCode })
  }
  return event
}

describe('输入法（IME）组词与发送', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    storeMock.state.pendingQuestion = ''
    storeMock.state.isStreaming = false
    storeMock.state.sendMessage.mockResolvedValue(undefined)
  })

  it('组词中按 Enter 不发送（确认候选词不是提交）', () => {
    render(<ChatInput />)
    fireEvent.change(input(), { target: { value: 'nihao' } })
    input().dispatchEvent(composingKeyDown())
    expect(storeMock.state.sendMessage).not.toHaveBeenCalled()
  })

  it('keyCode 229（旧浏览器组词时不置 isComposing）同样不发送', () => {
    render(<ChatInput />)
    fireEvent.change(input(), { target: { value: 'nihao' } })
    const event = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true })
    Object.defineProperty(event, 'isComposing', { value: false })
    Object.defineProperty(event, 'keyCode', { value: 229 })
    input().dispatchEvent(event)
    expect(storeMock.state.sendMessage).not.toHaveBeenCalled()
  })

  it('组词结束后按 Enter 正常发送', () => {
    render(<ChatInput />)
    fireEvent.change(input(), { target: { value: '你好' } })
    fireEvent.keyDown(input(), { key: 'Enter' })
    expect(storeMock.state.sendMessage).toHaveBeenCalledWith('你好')
  })
})

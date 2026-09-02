import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { ChatInput } from './ChatInput'

// ChatInput 用 useChatStore(useShallow(selector)) 订阅，mock 两层：
//   useShallow -> 原样返回 selector；useChatStore -> 真的把 selector 跑一遍。
const storeMock = vi.hoisted(() => ({
  state: {
    messages: [] as { id: string; content: string }[],
    chatMode: 'AUTO_DOCUMENT',
    isStreaming: false,
    isStopping: false,
    documentOptions: [
      { documentId: 'doc-1', documentName: '部署手册' },
      { documentId: 'doc-2', documentName: '安全规范' },
    ],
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

beforeEach(() => {
  vi.clearAllMocks()
  storeMock.state.messages = []
  storeMock.state.chatMode = 'AUTO_DOCUMENT'
  storeMock.state.isStreaming = false
  storeMock.state.isStopping = false
  storeMock.state.selectedDocumentId = ''
  storeMock.state.pendingQuestion = ''
  storeMock.state.sendMessage.mockResolvedValue(undefined)
  storeMock.state.stopStreaming.mockResolvedValue(undefined)
  storeMock.state.refreshDocumentOptions.mockResolvedValue(undefined)
})

describe('ChatInput 核心交互', () => {
  it('输入后点击发送调 store.sendMessage 并清空输入框', () => {
    render(<ChatInput />)
    const input = screen.getByLabelText('输入你的问题')
    fireEvent.change(input, { target: { value: '如何部署？' } })
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }))

    expect(storeMock.state.sendMessage).toHaveBeenCalledWith('如何部署？')
    expect(input).toHaveValue('')
  })

  it('回车发送，shift+回车换行不发送', () => {
    render(<ChatInput />)
    const input = screen.getByLabelText('输入你的问题')
    fireEvent.change(input, { target: { value: '问题一' } })

    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true })
    expect(storeMock.state.sendMessage).not.toHaveBeenCalled()

    fireEvent.keyDown(input, { key: 'Enter', shiftKey: false })
    expect(storeMock.state.sendMessage).toHaveBeenCalledWith('问题一')
  })

  it('空输入不发送，发送按钮禁用', () => {
    render(<ChatInput />)
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }))
    expect(storeMock.state.sendMessage).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: '发送消息' })).toBeDisabled()
  })

  it('流式中显示停止按钮并调 stopStreaming', () => {
    storeMock.state.isStreaming = true
    render(<ChatInput />)

    const stop = screen.getByRole('button', { name: '停止生成' })
    expect(stop).toBeInTheDocument()
    fireEvent.click(stop)
    expect(storeMock.state.stopStreaming).toHaveBeenCalled()
  })

  it('流式中提交不会打断当前回答（store 负责排队）', () => {
    storeMock.state.isStreaming = true
    render(<ChatInput />)
    const input = screen.getByLabelText('输入你的问题')
    fireEvent.change(input, { target: { value: '排队的问题' } })
    fireEvent.click(screen.getByRole('button', { name: '发送消息' }))
    // 发送仍会走到 store，由 store 决定排队；组件本身不读 isStreaming 来拦截
    expect(storeMock.state.sendMessage).toHaveBeenCalledWith('排队的问题')
  })

  it('无对话时切换模式直接 setChatMode，不弹确认', () => {
    render(<ChatInput />)
    fireEvent.click(screen.getByRole('button', { name: '开放对话' }))
    expect(storeMock.state.setChatMode).toHaveBeenCalledWith('OPEN_CHAT')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('有对话时切换模式弹确认框，确认后新建对话再切模式', () => {
    storeMock.state.messages = [{ id: 'm1', content: '旧对话' }]
    render(<ChatInput />)
    fireEvent.click(screen.getByRole('button', { name: '文档问答' }))

    // 只弹框，不立即切模式
    expect(storeMock.state.setChatMode).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog', { name: '切换对话模式？' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '切换并新建对话' }))
    expect(storeMock.state.startNewConversation).toHaveBeenCalled()
    expect(storeMock.state.setChatMode).toHaveBeenCalledWith('DOCUMENT')
  })

  it('文档模式下选择文档；有对话时弹确认框', () => {
    storeMock.state.chatMode = 'DOCUMENT'
    storeMock.state.messages = [{ id: 'm1', content: '旧对话' }]
    render(<ChatInput />)

    const select = screen.getByLabelText('选择要提问的文档')
    fireEvent.change(select, { target: { value: 'doc-2' } })
    expect(storeMock.state.setSelectedDocumentId).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: '切换并新建对话' }))
    expect(storeMock.state.startNewConversation).toHaveBeenCalled()
    expect(storeMock.state.setSelectedDocumentId).toHaveBeenCalledWith('doc-2')
  })

  it('无对话时选择文档直接 setSelectedDocumentId', () => {
    storeMock.state.chatMode = 'DOCUMENT'
    render(<ChatInput />)
    const select = screen.getByLabelText('选择要提问的文档')
    fireEvent.change(select, { target: { value: 'doc-1' } })
    expect(storeMock.state.setSelectedDocumentId).toHaveBeenCalledWith('doc-1')
  })

  it('排队问题显示提示与取消按钮', () => {
    storeMock.state.pendingQuestion = '第二个问题'
    render(<ChatInput />)
    expect(screen.getByText(/已排队/)).toHaveTextContent('第二个问题')
    fireEvent.click(screen.getByRole('button', { name: '取消排队' }))
    expect(storeMock.state.clearPendingQuestion).toHaveBeenCalled()
  })
})

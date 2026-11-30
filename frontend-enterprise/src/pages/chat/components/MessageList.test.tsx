// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import type { ChatMessage } from '@/types';

import type { UseChatSession } from '../useChatSession';
import MessageList from './MessageList';

const answerWithCitation: ChatMessage = {
  id: 'msg-assistant-1',
  role: 'assistant',
  content: '身高和体重确实都有要求，部分设备设有体重限制，具体以现场公告为准。[1]',
  created_at: '2026-10-19T00:00:00Z',
  metadata: {
    knowledge_citations: [
      {
        id: 'cite-1',
        label: '[1]',
        title: '乐园手册：乘坐须知',
        document_id: 'doc-1',
        section_path: '第 3 页',
      },
    ],
  },
};

function chatStub(patch: Record<string, unknown> = {}) {
  return {
    displayedMessages: [answerWithCitation],
    turnTraceRef: { current: new Map() },
    uiConfig: { show_thinking_trace: true, show_skill_trace: true, show_tool_trace: true },
    currentStream: {},
    runningTurn: null,
    expandedTraceIds: [],
    collapsedTraceIds: [],
    isCurrentStreamingTrace: () => false,
    dismissedDraftMessageIds: [],
    createdScheduledTasks: {},
    activeConversationId: 'session-1',
    currentScheduledDraft: null,
    hasVisibleMessageScheduledDraft: false,
    confirmScheduledTask: vi.fn(),
    dismissScheduledTaskDraft: vi.fn(),
    chatMessagesRef: { current: null },
    handleChatMessagesScroll: vi.fn(),
    SHOW_DEBUG: false,
    lastTurn: null,
    hideKnowledgeCitations: false,
    setActiveCitation: vi.fn(),
    toggleTrace: vi.fn(),
    rateMessage: vi.fn(),
    removeQueuedTurn: vi.fn(),
    displayedTeam: undefined,
    displayedAgent: undefined,
    slashCommands: [],
    tenantId: 'tenant_demo',
    submitSlotForm: vi.fn(),
    ...patch,
  } as unknown as UseChatSession;
}

describe('MessageList 知识来源开关', () => {
  afterEach(cleanup);

  it('展示来源时保留正文编号与来源卡片', () => {
    render(<MessageList chat={chatStub()} />);

    expect(screen.getByText(/具体以现场公告为准。\[1\]/)).toBeTruthy();
    expect(screen.getByLabelText('知识引用')).toBeTruthy();
  });

  it('全局关掉来源后，正文编号也不再出现', () => {
    render(<MessageList chat={chatStub({ hideKnowledgeCitations: true })} />);

    expect(screen.getByText('身高和体重确实都有要求，部分设备设有体重限制，具体以现场公告为准。')).toBeTruthy();
    expect(screen.queryByText(/\[1\]/)).toBeNull();
    expect(screen.queryByLabelText('知识引用')).toBeNull();
  });
});

/**
 * 回归（用户原话「小队回复耗时感觉不准，3s 左右就有答案了，但是时间计时仍然在增加」）：
 * 已经定稿的答案气泡若只拿到本地新建、没有终态的 trace，`TurnDurationNote`
 * 会把它当「本轮仍在执行」每 250ms 跳表 —— 常见触发是刷新后 `/trace` 投影
 * 还没回来，或 turn id 别名让 finishTrace 落在另一个 trace 上。
 */
describe('MessageList 总耗时显示', () => {
  afterEach(cleanup);

  const traceFor = (patch: Record<string, unknown> = {}) => ({
    lines: [],
    startedAt: Date.now() - 8900,
    ...patch,
  });

  it('答案已定稿但 trace 没有终态时不显示总耗时，等服务端投影', () => {
    const turnTraceRef = { current: new Map([['msg-assistant-1', traceFor()]]) };
    render(<MessageList chat={chatStub({ turnTraceRef })} />);

    expect(screen.queryByText(/总耗时/)).toBeNull();
  });

  it('trace 带终态时显示权威总耗时并定格', () => {
    const turnTraceRef = {
      current: new Map([['msg-assistant-1', traceFor({ durationMs: 8900, completedAt: Date.now() })]]),
    };
    render(<MessageList chat={chatStub({ turnTraceRef })} />);

    expect(screen.getByText(/总耗时/).textContent).toContain('8.9s');
    expect(screen.getByTitle(/本轮总耗时/)).toBeTruthy();
  });

  it('服务端带回首 token 时拆成「首 token · 总耗时」两项', () => {
    const turnTraceRef = {
      current: new Map([[
        'msg-assistant-1',
        traceFor({ durationMs: 8900, firstTokenMs: 1200, completedAt: Date.now() }),
      ]]),
    };
    render(<MessageList chat={chatStub({ turnTraceRef })} />);

    const note = screen.getByText(/总耗时/);
    expect(note.textContent).toContain('首 token 1.2s');
    expect(note.textContent).toContain('总耗时 8.9s');
    expect(screen.getByTitle(/首 token 1.2s/)).toBeTruthy();
  });

  it('流式气泡本来就不挂反馈区，计时也不该出现（既有行为不变）', () => {
    const streaming = { ...answerWithCitation, isStreaming: true };
    const turnTraceRef = { current: new Map([['msg-assistant-1', traceFor()]]) };
    render(<MessageList chat={chatStub({ displayedMessages: [streaming], turnTraceRef })} />);

    expect(screen.queryByText(/总耗时/)).toBeNull();
  });
});

/**
 * 分组（对齐 tuffui ai-chat 的 thread 语义）：
 * 同一侧、5 分钟内的连续消息共享一个组头，只有组首出头像与「谁 + 几点」；
 * 跨天时插入居中的日期胶囊。这两条一旦坏掉，一次答复就会被拆成好几坨卡片。
 */
describe('MessageList 发言分组', () => {
  afterEach(cleanup);

  const agent = { id: 'agent-wang', name: '王小明', is_overall: false, metadata: {} };

  it('同一侧连续消息只出一份姓名组头', () => {
    const first: ChatMessage = {
      id: 'a1',
      role: 'assistant',
      content: '第一段回答',
      created_at: '2026-10-19T10:00:00Z',
    };
    const second: ChatMessage = {
      id: 'a2',
      role: 'assistant',
      content: '补充一段回答',
      created_at: '2026-10-19T10:01:00Z',
    };

    render(<MessageList chat={chatStub({ displayedMessages: [first, second], displayedAgent: agent })} />);

    expect(screen.getByText('第一段回答')).toBeTruthy();
    expect(screen.getByText('补充一段回答')).toBeTruthy();
    expect(screen.getAllByText('王小明')).toHaveLength(1);
  });

  it('跨天的消息之间插入日期分隔', () => {
    const now = new Date();
    const yesterday = new Date(now.getTime() - 86_400_000);
    const older: ChatMessage = {
      id: 'b1',
      role: 'assistant',
      content: '昨天说的话',
      created_at: yesterday.toISOString(),
    };
    const newer: ChatMessage = {
      id: 'b2',
      role: 'assistant',
      content: '今天说的话',
      created_at: now.toISOString(),
    };

    render(<MessageList chat={chatStub({ displayedMessages: [older, newer], displayedAgent: agent })} />);

    expect(screen.getByText('昨天')).toBeTruthy();
    expect(screen.getByText('今天')).toBeTruthy();
    // 换天必然换组：两份组头。
    expect(screen.getAllByText('王小明')).toHaveLength(2);
  });
});

/**
 * 回归（用户原话「调用明细在界面配置里关闭时，等待回复的过程中仍然显示调用过程
 * 明细；此时不应该显示，可以改为显示 分析中 / 检索中 / 回复中」）：
 *
 * 旧实现有个 `forceRunningTrace`：可见明细为空、但 trace 里还有 running 行时，
 * 把**原始行**塞回气泡，于是关掉明细的租户照样看到「调用工具 knowledge_search」。
 * 正确行为是只透出阶段，不透出步骤内容。
 */
describe('MessageList 调用明细关闭时的等待状态', () => {
  afterEach(cleanup);

  const uiConfigHidden = {
    show_thinking_trace: false,
    show_skill_trace: false,
    show_tool_trace: false,
  };

  const streamingMessage: ChatMessage = {
    id: 'stream-1',
    turnId: 'turn-1',
    role: 'assistant',
    content: '',
    created_at: '2026-10-19T00:00:00Z',
    isStreaming: true,
  };

  const runningTrace = (kind: 'tool' | 'thinking' | 'skill') => ({
    startedAt: Date.now() - 1_000,
    lines: [{
      id: 'line-1',
      kind,
      text: '调用工具 knowledge_search',
      detail: '命中文档 3 篇',
      state: 'running',
    }],
  });

  it('工具调用被隐藏时只显示「检索中」，不泄漏工具名', () => {
    const turnTraceRef = { current: new Map([['turn-1', runningTrace('tool')]]) };
    render(<MessageList chat={chatStub({
      uiConfig: uiConfigHidden,
      displayedMessages: [streamingMessage],
      turnTraceRef,
      isCurrentStreamingTrace: () => true,
    })} />);

    expect(screen.getByText('检索中')).toBeTruthy();
    expect(screen.queryByText(/knowledge_search/)).toBeNull();
    expect(screen.queryByText(/命中文档/)).toBeNull();
    expect(screen.queryByText('执行记录')).toBeNull();
  });

  it('思考阶段显示「分析中」，技能阶段显示「执行中」', () => {
    const thinkingRef = { current: new Map([['turn-1', runningTrace('thinking')]]) };
    const { unmount } = render(<MessageList chat={chatStub({
      uiConfig: uiConfigHidden,
      displayedMessages: [streamingMessage],
      turnTraceRef: thinkingRef,
      isCurrentStreamingTrace: () => true,
    })} />);
    expect(screen.getByText('分析中')).toBeTruthy();
    unmount();

    const skillRef = { current: new Map([['turn-1', runningTrace('skill')]]) };
    render(<MessageList chat={chatStub({
      uiConfig: uiConfigHidden,
      displayedMessages: [streamingMessage],
      turnTraceRef: skillRef,
      isCurrentStreamingTrace: () => true,
    })} />);
    expect(screen.getByText('执行中')).toBeTruthy();
  });

  it('明细开启时仍走执行记录卡，不额外叠赘状态行', () => {
    const turnTraceRef = { current: new Map([['turn-1', runningTrace('tool')]]) };
    // ExecutionRecord 内部用强约束的 useI18n，必须套 Provider。
    render(
      <I18nProvider>
        <MessageList chat={chatStub({
          displayedMessages: [streamingMessage],
          turnTraceRef,
          isCurrentStreamingTrace: () => true,
        })} />
      </I18nProvider>,
    );

    expect(screen.getByText('执行记录')).toBeTruthy();
    expect(screen.queryByText('检索中')).toBeNull();
  });
});

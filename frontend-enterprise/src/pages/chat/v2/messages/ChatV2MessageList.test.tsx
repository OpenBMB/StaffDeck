// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import type { ChatMessage } from '@/types';

import type { UseChatSession } from '../../useChatSession';
import ChatV2MessageList from './ChatV2MessageList';

const assistantBase: ChatMessage = {
  id: 'msg-assistant-1',
  role: 'assistant',
  content: '退改政策以订单页为准。[1]',
  created_at: '2026-10-19T02:00:00Z',
  metadata: {
    knowledge_citations: [
      {
        id: 'cite-1',
        label: '[1]',
        title: '退改规则',
        document_id: 'doc-1',
        section_path: '第 2 页',
      },
    ],
  },
};

const userMessage: ChatMessage = {
  id: 'msg-user-1',
  role: 'user',
  content: '帮我查一下退改政策',
  created_at: '2026-10-19T01:59:00Z',
};

function chatStub(patch: Record<string, unknown> = {}) {
  return {
    displayedMessages: [userMessage, assistantBase],
    turnTraceRef: { current: new Map() },
    uiConfig: { show_thinking_trace: true, show_skill_trace: true, show_tool_trace: true },
    currentStream: { turnId: null },
    runningTurn: null,
    expandedTraceIds: [] as string[],
    collapsedTraceIds: [] as string[],
    isCurrentStreamingTrace: () => false,
    toggleTrace: vi.fn(),
    dismissedDraftMessageIds: [] as string[],
    createdScheduledTasks: {},
    activeConversationId: 'session-1',
    currentScheduledDraft: null,
    hasVisibleMessageScheduledDraft: false,
    confirmScheduledTask: vi.fn(),
    dismissScheduledTaskDraft: vi.fn(),
    chatMessagesRef: { current: null },
    handleChatMessagesScroll: vi.fn(),
    lastTurn: null,
    hideKnowledgeCitations: false,
    setActiveCitation: vi.fn(),
    rateMessage: vi.fn(),
    removeQueuedTurn: vi.fn(),
    sendQuickText: vi.fn(),
    openHandoffInbox: vi.fn(),
    submitSlotForm: vi.fn(),
    displayedAgent: { id: 'agent-1', name: '陈默', metadata: { role_name: '客服专员' } },
    displayedProfile: { roleName: '客服专员' },
    currentSession: { id: 'session-1', team_id: null },
    authUser: { display_name: '胡鹏飞' },
    tenantId: 'tenant_demo',
    slashCommands: [],
    ...patch,
  } as unknown as UseChatSession;
}

/** 现有组件（SlotFormCard / ExecutionRecord）里有 `useI18n`，统一包一层 Provider。 */
function renderList(chat: UseChatSession) {
  return render(
    <I18nProvider>
      <ChatV2MessageList chat={chat} />
    </I18nProvider>,
  );
}

afterEach(cleanup);

describe('ChatV2MessageList 卡片', () => {
  it('用户消息是蓝底气泡，助手消息是白色工作卡（头像 + 姓名/岗位 + 时间）', () => {
    const { container } = renderList(chatStub());

    const userBubble = container.querySelector('.cv2-user__bubble');
    expect(userBubble?.textContent).toContain('帮我查一下退改政策');
    expect(container.querySelector('.cv2-card')).not.toBeNull();
    expect(screen.getByText('陈默')).toBeTruthy();
    expect(screen.getByText('客服专员')).toBeTruthy();
    expect(container.querySelector('.cv2-ai__avatar')).not.toBeNull();
  });

  it('没有审批卡：普通答案里不出现确认/同意/审批按钮', () => {
    renderList(chatStub());

    for (const label of ['确认', '同意', '审批', '批准']) {
      expect(screen.queryByRole('button', { name: new RegExp(label) })).toBeNull();
    }
  });
});

describe('ChatV2MessageList 执行过程', () => {
  it('按 v2 步骤卡呈现步骤、工具行与耗时', () => {
    const turnTraceRef = {
      current: new Map([['msg-assistant-1', {
        lines: [
          { id: 'line-1', kind: 'skill', text: '读取退改 SOP', state: 'completed', durationMs: 1200 },
          { id: 'line-2', kind: 'tool', text: '调用能力 knowledge_search', state: 'completed', durationMs: 800 },
        ],
        startedAt: Date.now() - 2000,
        durationMs: 2000,
        completedAt: Date.now(),
      }]]),
    };
    const { container } = renderList(chatStub({ turnTraceRef }));

    expect(screen.getByLabelText('执行过程')).toBeTruthy();
    expect(screen.getByText('读取退改 SOP')).toBeTruthy();
    expect(container.querySelector('.cv2-step__tool')?.textContent).toBe('knowledge_search');
    expect(screen.getByText('调用工具')).toBeTruthy();
    expect(screen.getByText('已完成')).toBeTruthy();
    expect(container.querySelectorAll('.cv2-step')).toHaveLength(2);
    expect(screen.getByText('2.0s')).toBeTruthy();
  });

  it('带 MCP App 的轨迹整轮回退现有执行记录', () => {
    const turnTraceRef = {
      current: new Map([['msg-assistant-1', {
        lines: [{
          id: 'line-mcp',
          kind: 'tool',
          text: '展示 MCP App foo',
          state: 'completed',
          mcpApp: {
            server_id: 'srv',
            resource_uri: 'ui://x',
            tool_name: 'foo',
            visibility: ['user'],
            mime_type: 'text/html',
          },
        }],
        startedAt: Date.now() - 1000,
        completedAt: Date.now(),
      }]]),
    };
    const { container } = renderList(chatStub({ turnTraceRef }));

    // v2 步骤卡不接管富轨迹；旧执行记录卡（有自己的按钮）在场。
    expect(container.querySelector('.cv2-run')).toBeNull();
    expect(screen.getByText('展示 MCP App foo')).toBeTruthy();
  });

  it('代码与输出留在 v2 执行卡内展开', () => {
    const turnTraceRef = {
      current: new Map([['msg-assistant-1', {
        lines: [{
          id: 'line-code',
          kind: 'tool',
          text: '调用能力 run_code',
          state: 'completed',
          durationMs: 1200,
          code: 'print(1)',
          output: '1',
          outputTitle: '查看输出',
        }],
        startedAt: Date.now() - 1200,
        completedAt: Date.now(),
      }]]),
    };
    const { container } = renderList(chatStub({ turnTraceRef }));

    expect(container.querySelector('.cv2-run')).not.toBeNull();
    expect(container.querySelector('.cv2-step__output pre')?.textContent).toBe('print(1)');
    expect(screen.queryByText('展示 MCP App foo')).toBeNull();
  });
});

describe('ChatV2MessageList 引用 / 产物', () => {
  it('引用以编号 chip 呈现，点击打开引用详情', () => {
    const setActiveCitation = vi.fn();
    renderList(chatStub({ setActiveCitation }));

    const chip = screen.getByText('[1]').closest('button');
    expect(chip?.textContent).toContain('退改规则');
    fireEvent.click(chip as HTMLButtonElement);
    expect(setActiveCitation).toHaveBeenCalledWith(expect.objectContaining({ id: 'cite-1' }));
  });

  it('产物块复用现有下载组件，文件名可见', () => {
    const withArtifact: ChatMessage = {
      ...assistantBase,
      metadata: {
        ...assistantBase.metadata,
        harness_artifacts: [{
          type: 'workspace_file',
          task_frame_id: 'frame-1',
          path: 'reports/refund.md',
          display_name: '退款说明.md',
          size: 2048,
        }],
      },
    };
    renderList(chatStub({ displayedMessages: [userMessage, withArtifact] }));

    expect(screen.getByLabelText('本轮产物')).toBeTruthy();
    expect(screen.getByText('退款说明.md')).toBeTruthy();
  });
});

describe('ChatV2MessageList 异常与转人工', () => {
  it('错误卡的重试会重发上一条用户提问', () => {
    const sendQuickText = vi.fn();
    const failed: ChatMessage = {
      id: 'msg-assistant-err',
      role: 'assistant',
      content: '本次响应已中断，请重新发送。',
      created_at: '2026-10-19T02:01:00Z',
      isError: true,
    };
    renderList(chatStub({ displayedMessages: [userMessage, failed], sendQuickText }));

    fireEvent.click(screen.getByRole('button', { name: /重试本轮/ }));
    expect(sendQuickText).toHaveBeenCalledWith('帮我查一下退改政策');
  });

  it('转人工块渲染为只读状态卡，并可进入待回答', () => {
    const openHandoffInbox = vi.fn();
    const handoffMessage: ChatMessage = {
      id: 'msg-handoff',
      role: 'assistant',
      content: '已为你转接陈默，稍后会有同事在这里回复你。',
      created_at: '2026-10-19T02:02:00Z',
      metadata: {
        ui_blocks: [{
          kind: 'handoff',
          data: {
            target: '陈默',
            summary: '需要人工确认改签费用。',
            context: { slots: { 订单号: 'A-1001' } },
          },
        }],
      },
    };
    renderList(chatStub({ displayedMessages: [userMessage, handoffMessage], openHandoffInbox }));

    expect(screen.getByLabelText('转人工')).toBeTruthy();
    expect(screen.getByText('转给：陈默')).toBeTruthy();
    expect(screen.getByText('需要人工确认改签费用。')).toBeTruthy();
    expect(screen.getByText('订单号')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '去待回答处理' }));
    expect(openHandoffInbox).toHaveBeenCalled();
  });
});

describe('ChatV2MessageList 表单 / 草案 / 未知块', () => {
  it('A2UI 表单复用现有 SlotFormCard', () => {
    const withForm: ChatMessage = {
      id: 'msg-form',
      role: 'assistant',
      content: '请补充出行信息。',
      created_at: '2026-10-19T02:03:00Z',
      metadata: {
        a2ui: {
          kind: 'slot_form',
          title: '出行信息',
          fields: [{ name: 'people', label: '人数', type: 'number' }],
        },
      },
    };
    renderList(chatStub({ displayedMessages: [userMessage, withForm] }));

    expect(screen.getByText('出行信息')).toBeTruthy();
    expect(screen.getByLabelText(/人数/)).toBeTruthy();
  });

  it('定时任务草案复用现有 ScheduledDraftCard', () => {
    const withDraft: ChatMessage = {
      id: 'msg-draft',
      role: 'assistant',
      content: '我理解你想每天 9 点生成报表。',
      created_at: '2026-10-19T02:04:00Z',
      metadata: {
        scheduled_task_draft: {
          should_create: true,
          agent_id: 'agent-1',
          title: '每日经营日报',
          prompt: '每天早上 9 点生成昨天的经营日报',
          schedule_type: 'daily',
          schedule: { time: '09:00' },
        },
      },
    };
    renderList(chatStub({ displayedMessages: [userMessage, withDraft] }));

    expect(screen.getByText('每日经营日报')).toBeTruthy();
  });

  it('未知块明确标注不支持，而不是静默消失', () => {
    const withUnknown: ChatMessage = {
      id: 'msg-unknown',
      role: 'assistant',
      content: '这是新卡片。',
      created_at: '2026-10-19T02:05:00Z',
      metadata: {
        ui_blocks: [{ kind: 'mystery_card', fallback_text: '新卡片暂不可用' }],
      },
    };
    renderList(chatStub({ displayedMessages: [userMessage, withUnknown] }));

    expect(screen.getByRole('note').textContent).toContain('暂不支持展示的卡片类型：mystery_card');
    expect(screen.getByRole('note').textContent).toContain('新卡片暂不可用');
  });
});
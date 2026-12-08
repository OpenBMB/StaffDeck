// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type {
  AgentProfileRead,
  ChatMessage,
  ChatSession,
  UIConfigRead,
} from '@/types';

import ChatV2ContextRail from './ChatV2ContextRail';
import type { TraceLine, TurnTrace } from '../../chatTypes';
import type { UseChatSession } from '../../useChatSession';

const UI_CONFIG = {
  show_thinking_trace: true,
  show_skill_trace: true,
  show_tool_trace: true,
  show_knowledge_citations: true,
} as unknown as UIConfigRead;

function buildAgent(): AgentProfileRead {
  return {
    id: 'agent-1',
    name: '采购协同员工',
  } as unknown as AgentProfileRead;
}

function buildSession(overrides: Partial<ChatSession> = {}): ChatSession {
  return {
    id: 'session-1234567890abcdef',
    tenant_id: 'tenant-1',
    agent_id: 'agent-1',
    title: '供应商准入工作单',
    status: 'active',
    is_scheduled: false,
    updated_at: '2026-12-08T09:00:00Z',
    ...overrides,
  } as ChatSession;
}

function buildChat({
  messages = [] as ChatMessage[],
  trace = null as TurnTrace | null,
  session = buildSession() as ChatSession | null,
  handoffs = [] as UseChatSession['handoffs'],
  running = false,
  openHandoffInbox = vi.fn(),
}: {
  messages?: ChatMessage[];
  trace?: TurnTrace | null;
  session?: ChatSession | null;
  handoffs?: UseChatSession['handoffs'];
  running?: boolean;
  openHandoffInbox?: UseChatSession['openHandoffInbox'];
} = {}): UseChatSession {
  const store = new Map<string, TurnTrace>();
  if (trace && messages[0]) store.set(messages[0].turnId || messages[0].id, trace);
  return {
    displayedAgent: buildAgent(),
    displayedProfile: { roleName: '采购协同' },
    displayedMessages: messages,
    turnTraceRef: { current: store },
    uiConfig: UI_CONFIG,
    selectedModelConfig: { name: 'deepseek-v4-flash' },
    webSearchEnabled: false,
    currentSession: session,
    currentSessionRunning: running,
    handoffs,
    activeCitation: null,
    openHandoffInbox,
  } as unknown as UseChatSession;
}

function line(overrides: Partial<TraceLine>): TraceLine {
  return {
    id: 'line-1',
    kind: 'skill',
    text: '读取供应商准入 SOP',
    state: 'completed',
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
});

describe('ChatV2ContextRail', () => {
  it('默认展示工作单、员工与会话状态，并按 v2 样式列出 SOP 进度', () => {
    const messages: ChatMessage[] = [
      { id: 'm1', role: 'assistant', content: '好的', created_at: '2026-12-08T09:00:00Z', turnId: 'turn-1' },
    ];
    const trace: TurnTrace = {
      startedAt: 1000,
      completedAt: 4600,
      durationMs: 3600,
      lines: [
        line({ id: 'l1', text: '读取供应商准入 SOP', durationMs: 800 }),
        line({ id: 'l2', kind: 'knowledge', text: '检索采购制度库', durationMs: 1200 }),
      ],
    };

    render(<ChatV2ContextRail chat={buildChat({ messages, trace })} />);

    expect(screen.getByRole('region', { name: '会话上下文' })).toBeTruthy();
    expect(screen.getAllByText('采购协同员工')).toHaveLength(2);
    expect(screen.getByText(/采购协同 · 供应商准入工作单/)).toBeTruthy();
    expect(screen.getAllByText('待命')).toHaveLength(2);
    expect(screen.getByText('工作单信息')).toBeTruthy();
    expect(screen.getByText('供应商准入工作单')).toBeTruthy();
    expect(screen.getByText('0.8s')).toBeTruthy();
    expect(screen.getByText('1.2s')).toBeTruthy();
    // 政策说明：执行到需要继续的节点自动继续，不出现审批动作
    expect(screen.getByText('本轮已结束')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /审批|通过|驳回|接管/ })).toBeNull();
  });

  it('依据 tab 展示编号、标题、摘要与来源，点击可回调并高亮', () => {
    const onCitationClick = vi.fn();
    const messages: ChatMessage[] = [
      {
        id: 'm1',
        role: 'assistant',
        content: '按制度 [1] 执行。',
        created_at: '2026-12-08T09:00:00Z',
        turnId: 'turn-1',
        metadata: {
          knowledge_citations: [
            {
              id: 'c1',
              label: '1',
              title: '供应商准入管理办法',
              source_path: '采购制度/供应商准入管理办法.pdf',
              summary: '准入需核验营业执照、资质证书与近三年业绩。',
              kind: 'evidence',
            },
          ],
        },
      },
    ];

    render(
      <ChatV2ContextRail
        chat={buildChat({ messages })}
        onCitationClick={onCitationClick}
      />,
    );

    fireEvent.click(screen.getByRole('tab', { name: /依据/ }));

    expect(screen.getByText('本轮引用')).toBeTruthy();
    expect(screen.getByText('1 个来源')).toBeTruthy();
    expect(screen.getByText('供应商准入管理办法')).toBeTruthy();
    expect(screen.getByText(/准入需核验营业执照/)).toBeTruthy();
    expect(screen.getByText('采购制度/供应商准入管理办法.pdf')).toBeTruthy();

    const source = screen.getByRole('button', { name: /供应商准入管理办法/ });
    expect(within(source).getByText('1')).toBeTruthy();
    fireEvent.click(source);
    expect(onCitationClick).toHaveBeenCalledTimes(1);
    expect(onCitationClick.mock.calls[0][0].id).toBe('c1');
    expect(source.className).toContain('is-active');
  });

  it('依据 tab 没有引用时给出明确空态', () => {
    render(<ChatV2ContextRail chat={buildChat()} />);
    fireEvent.click(screen.getByRole('tab', { name: /依据/ }));

    expect(screen.getByText('这一轮还没有引用来源')).toBeTruthy();
    expect(screen.getByText(/编号与正文上标一一对应/)).toBeTruthy();
  });

  it('产物 tab 列出 harness 产物并给出自检/说明，空态有文案', () => {
    const messages: ChatMessage[] = [
      {
        id: 'm1',
        role: 'assistant',
        content: '已生成报告。',
        created_at: '2026-12-08T09:00:00Z',
        turnId: 'turn-1',
        metadata: {
          harness_artifacts: [
            {
              type: 'workspace_file',
              task_frame_id: 'tf-1',
              path: 'outputs/准入报告.pdf',
              display_name: '准入报告.pdf',
              size: 2048,
              sha256: 'abc123',
              description: '供应商准入结论',
            },
          ],
        },
      },
    ];

    render(<ChatV2ContextRail chat={buildChat({ messages })} />);
    fireEvent.click(screen.getByRole('tab', { name: /产物/ }));

    expect(screen.getByText('本轮产物')).toBeTruthy();
    expect(screen.getAllByText('1 份')).toHaveLength(2);
    expect(screen.getByText('准入报告.pdf')).toBeTruthy();
    expect(screen.getByText('2.0 KB')).toBeTruthy();
    expect(screen.getByText('供应商准入结论')).toBeTruthy();
    expect(screen.getByText('自检与说明')).toBeTruthy();
    expect(screen.getByText('1 / 1 份已记录')).toBeTruthy();
    expect(screen.getByText(/产物来自员工执行的工作区文件/)).toBeTruthy();
  });

  it('产物 tab 没有产物时给出明确空态', () => {
    render(<ChatV2ContextRail chat={buildChat()} />);
    fireEvent.click(screen.getByRole('tab', { name: /产物/ }));

    expect(screen.getByText('这一轮还没有产物。')).toBeTruthy();
    expect(screen.getByText('员工生成文件后，会在这里列出。')).toBeTruthy();
    expect(screen.getByText('尚未生成')).toBeTruthy();
  });

  it('等待人工时只提供既有「待回答」入口，不出现审批/接管动作', () => {
    const openHandoffInbox = vi.fn();
    const messages: ChatMessage[] = [
      { id: 'm1', role: 'assistant', content: '需要确认。', created_at: '2026-12-08T09:00:00Z', turnId: 'turn-1' },
    ];
    render(
      <ChatV2ContextRail
        chat={buildChat({
          messages,
          session: buildSession({ status: 'handoff' }),
          handoffs: [{ id: 'h1' }] as UseChatSession['handoffs'],
          openHandoffInbox,
        })}
      />,
    );

    expect(screen.getByText('员工已暂停，等待人工同事回复')).toBeTruthy();
    expect(screen.getByText('需要人工')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /查看待回答/ }));
    expect(openHandoffInbox).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('button', { name: /审批|通过|驳回|接管/ })).toBeNull();
  });

  it('没有会话时给出「还没有工作单」空态', () => {
    render(<ChatV2ContextRail chat={buildChat({ session: null })} />);

    expect(screen.getByText('还没有工作单')).toBeTruthy();
    expect(screen.getByText(/工作单信息、SOP 进度与交接提示/)).toBeTruthy();
  });
});
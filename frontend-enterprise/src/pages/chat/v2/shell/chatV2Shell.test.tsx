// @vitest-environment jsdom

import type { ReactElement } from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import type { AgentProfileRead, ChatSession, HumanHandoffRead } from '@/types';

// 外壳只负责布局与数据映射；真实 Composer 会拉起整条会话/模型链路。
// 这里替换成一个轻量标记，用来证明「输入区确实复用了既有 Composer」。
vi.mock('../../components/Composer', () => ({
  default: ({ chat }: { chat: { input: string } }) => (
    <div data-testid="composer-mock">{chat.input}</div>
  ),
}));

import type { UseChatSession } from '../../useChatSession';
import { ChatV2Header, ChatV2Layout, ChatV2Sidebar, ComposerDock } from './index';

function renderWithI18n(ui: ReactElement) {
  return render(<I18nProvider>{ui}</I18nProvider>);
}

const agent = {
  id: 'agent-1',
  tenant_id: 'tenant-1',
  name: '陈默',
  is_overall: false,
  status: 'active',
  metadata: {},
  resources: [],
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
} as AgentProfileRead;

function session(overrides: Partial<ChatSession> = {}): ChatSession {
  return {
    id: 'session-1',
    tenant_id: 'tenant-1',
    agent_id: 'agent-1',
    title: 'Q4 供应商报价比对',
    status: 'completed',
    updated_at: new Date().toISOString(),
    ...overrides,
  };
}

function makeChat(overrides: Record<string, unknown> = {}) {
  const chat = {
    auth: {
      token: 'token',
      user: {
        id: 'user-1',
        tenant_id: 'tenant-1',
        username: 'hupengfei',
        display_name: '胡鹏飞',
        department: '平台主管',
        role: 'member',
      },
    },
    visibleSidebarSessions: [session()],
    sessionsLoading: false,
    sessionId: 'session-1',
    sessionReadTimes: {},
    sessionAgentFilter: 'all',
    sessionFilterOptions: [
      { value: 'all', label: '全部会话 · 1' },
      { value: 'agent-1', label: '陈默 · 1' },
    ],
    setSessionAgentFilter: vi.fn(),
    displayedAgent: agent,
    displayedProfile: { roleName: '采购协同专员', roleKey: 'procurement' },
    agents: [agent],
    dispatcherAgents: [],
    currentSession: session({ status: 'running' }),
    currentSessionRunning: true,
    handoffs: [],
    openSession: vi.fn(),
    openDraftForAgent: vi.fn(),
    openGallery: vi.fn(),
    openRename: vi.fn(),
    requestDelete: vi.fn(),
    openHandoffInbox: vi.fn(),
    openAdmin: vi.fn(),
    logout: vi.fn(),
    input: '你好',
    ...overrides,
  };
  return chat as unknown as UseChatSession;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('ChatV2Sidebar', () => {
  it('renders visible sessions grouped by recency, with status and handoff badge', () => {
    const older = session({
      id: 'session-2',
      title: '亚特兰蒂斯亲子房型',
      status: 'completed',
      updated_at: '2026-01-02T00:00:00Z',
    });
    const handoff = { id: 'handoff-1' } as HumanHandoffRead;
    const chat = makeChat({
      visibleSidebarSessions: [session(), older],
      handoffs: [handoff, { id: 'handoff-2' } as HumanHandoffRead],
    });

    renderWithI18n(<ChatV2Sidebar chat={chat} />);

    expect(screen.getByTestId('chat-v2-sidebar')).not.toBeNull();
    expect(screen.getByText('Q4 供应商报价比对')).not.toBeNull();
    expect(screen.getByText('亚特兰蒂斯亲子房型')).not.toBeNull();
    expect(screen.getByText('今天')).not.toBeNull();
    expect(screen.getByText('更早')).not.toBeNull();
    expect(screen.getByLabelText('待回答 2')).not.toBeNull();
    // 真实会话行 + 手写「待回答」入口都来自 `chat`，没有任何审批入口。
    expect(screen.queryByText(/审批|批准|同意/)).toBeNull();
  });

  it('filters locally by keyword', () => {
    const chat = makeChat({
      visibleSidebarSessions: [
        session(),
        session({ id: 'session-2', title: '亚特兰蒂斯亲子房型' }),
      ],
    });

    renderWithI18n(<ChatV2Sidebar chat={chat} />);
    fireEvent.change(screen.getByLabelText('搜索对话'), { target: { value: '亚特兰蒂斯' } });

    expect(screen.queryByText('Q4 供应商报价比对')).toBeNull();
    expect(screen.getByText('亚特兰蒂斯亲子房型')).not.toBeNull();
  });

  it('wires existing hook handlers: open, new chat, rename and delete', () => {
    const chat = makeChat({ sessionAgentFilter: 'all' });
    renderWithI18n(<ChatV2Sidebar chat={chat} />);

    fireEvent.click(screen.getByText('Q4 供应商报价比对'));
    expect(chat.openSession).toHaveBeenCalledWith('session-1');

    fireEvent.click(screen.getByRole('button', { name: '新对话' }));
    expect(chat.openDraftForAgent).toHaveBeenCalledWith('agent-1');

    fireEvent.click(screen.getByLabelText('重命名会话 Q4 供应商报价比对'));
    expect(chat.openRename).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByLabelText('删除会话 Q4 供应商报价比对'));
    expect(chat.requestDelete).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByLabelText('待回答'));
    expect(chat.openHandoffInbox).toHaveBeenCalledTimes(1);
  });

  it('shows an empty state when there are no sessions', () => {
    renderWithI18n(<ChatV2Sidebar chat={makeChat({ visibleSidebarSessions: [] })} />);
    expect(screen.getByText('暂无历史会话')).not.toBeNull();
  });
});

describe('ChatV2Header', () => {
  it('shows employee, session title, status and only existing actions', () => {
    const chat = makeChat({
      handoffs: [{ id: 'handoff-1' } as HumanHandoffRead],
    });
    const onToggleContext = vi.fn();
    const onToggleSidebar = vi.fn();

    renderWithI18n(
      <ChatV2Header
        chat={chat}
        onToggleSidebar={onToggleSidebar}
        onToggleContext={onToggleContext}
        contextOpen={false}
      />,
    );

    expect(screen.getByText('陈默 · 采购协同专员')).not.toBeNull();
    expect(screen.getByText('Q4 供应商报价比对')).not.toBeNull();
    expect(screen.getByText('执行中')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /工作单/ }));
    expect(onToggleContext).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: /待回答/ }));
    expect(chat.openHandoffInbox).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByLabelText('数字员工广场'));
    expect(chat.openGallery).toHaveBeenCalledTimes(1);

    // 分享 / 接管 / 审批在 useChatSession 里没有 handler，因此不渲染。
    expect(screen.queryByRole('button', { name: /分享|接管|审批/ })).toBeNull();
  });
});

describe('ComposerDock', () => {
  it('reuses the existing Composer and only adds the v2 dock frame', () => {
    renderWithI18n(<ComposerDock chat={makeChat()} />);

    expect(screen.getByTestId('composer-mock')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-composer-dock')).not.toBeNull();
    expect(screen.getByRole('status').textContent).toContain('会自动继续');
    expect(screen.queryByText(/审批|等待你确认/)).toBeNull();
  });
});

describe('ChatV2Layout', () => {
  it('renders the three columns with the default shell parts', () => {
    renderWithI18n(
      <ChatV2Layout chat={makeChat()}>
        <div data-testid="thread-content">消息区</div>
      </ChatV2Layout>,
    );

    expect(screen.getByTestId('chat-v2-shell')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-sidebar')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-header')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-context')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-composer-dock')).not.toBeNull();
    expect(screen.getByTestId('thread-content')).not.toBeNull();
  });

  it('hides and restores the context rail from the header on desktop', () => {
    renderWithI18n(<ChatV2Layout chat={makeChat()}>{null}</ChatV2Layout>);

    expect(screen.getByTestId('chat-v2-context')).not.toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /工作单/ }));
    expect(screen.queryByTestId('chat-v2-context')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /工作单/ }));
    expect(screen.getByTestId('chat-v2-context')).not.toBeNull();
  });

  it('turns the side columns into drawers below 960px', () => {
    vi.stubGlobal('matchMedia', vi.fn((query: string) => ({
      matches: query === '(max-width: 960px)',
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })));

    renderWithI18n(<ChatV2Layout chat={makeChat()}>{null}</ChatV2Layout>);

    const sidebar = screen.getByTestId('chat-v2-sidebar');
    expect(sidebar.className).not.toContain('is-open');

    fireEvent.click(screen.getByLabelText('打开会话栏'));
    expect(screen.getByTestId('chat-v2-sidebar').className).toContain('is-open');

    // 遮罩点击收回抽屉
    fireEvent.click(screen.getByLabelText('关闭浮层'));
    expect(screen.getByTestId('chat-v2-sidebar').className).not.toContain('is-open');

    // 打开右栏抽屉
    fireEvent.click(screen.getByRole('button', { name: /工作单/ }));
    expect(screen.getByTestId('chat-v2-context').className).toContain('is-open');
  });
});
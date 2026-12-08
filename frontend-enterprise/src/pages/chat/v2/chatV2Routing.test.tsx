// @vitest-environment jsdom

import { readFileSync } from 'node:fs';
import path from 'node:path';

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import { api } from '@/api/client';
import type { ChatAttachmentRead } from '@/types';

import ChatV2ContextRail from './context/ChatV2ContextRail';
import { ChatV2Attachments } from './messages/ChatV2Blocks';
import ChatV2RunCard from './messages/ChatV2RunCard';
import ChatV2MessageList from './messages/ChatV2MessageList';
import { ChatV2Layout } from './shell';

const chatV2Css = readFileSync(path.resolve(process.cwd(), 'src/pages/chat/v2/chatV2.css'), 'utf8');

const mockState = vi.hoisted(() => ({
  hookCalls: 0,
  openSessionCalls: 0,
  openRenameCalls: 0,
  sessionStatus: 'active',
}));

// 旧版会拉起整条会话数据链；这里只验证「默认是否选中旧版」。
vi.mock('../ChatPageLegacy', () => ({
  default: () => <div data-testid="legacy-chat">旧版对话</div>,
}));

// 真实 Composer 会拉起模型/附件等链路；外壳与消息区仍然渲染真实组件，
// 只把输入框内部替换成一个标记，避免测试越界到发送逻辑。
vi.mock('../components/Composer', () => ({
  default: () => <div data-testid="composer-mock" />,
}));

// 对话框只在打开时才有内容；这里验证的是页面组合，弹窗内部另有测试覆盖。
vi.mock('../components/ChatDialogs', () => ({
  default: () => <div data-testid="chat-dialogs-mock" />,
}));

// 真实 useChatSession 冒烟用：把网络与小队查询压成空数据，避免测试打真后端。
vi.mock('@/api/client', () => {
  const uiConfig = {
    tenant_id: 'tenant-1',
    show_thinking_trace: true,
    show_skill_trace: true,
    show_tool_trace: true,
    show_knowledge_citations: true,
    reflection_max_rounds: 1,
    agent_loop_max_actions: 32,
    context_token_budget: 32000,
    context_compaction_trigger_ratio: 0.7,
    context_recent_round_limit: 6,
    context_long_summary_token_budget: 4000,
    context_medium_summary_token_budget: 4000,
    context_allowed_roles: ['user', 'assistant'],
    context_long_summary_prefix: '',
    context_medium_summary_prefix: '',
    sandbox_enabled: false,
    harness_storage_path: '',
    effective_harness_storage_path: '',
    sandbox_network_mode: 'all',
    sandbox_allowed_domains: [],
    updated_at: '',
  };
  const api = {
    get: vi.fn(async (url: string) => {
      if (url.includes('/api/chat/ui-config')) return uiConfig;
      return [];
    }),
    post: vi.fn(async () => ({})),
    put: vi.fn(async () => ({})),
    delete: vi.fn(async () => ({})),
    postKeepalive: vi.fn(async () => undefined),
    blob: vi.fn(async () => new Blob(['attachment'])),
  };
  return {
    TENANT_ID: 'tenant-1',
    SHOW_DEBUG: false,
    ApiError: class ApiError extends Error {},
    isAuthError: () => false,
    api,
    streamChatTurn: vi.fn(),
    fetchChatAttachmentParseJob: vi.fn(),
    uploadChatAttachments: vi.fn(),
  };
});

vi.mock('@/lib/dispatcher', () => ({
  getDispatcher: vi.fn(async () => null),
  listDispatchers: vi.fn(async () => []),
  dispatchFallbackShortLabel: () => '默认同事',
}));

// ChatPageV2 必须只调用一次 useChatSession；工厂内部累加调用计数，供测试断言。
vi.mock('../useChatSession', () => {
  const noop = () => {};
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
  };
  const session = {
    id: 'session-1',
    tenant_id: 'tenant-1',
    agent_id: 'agent-1',
    title: 'Q4 供应商报价比对',
    status: 'active',
    updated_at: '2026-01-01T00:00:00Z',
  };
  return {
    useChatSession: () => {
      mockState.hookCalls += 1;
      return {
        auth: {
          token: 'token',
          user: {
            id: 'user-1',
            tenant_id: 'tenant-1',
            username: 'demo',
            display_name: '胡鹏飞',
            department: '平台主管',
            role: 'member',
          },
        },
        visibleSidebarSessions: [session],
        sessionsLoading: false,
        sessionId: session.id,
        sessionReadTimes: {},
        sessionAgentFilter: 'all',
        sessionFilterOptions: [{ value: 'all', label: '全部会话 · 1' }],
        setSessionAgentFilter: noop,
        displayedAgent: agent,
        displayedProfile: { roleName: '采购协同专员', roleKey: 'procurement' },
        agents: [agent],
        dispatcherAgents: [],
        currentSession: { ...session, status: mockState.sessionStatus },
        currentSessionRunning: false,
        handoffs: [],
        openSession: () => { mockState.openSessionCalls += 1; },
        openDraftForAgent: noop,
        openGallery: noop,
        openRename: () => { mockState.openRenameCalls += 1; },
        requestDelete: noop,
        openHandoffInbox: noop,
        openAdmin: noop,
        logout: noop,
        displayedMessages: [],
        turnTraceRef: { current: new Map() },
        uiConfig: {},
        selectedModelConfig: null,
        webSearchEnabled: false,
        activeCitation: null,
        setActiveCitation: noop,
        currentScheduledDraft: null,
        hasVisibleMessageScheduledDraft: false,
        createdScheduledTasks: {},
        activeConversationId: session.id,
        tenantId: 'tenant-1',
        chatMessagesRef: { current: null },
        handleChatMessagesScroll: noop,
      };
    },
  };
});

import ChatPage from '../ChatPage';

const authSession = {
  token: 'token',
  user: {
    id: 'user-1',
    tenant_id: 'tenant-1',
    username: 'demo',
    display_name: '胡鹏飞',
    department: '平台主管',
    role: 'member',
  },
};

function RouteProbe() {
  const navigate = useNavigate();
  return (
    <div>
      <button type="button" onClick={() => navigate('/workspace/chat')}>无参数</button>
      <button type="button" onClick={() => navigate('/workspace/chat?ui=legacy')}>切回旧版</button>
      <button type="button" onClick={() => navigate('/workspace/chat/session-1')}>切换会话</button>
    </div>
  );
}

function renderAt(path: string) {
  return render(
    <I18nProvider>
      <MemoryRouter initialEntries={[path]}>
        <RouteProbe />
        <Routes>
          <Route path="/workspace/chat" element={<ChatPage />} />
          <Route path="/workspace/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>
    </I18nProvider>,
  );
}

beforeEach(() => {
  window.sessionStorage.clear();
  window.localStorage.clear();
  window.history.pushState({}, '', '/');
  mockState.hookCalls = 0;
  mockState.openSessionCalls = 0;
  mockState.openRenameCalls = 0;
  mockState.sessionStatus = 'active';
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  window.localStorage.clear();
  window.history.pushState({}, '', '/');
});

describe('ChatPage v2 integration switch', () => {
  it('renders the full v2 composition for ?ui=v2 and calls useChatSession once', () => {
    renderAt('/workspace/chat?ui=v2');

    // 真实外壳 / 会话栏 / 顶栏 / 消息区 / 右栏 / 输入区都在位。
    expect(screen.getByTestId('chat-v2-shell')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-sidebar')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-header')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-messages')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-context')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-context-rail')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-composer-dock')).not.toBeNull();
    expect(screen.getByTestId('chat-dialogs-mock')).not.toBeNull();
    expect(screen.getByRole('heading', { name: 'Q4 供应商报价比对' })).not.toBeNull();
    expect(screen.queryByTestId('legacy-chat')).toBeNull();
    // 没有任何审批入口。
    expect(screen.queryByText(/审批|批准|同意/)).toBeNull();
    // 集成页只能挂一次 hook，不能再次在 shell/messages/context 内调用。
    expect(mockState.hookCalls).toBe(1);
  });

  it('keeps v2 after a session switch drops the query string', () => {
    renderAt('/workspace/chat?ui=v2');
    expect(screen.getByTestId('chat-v2-shell')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '切换会话' }));

    // 路由已变成 /workspace/chat/session-1（无 ?ui=v2），界面仍是 v2。
    expect(screen.getByTestId('chat-v2-shell')).not.toBeNull();
    expect(screen.queryByTestId('legacy-chat')).toBeNull();
  });

  it('defaults to v2 without a legacy preference', () => {
    renderAt('/workspace/chat');

    expect(screen.getByTestId('chat-v2-shell')).not.toBeNull();
    expect(screen.queryByTestId('legacy-chat')).toBeNull();
  });

  it('returns to legacy with ?ui=legacy and keeps that choice', () => {
    renderAt('/workspace/chat?ui=v2');
    cleanup();

    renderAt('/workspace/chat?ui=legacy');
    expect(screen.getByTestId('legacy-chat')).not.toBeNull();
    cleanup();

    // 显式回退后，本 tab 不再残留 v2 偏好。
    renderAt('/workspace/chat');
    expect(screen.getByTestId('legacy-chat')).not.toBeNull();
    expect(screen.queryByTestId('chat-v2-shell')).toBeNull();
  });

  it('defaults to v2 for unknown ui values', () => {
    renderAt('/workspace/chat?ui=other');

    expect(screen.getByTestId('chat-v2-shell')).not.toBeNull();
    expect(screen.queryByTestId('legacy-chat')).toBeNull();
  });
});

describe('v2 regression guards', () => {
  it('does not let keyboard events from row actions open the session row', () => {
    renderAt('/workspace/chat?ui=v2');
    mockState.openSessionCalls = 0;
    mockState.openRenameCalls = 0;

    fireEvent.keyDown(screen.getByLabelText('重命名会话 Q4 供应商报价比对'), { key: 'Enter' });
    fireEvent.keyDown(screen.getByLabelText('删除会话 Q4 供应商报价比对'), { key: ' ' });

    expect(mockState.openSessionCalls).toBe(0);
    expect(mockState.openRenameCalls).toBe(0);
  });

  it('uses Chinese labels for awaiting_user/paused and unknown statuses', () => {
    mockState.sessionStatus = 'awaiting_user';
    renderAt('/workspace/chat?ui=v2');
    expect(screen.getAllByText('待补充').length).toBeGreaterThan(0);
    cleanup();

    mockState.sessionStatus = 'paused';
    renderAt('/workspace/chat?ui=v2');
    expect(screen.getAllByText('已暂停').length).toBeGreaterThan(0);
    cleanup();

    mockState.sessionStatus = 'internal_enum_status';
    renderAt('/workspace/chat?ui=v2');
    expect(screen.getAllByText('未知状态').length).toBeGreaterThan(0);
    expect(screen.queryByText('internal_enum_status')).toBeNull();
  });

  it('previews image attachments in a dialog and downloads files through the auth API', async () => {
    const image = {
      id: 'att-image',
      kind: 'image',
      filename: '现场照片.png',
      data_url: 'data:image/png;base64,AAAA',
    } as ChatAttachmentRead;
    const file = {
      id: 'att-file',
      kind: 'pdf',
      filename: '报价单.pdf',
      size: 128,
    } as ChatAttachmentRead;

    const createObjectURL = vi.fn(() => 'blob:attachment');
    const revokeObjectURL = vi.fn();
    Object.defineProperty(window.URL, 'createObjectURL', { configurable: true, value: createObjectURL });
    Object.defineProperty(window.URL, 'revokeObjectURL', { configurable: true, value: revokeObjectURL });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    render(
      <ChatV2Attachments
        attachments={[image, file]}
        sessionId="session-1"
        tenantId="tenant-1"
      />,
    );

    // 图片不再用 data: URL 直接开标签，而是页面内 Dialog。
    expect(document.querySelector('a[href^="data:"]')).toBeNull();
    const fileButton = screen.getByRole('button', { name: '下载附件 报价单.pdf' });
    fireEvent.click(screen.getByRole('button', { name: '查看附件图片 现场照片.png' }));
    expect(screen.getByTestId('chat-v2-attachment-preview')).not.toBeNull();

    // Dialog 打开后 Radix 会把其余内容标成 aria-hidden；先拿到引用再点击。
    fireEvent.click(fileButton);
    await waitFor(() => {
      expect(api.blob).toHaveBeenCalledWith(
        '/api/chat/sessions/session-1/attachments/att-file?tenant_id=tenant-1',
      );
    });
    expect(createObjectURL).toHaveBeenCalled();
    expect(revokeObjectURL).toHaveBeenCalled();
    expect(clickSpy).toHaveBeenCalled();

    clickSpy.mockRestore();
  });

  it('resolves attachment scope from the current chat route and auth session', () => {
    window.history.pushState({}, '', '/workspace/chat/session-42');
    window.localStorage.setItem('ultrarag_auth', JSON.stringify(authSession));
    const file = {
      id: 'att-file',
      kind: 'pdf',
      filename: '报价单.pdf',
      size: 128,
    } as ChatAttachmentRead;

    render(<ChatV2Attachments attachments={[file]} />);

    expect(screen.getByRole('button', { name: '下载附件 报价单.pdf' })).not.toBeNull();
  });

  it('does not fabricate step durations for completed/failed lines without terminal timestamps', () => {
    const startedAt = Date.now() - 5000;
    const { container } = render(
      <ChatV2RunCard
        traceTurnId="turn-1"
        summary={{ text: '已执行', state: 'completed' }}
        details={[
          { id: 'step-1', kind: 'skill', text: '已完成步骤', state: 'completed', startedAt },
          { id: 'step-2', kind: 'skill', text: '失败步骤', state: 'failed', startedAt },
        ]}
        expanded
        onToggle={() => {}}
        active={false}
      />,
    );

    const durations = Array.from(container.querySelectorAll('.cv2-step__dur'));
    expect(durations).toHaveLength(2);
    durations.forEach((node) => expect(node.textContent).toBe(''));
  });

  it('keeps the v2 root free of unlayered generic control/heading resets', () => {
    const css = chatV2Css.replace(/\/\*[\s\S]*?\*\//g, '');
    expect(css).not.toMatch(/(^|\n)\s*\.chat-v2\s+(button|input|textarea)\s*[,{]/);
    expect(css).not.toMatch(/(^|\n)\s*\.chat-v2\s+h[12]\s*,/);
    expect(css).toContain('.cv2-attachments__image');
    expect(css).toContain('.cv2-attach--button');
  });
});

describe('v2 real useChatSession smoke', () => {
  it('renders the v2 shell with the real hook and mocked transport', async () => {
    window.localStorage.setItem('ultrarag_auth', JSON.stringify(authSession));
    const actual = await vi.importActual<typeof import('../useChatSession')>('../useChatSession');

    function RealHookV2() {
      const chat = actual.useChatSession();
      return (
        <ChatV2Layout chat={chat} context={<ChatV2ContextRail chat={chat} />}>
          <div className="chat-v2__message-slot" data-testid="chat-v2-messages">
            <ChatV2MessageList chat={chat} />
          </div>
        </ChatV2Layout>
      );
    }

    render(
      <I18nProvider>
        <MemoryRouter initialEntries={['/workspace/chat']}>
          <RealHookV2 />
        </MemoryRouter>
      </I18nProvider>,
    );

    expect(screen.getByTestId('chat-v2-shell')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-sidebar')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-header')).not.toBeNull();
    expect(screen.getByTestId('chat-v2-messages')).not.toBeNull();

    await waitFor(() => {
      expect(api.get).toHaveBeenCalled();
    });
  });
});

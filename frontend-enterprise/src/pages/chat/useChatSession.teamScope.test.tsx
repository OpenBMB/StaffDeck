// @vitest-environment jsdom

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import { ENTERPRISE_AGENT_STORAGE_KEY } from '@/lib/agent-scope-storage';
import { COMPUTER_USE_CATALOG_ENTRY } from '@/lib/computer-use';
import type { ChatSession } from '@/types';

import { useChatSession } from './useChatSession';

const AUTH_STORAGE_KEY = 'ultrarag_auth';

const teamSession: ChatSession = {
  id: 'session-team-1',
  tenant_id: 'tenant_demo',
  status: 'active',
  team_id: 'team-1',
  team_name: '增长团队',
  title: '团队 增长团队 · TL 对话',
  updated_at: '2026-08-01T00:00:00Z',
};

const employeeSession: ChatSession = {
  id: 'session-emp-1',
  tenant_id: 'tenant_demo',
  agent_id: 'agent-1',
  status: 'active',
  updated_at: '2026-08-01T00:00:00Z',
};

function jsonResponse(body: unknown): Response {
  return {
    ok: true,
    status: 200,
    statusText: 'OK',
    text: async () => JSON.stringify(body ?? {}),
  } as Response;
}

function stubChatFetch(sessions: ChatSession[]) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (url.includes('/api/chat/sessions/session-team-1?')) return jsonResponse(teamSession);
    if (url.includes('/api/chat/sessions/session-emp-1?')) return jsonResponse(employeeSession);
    if (url.includes('/api/chat/sessions?')) return jsonResponse(sessions);
    if (url.includes('/api/chat/')) return jsonResponse([]);
    if (url.includes('/api/enterprise/')) return jsonResponse([]);
    return jsonResponse({});
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function stubComputerUseFetch(
  sessions: ChatSession[],
  stream?: (requestBody: Record<string, unknown>) => Response,
) {
  const fetchMock = stubChatFetch(sessions);
  const normalFetch = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation(async (input, init) => {
    const url = String(input);
    const session = sessions.find(({ id }) => url.includes(`/api/chat/sessions/${id}?`));
    if (session) return jsonResponse(session);
    if (url.includes('/model-configs')) return jsonResponse([
      { id: 'model', tenant_id: 'tenant_demo', enabled: true, is_default: true, model: 'test' },
    ]);
    if (url.includes('/api/chat/computer-use')) return jsonResponse({ available: true });
    if (url.endsWith('/api/chat/stream')) {
      if (stream) return stream(JSON.parse(String(init?.body)));
      return new Response('event: stream_end\ndata: {}\n\n', {
        headers: { 'content-type': 'text/event-stream' },
      });
    }
    return normalFetch(input, init);
  });
  return fetchMock;
}

function renderChatSession(
  initialPath: string,
  options: Parameters<typeof useChatSession>[0] = {},
  state?: { composerTool: string },
) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <I18nProvider>
      <MemoryRouter initialEntries={[state ? { pathname: initialPath, state } : initialPath]}>
        <Routes>
          <Route path="/workspace/chat/:sessionId" element={<>{children}</>} />
          <Route path="/workspace/chat" element={<>{children}</>} />
        </Routes>
      </MemoryRouter>
    </I18nProvider>
  );
  return renderHook(() => useChatSession(options), { wrapper });
}

beforeEach(() => {
  window.localStorage.setItem(AUTH_STORAGE_KEY, JSON.stringify({
    token: 'token-1',
    user: { id: 'user-1', tenant_id: 'tenant_demo', username: 'demo', role: 'admin' },
  }));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe('useChatSession team scope', () => {
  it('loads its model catalog on a direct chat entry without visiting management', async () => {
    const fetchMock = stubChatFetch([]);
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input).includes('/model-configs')) return jsonResponse([
        { id: 'cold-model', tenant_id: 'tenant_demo', enabled: true, is_default: true, model: 'test' },
      ]);
      return jsonResponse([]);
    });
    const { result } = renderChatSession('/workspace/chat');
    await waitFor(() => expect(result.current.modelConfigsLoading).toBe(false));
    expect(result.current.selectedModelConfig?.id).toBe('cold-model');
  });

  it('does not let an older catalog response overwrite a newer same-tenant update', async () => {
    const fetchMock = stubChatFetch([]);
    let complete!: (response: Response) => void;
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input).includes('/model-configs')) return new Promise<Response>((resolve) => { complete = resolve; });
      return jsonResponse([]);
    });
    const { result } = renderChatSession('/workspace/chat');
    await waitFor(() => expect(complete).toBeDefined());
    act(() => window.dispatchEvent(new CustomEvent('ultrarag-enterprise-model-configs-updated', { detail: {
      models: [{ id: 'new-model', tenant_id: 'tenant_demo', enabled: true, is_default: true }],
    } })));
    expect(result.current.modelConfigsLoading).toBe(false);
    await act(async () => complete(jsonResponse([{ id: 'old-model', tenant_id: 'tenant_demo', enabled: true }])));
    expect(result.current.selectedModelConfig?.id).toBe('new-model');
  });

  it('leaves loading after catalog failure and does not treat it as an empty setup', async () => {
    const fetchMock = stubChatFetch([]);
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input).includes('/model-configs')) throw new TypeError('offline');
      return jsonResponse([]);
    });
    const { result } = renderChatSession('/workspace/chat');
    await waitFor(() => expect(result.current.modelConfigsLoading).toBe(false));
    expect(result.current.showModelSetupNotice).toBe(false);
    expect(result.current.selectedModelConfig).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes('/model-configs'))).toHaveLength(2);
  });

  it('syncs the shared scope for an active team group', async () => {
    window.localStorage.setItem(ENTERPRISE_AGENT_STORAGE_KEY, 'agent-1');
    stubChatFetch([teamSession, employeeSession]);
    renderChatSession('/workspace/chat/session-team-1');

    await waitFor(() => {
      expect(window.localStorage.getItem(ENTERPRISE_AGENT_STORAGE_KEY)).toBe('team:team-1');
    });
  });

  it('keeps the employee scope for regular employee sessions', async () => {
    window.localStorage.setItem(ENTERPRISE_AGENT_STORAGE_KEY, 'agent-1');
    stubChatFetch([teamSession, employeeSession]);
    renderChatSession('/workspace/chat/session-emp-1');

    await waitFor(() => {
      expect(window.localStorage.getItem(ENTERPRISE_AGENT_STORAGE_KEY)).toBe('agent-1');
    });
    // 给员工会话留足同步窗口，确认不会被误写成团队作用域。
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(window.localStorage.getItem(ENTERPRISE_AGENT_STORAGE_KEY)).toBe('agent-1');
  });

  it('includes Computer Use when it is enabled after the user types the message', async () => {
    window.localStorage.setItem(ENTERPRISE_AGENT_STORAGE_KEY, 'agent-1');
    const fetchMock = stubComputerUseFetch([employeeSession]);

    const { result } = renderChatSession('/workspace/chat/session-emp-1');
    await waitFor(() => {
      expect(result.current.selectedModelConfig?.id).toBe('model');
      expect(result.current.sessionsLoading).toBe(false);
      expect(result.current.computerUseAvailable).toBe(true);
    });
    act(() => result.current.setInput('读取临时测试窗口'));
    act(() => result.current.setComputerUse(true));
    await act(() => result.current.send());

    const streamRequest = fetchMock.mock.calls.find(([url]) => String(url).endsWith('/api/chat/stream'));
    expect(JSON.parse(String(streamRequest?.[1]?.body))).toMatchObject({
      message: '读取临时测试窗口',
      use_computer: true,
    });
  });

  it('preselects Computer Use in a personal draft opened from the marketplace', async () => {
    const fetchMock = stubComputerUseFetch([]);
    const normalFetch = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input).includes('/api/chat/agents?')) {
        return jsonResponse([{ id: 'agent-1', name: 'Assistant', status: 'active' }]);
      }
      return normalFetch(input, init);
    });

    const { result } = renderChatSession('/workspace/chat', {}, {
      composerTool: COMPUTER_USE_CATALOG_ENTRY.id,
    });
    await waitFor(() => expect(result.current.computerUse).toBe(true));
    expect(result.current.showComputerUseEntry).toBe(true);
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/api/chat/stream'))).toBe(false);
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/computer-use/approval'))).toBe(false);

    act(() => result.current.setComputerUse(false));
    expect(result.current.computerUse).toBe(false);
  });

  it('does not preselect Computer Use for a team session with marketplace navigation state', async () => {
    stubComputerUseFetch([teamSession]);
    const { result } = renderChatSession('/workspace/chat/session-team-1', {}, {
      composerTool: COMPUTER_USE_CATALOG_ENTRY.id,
    });
    await waitFor(() => {
      expect(result.current.currentSession?.id).toBe(teamSession.id);
      expect(result.current.computerUseAvailable).toBe(true);
    });
    expect(result.current.computerUse).toBe(false);
    expect(result.current.showComputerUseEntry).toBe(false);
  });

  it('does not carry a personal Computer Use selection into a team chat', async () => {
    window.localStorage.setItem(ENTERPRISE_AGENT_STORAGE_KEY, 'agent-1');
    const team = { ...teamSession, agent_id: 'agent-1' };
    const fetchMock = stubComputerUseFetch([employeeSession, team]);
    const { result } = renderChatSession('/workspace/chat/session-emp-1');
    await waitFor(() => {
      expect(result.current.currentSession?.id).toBe(employeeSession.id);
      expect(result.current.selectedModelConfig?.id).toBe('model');
      expect(result.current.computerUseAvailable).toBe(true);
    });

    act(() => result.current.setComputerUse(true));
    expect(result.current.computerUse).toBe(true);
    act(() => result.current.openSession(team.id));
    await waitFor(() => expect(result.current.currentSession?.id).toBe(team.id));
    const armedAfterSwitch = result.current.computerUse;
    act(() => result.current.setInput('请团队整理进度'));
    await act(() => result.current.send());

    const streamRequest = fetchMock.mock.calls.find(([url]) => String(url).endsWith('/api/chat/stream'));
    const payload = JSON.parse(String(streamRequest?.[1]?.body));
    expect(payload).toMatchObject({ message: '请团队整理进度', session_id: team.id });
    expect(payload).not.toHaveProperty('use_computer');
    expect(armedAfterSwitch).toBe(false);
  });

  it('shows the live approval only in the requesting conversation', async () => {
    window.localStorage.setItem(ENTERPRISE_AGENT_STORAGE_KEY, 'agent-1');
    let bodyController: ReadableStreamDefaultController<Uint8Array> | undefined;
    let turnId: unknown;
    const fetchMock = stubComputerUseFetch([employeeSession, teamSession], (body) => {
      turnId = body.client_turn_id;
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) { bodyController = controller; },
      }), { headers: { 'content-type': 'text/event-stream' } });
    });
    const { result } = renderChatSession('/workspace/chat/session-emp-1');
    await waitFor(() => {
      expect(result.current.currentSession?.id).toBe(employeeSession.id);
      expect(result.current.selectedModelConfig?.id).toBe('model');
      expect(result.current.computerUseAvailable).toBe(true);
    });
    act(() => result.current.setComputerUse(true));
    act(() => result.current.setInput('读取临时测试窗口'));
    let sending: Promise<void>;
    act(() => { sending = result.current.send(); });
    await waitFor(() => expect(bodyController).toBeDefined());

    const emit = (event: string, data: Record<string, unknown>) => {
      bodyController?.enqueue(new TextEncoder().encode(
        `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`,
      ));
    };
    await act(async () => emit('computer_use_approval', {
      client_turn_id: 'another-turn', approval: { id: 'wrong', message: '忽略另一个请求' },
    }));
    expect(result.current.computerApproval).toBeNull();
    await act(async () => emit('computer_use_approval', {
      client_turn_id: turnId, approval: { id: 'approval-1', message: '读取测试窗口？' },
    }));
    await waitFor(() => expect(result.current.computerApproval?.id).toBe('approval-1'));

    act(() => result.current.openSession(teamSession.id));
    await waitFor(() => expect(result.current.currentSession?.id).toBe(teamSession.id));
    expect(result.current.computerApproval).toBeNull();
    act(() => result.current.openSession(employeeSession.id));
    await waitFor(() => expect(result.current.computerApproval?.id).toBe('approval-1'));

    await act(() => result.current.answerComputerApproval(true));
    const approval = fetchMock.mock.calls.find(([url]) => String(url).endsWith('/computer-use/approval'));
    expect(JSON.parse(String(approval?.[1]?.body))).toEqual({
      approval_id: 'approval-1', client_turn_id: turnId, allow: true,
    });
    expect(result.current.computerApproval).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes('/computer-use?'))).toHaveLength(0);
    await act(async () => {
      emit('stream_end', {});
      bodyController?.close();
      await sending;
    });
  });

  it('filters the unified session list to a selected team group', async () => {
    window.localStorage.setItem(ENTERPRISE_AGENT_STORAGE_KEY, 'team:team-1');
    stubChatFetch([teamSession, employeeSession]);
    const { result } = renderChatSession('/workspace/chat');

    await waitFor(() => {
      expect(result.current.sessionsLoading).toBe(false);
    });
    expect(result.current.visibleSidebarSessions.map((session) => session.id)).toEqual(['session-team-1']);
  });

  it('keeps polling messages after a team leader turn hands work to members', async () => {
    vi.useFakeTimers();
    const fetchMock = stubChatFetch([teamSession, employeeSession]);
    renderChatSession('/workspace/chat/session-team-1');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    const messageRequestCount = () => fetchMock.mock.calls.filter(([input]) => (
      String(input).includes('/api/chat/sessions/session-team-1/messages?')
    )).length;
    expect(messageRequestCount()).toBe(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_100);
    });
    expect(messageRequestCount()).toBeGreaterThan(1);
  });
});

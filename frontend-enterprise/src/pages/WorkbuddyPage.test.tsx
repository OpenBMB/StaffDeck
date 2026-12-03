// @vitest-environment jsdom

// 页面级验证「WorkBuddy 账号」页：
//   1) 页面只做授权代理，不拉任何账号列表；
//   2) 添加账号会发起授权并把一次性地址摆给用户；
//   3) 轮询拿到 done 后提示完成；
//   4) state 过期（404）给「重新获取」。
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

import type { EnterpriseAuthUser } from '@/auth';

import WorkbuddyPage from './WorkbuddyPage';

const currentUser: EnterpriseAuthUser = {
  id: 'user-1',
  username: 'alice',
  tenant_id: 'tenant_demo',
  role: 'member',
};

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status < 400,
    status,
    statusText: status < 400 ? 'OK' : 'Error',
    text: async () => JSON.stringify(body ?? {}),
  } as Response;
}

type Handler = (url: string, init?: RequestInit) => Response | Promise<Response>;

function stubFetch(handler: Handler) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
    handler(String(input), init),
  );
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('WorkbuddyPage', () => {
  it('只做授权代理，不请求账号列表', async () => {
    const fetchMock = stubFetch(() => jsonResponse({}));

    render(<WorkbuddyPage currentUser={currentUser} />);

    expect(await screen.findByRole('button', { name: '添加账号' })).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('添加账号：发起授权并把地址展示给用户', async () => {
    stubFetch((url) => {
      if (url.includes('/oauth/start')) {
        return jsonResponse({
          state: 'st-1',
          url: 'https://auth.example.com/device?code=abc',
          realm: 'cn',
          expires_in: 900,
        });
      }
      if (url.includes('/oauth/poll')) {
        return jsonResponse({ done: false, message: 'waiting for login' });
      }
      return jsonResponse({});
    });

    render(<WorkbuddyPage currentUser={currentUser} />);
    fireEvent.click(await screen.findByRole('button', { name: '添加账号' }));

    // 授权地址是给用户复制/手动打开的兜底，必须原样出现在弹窗里
    expect(await screen.findByText('https://auth.example.com/device?code=abc')).toBeTruthy();
    expect(screen.getByRole('button', { name: '打开授权页面' })).toBeTruthy();
    expect(screen.getByText(/等待你在浏览器里完成授权/)).toBeTruthy();
  });

  it('轮询完成：提示授权成功', async () => {
    stubFetch((url) => {
      if (url.includes('/oauth/start')) {
        return jsonResponse({
          state: 'st-1',
          url: 'https://auth.example.com/x',
          realm: 'cn',
          expires_in: 900,
        });
      }
      if (url.includes('/oauth/poll')) {
        return jsonResponse({ done: true, uid: 'uid-1', nickname: 'Alice 的号' });
      }
      return jsonResponse({});
    });

    render(<WorkbuddyPage currentUser={currentUser} />);
    fireEvent.click(await screen.findByRole('button', { name: '添加账号' }));

    expect(await screen.findByText(/授权完成：Alice 的号/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '完成' })).toBeTruthy();
  });

  it('state 过期：给出重新获取', async () => {
    stubFetch((url) => {
      if (url.includes('/oauth/start')) {
        return jsonResponse({
          state: 'st-1',
          url: 'https://auth.example.com/x',
          realm: 'cn',
          expires_in: 900,
        });
      }
      if (url.includes('/oauth/poll')) return jsonResponse({ detail: 'expired' }, 404);
      return jsonResponse({});
    });

    render(<WorkbuddyPage currentUser={currentUser} />);
    fireEvent.click(await screen.findByRole('button', { name: '添加账号' }));

    expect(await screen.findByText(/授权链接已过期/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新获取' })).toBeTruthy();
  });
});

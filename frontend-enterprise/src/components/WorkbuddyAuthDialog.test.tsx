// @vitest-environment jsdom

// 「积分助手」弹窗：能力说明、发起授权、展示一次性地址、轮询完成、过期可重来。
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

import { notify } from '@/components/ui/app-toast';
import { I18nProvider } from '@/i18n';

import WorkbuddyAuthDialog from './WorkbuddyAuthDialog';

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

function renderDialog(open = true) {
  const onClose = vi.fn();
  render(
    <I18nProvider>
      <WorkbuddyAuthDialog open={open} onClose={onClose} />
    </I18nProvider>,
  );
  return { onClose };
}

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.releasePointerCapture = () => {};
  Element.prototype.scrollIntoView = () => {};
});

beforeEach(() => {
  vi.spyOn(notify, 'success').mockImplementation(() => 'toast' as never);
  vi.spyOn(notify, 'error').mockImplementation(() => 'toast' as never);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('WorkbuddyAuthDialog', () => {
  it('打开即展示能力清单，未点授权前不打接口', () => {
    const fetchMock = stubFetch(() => jsonResponse({}));

    renderDialog();

    expect(screen.getByRole('heading', { name: '积分助手' })).toBeTruthy();
    expect(screen.getByText('自动签到')).toBeTruthy();
    expect(screen.getByText('自动完成旅行任务巡检')).toBeTruthy();
    expect(screen.getByText(/仅需授权一次，无需再重复操作/)).toBeTruthy();
    expect(screen.getByText(/授权过程使用官方接口，无安全风险/)).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('点授权：发起请求并把地址展示给用户', async () => {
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

    renderDialog();
    fireEvent.click(screen.getByRole('button', { name: '授权 WorkBuddy 账号' }));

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

    renderDialog();
    fireEvent.click(screen.getByRole('button', { name: '授权 WorkBuddy 账号' }));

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

    renderDialog();
    fireEvent.click(screen.getByRole('button', { name: '授权 WorkBuddy 账号' }));

    expect(await screen.findByText(/授权链接已过期/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新获取' })).toBeTruthy();
  });
});

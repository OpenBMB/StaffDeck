// @vitest-environment jsdom

// 「积分助手」弹窗：已绑定/未绑定两种形态、授权流程、过期重来、解绑。
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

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
  it('打开先读绑定状态：未绑定展示能力清单，且不发起授权', async () => {
    const fetchMock = stubFetch(() => jsonResponse({ bound: false }));

    renderDialog();

    expect(await screen.findByText('自动签到')).toBeTruthy();
    expect(screen.getByText('自动完成旅行任务巡检')).toBeTruthy();
    // 授权只用于这两件事，文案要讲清楚（用户明确要求）
    expect(screen.getByText(/授权仅用于签到和任务巡检/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '授权 WorkBuddy 账号' })).toBeTruthy();

    const calls = fetchMock.mock.calls.map(([input]) => String(input));
    expect(calls.some((url) => url.includes('/workbuddy/binding'))).toBe(true);
    expect(calls.some((url) => url.includes('/oauth/start'))).toBe(false);
  });

  it('点授权：发起请求并把地址展示给用户', async () => {
    stubFetch((url) => {
      if (url.includes('/workbuddy/binding')) return jsonResponse({ bound: false });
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
    fireEvent.click(await screen.findByRole('button', { name: '授权 WorkBuddy 账号' }));

    // 授权地址是给用户复制/手动打开的兜底，必须原样出现在弹窗里
    expect(await screen.findByText('https://auth.example.com/device?code=abc')).toBeTruthy();
    expect(screen.getByRole('button', { name: '打开授权页面' })).toBeTruthy();
    expect(screen.getByText(/等待你在浏览器里完成授权/)).toBeTruthy();
  });

  it('轮询完成：切到已绑定形态，不再给授权入口', async () => {
    stubFetch((url) => {
      if (url.includes('/workbuddy/binding')) return jsonResponse({ bound: false });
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
    fireEvent.click(await screen.findByRole('button', { name: '授权 WorkBuddy 账号' }));

    expect(await screen.findByText('已绑定账号')).toBeTruthy();
    expect(screen.getByText('Alice 的号')).toBeTruthy();
    expect(screen.getByText('uid-1')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '授权 WorkBuddy 账号' })).toBeNull();
    expect(screen.getByRole('button', { name: '关闭' })).toBeTruthy();
  });

  it('已绑定时直接显示账号，不能再次绑定', async () => {
    stubFetch((url) => {
      if (url.includes('/workbuddy/binding')) {
        return jsonResponse({
          bound: true,
          account: {
            uid: 'uid-existing',
            nickname: 'Bob 的号',
            realm: 'cn',
            credits: 3,
            credits_total: 10,
            bound_at: '2026-12-03T09:00:00+00:00',
          },
        });
      }
      return jsonResponse({});
    });

    renderDialog();

    expect(await screen.findByText('已绑定账号')).toBeTruthy();
    expect(screen.getByText('Bob 的号')).toBeTruthy();
    expect(screen.getByText('uid-existing')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '授权 WorkBuddy 账号' })).toBeNull();
  });

  it('解绑：确认后调用后端，回到未绑定形态', async () => {
    const fetchMock = stubFetch((url, init) => {
      if (url.includes('/binding/unbind')) {
        expect(init?.method).toBe('POST');
        return jsonResponse({ ok: true, removed: true });
      }
      if (url.includes('/workbuddy/binding')) {
        return jsonResponse({
          bound: true,
          account: { uid: 'uid-1', nickname: 'Alice 的号', realm: 'cn' },
        });
      }
      return jsonResponse({});
    });

    renderDialog();
    fireEvent.click(await screen.findByRole('button', { name: '解绑' }));

    // 确认弹窗里的按钮与页脚同名，取最后一个（AlertDialog 在最上层）
    const buttons = await screen.findAllByRole('button', { name: '解绑' });
    fireEvent.click(buttons[buttons.length - 1]);

    expect(await screen.findByRole('button', { name: '授权 WorkBuddy 账号' })).toBeTruthy();
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([input]) => String(input).includes('/binding/unbind')),
      ).toBe(true),
    );
  });

  it('state 过期：给出重新获取', async () => {
    stubFetch((url) => {
      if (url.includes('/workbuddy/binding')) return jsonResponse({ bound: false });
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
    fireEvent.click(await screen.findByRole('button', { name: '授权 WorkBuddy 账号' }));

    expect(await screen.findByText(/授权链接已过期/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新获取' })).toBeTruthy();
  });
});

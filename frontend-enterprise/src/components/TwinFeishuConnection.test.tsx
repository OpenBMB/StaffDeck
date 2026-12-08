// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import TwinFeishuConnection, { type TwinFeishuStatus } from './TwinFeishuConnection';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('sets up personal document access before there is a twin or a bot binding', async () => {
  let configured = false;
  let setupCalls = 0;
  const calls: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    calls.push(path);
    let body: object;
    if (path.includes('/feishu/setup?')) {
      configured = ++setupCalls === 2;
      body = configured ? { status: 'configured' } : {
        status: 'pending_user', verification_url: 'https://open.feishu.cn/app/mock',
      };
    } else if (path.includes('/feishu/connect?')) {
      body = { verification_url: 'https://accounts.feishu.cn/device/mock' };
    } else if (path.includes('/feishu/confirm?')) {
      body = { connected: true, can_connect: true, name: '测试账号' };
    } else {
      body = { connected: false, can_connect: configured, code: configured ? undefined : 'FEISHU_AUTH_REQUIRED' };
    }
    return { ok: true, status: 200, text: async () => JSON.stringify(body) } as Response;
  }));

  function Creation() {
    const [status, setStatus] = useState<TwinFeishuStatus | null>(null);
    return <TwinFeishuConnection tenantId="tenant_demo" status={status} disabled={false} onStatus={setStatus} />;
  }

  const user = userEvent.setup();
  render(<I18nProvider><Creation /></I18nProvider>);
  await user.click(await screen.findByRole('button', { name: '开通个人连接' }));
  const openSetup = await screen.findByRole('link', { name: '在飞书完成开通' });
  expect(openSetup.getAttribute('href')).toBe('https://open.feishu.cn/app/mock');
  await user.click(screen.getByRole('button', { name: '我已开通' }));
  await user.click(await screen.findByRole('button', { name: '授权读取资料' }));
  await screen.findByRole('link', { name: '在飞书授权' });
  await user.click(screen.getByRole('button', { name: '我已授权' }));
  expect(await screen.findByText('已授权 · 测试账号')).toBeTruthy();
  expect(calls.every((path) => path.includes('/personal-twin/feishu') && !path.includes('agent_id='))).toBe(true);
  expect(screen.queryByRole('link', { name: '配置飞书应用' })).toBeNull();
});

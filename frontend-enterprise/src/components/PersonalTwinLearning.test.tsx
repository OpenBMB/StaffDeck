// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import PersonalTwinLearning from './PersonalTwinLearning';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('keeps manually specified links usable as a fallback', async () => {
  const link = 'https://example.feishu.cn/wiki/Abc12345';
  const submissions: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    let body: object = { connected: true, can_connect: true };
    if (String(input).includes('/personal-twin/prepare')) {
      submissions.push(JSON.parse(String(init?.body)));
      body = {
        profile: { focus: '交接工作', habits: '', review_with_owner: '' },
        sources: [{ kind: 'feishu', title: '交接手册', url: link }],
        workflows: [], skills: [], based_on: null,
      };
    }
    return { ok: true, status: 200, text: async () => JSON.stringify(body) } as Response;
  }));
  render(
    <I18nProvider>
      <PersonalTwinLearning saving={false} onCancel={vi.fn()} onConfirm={vi.fn()} />
    </I18nProvider>,
  );

  expect(screen.queryByRole('textbox', { name: '飞书文档链接' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '指定链接' }));
  const pasteBox = await screen.findByRole('textbox', { name: '飞书文档链接' });
  const read = screen.getByRole<HTMLButtonElement>('button', { name: '读取工作资料' });
  expect(read.disabled).toBe(true);
  expect(screen.getByText('添加飞书文档链接或上传文件后继续。')).toBeTruthy();
  expect(submissions).toEqual([]);

  fireEvent.change(pasteBox, { target: { value: 'https://example.org/doc' } });
  expect(read.disabled).toBe(true);
  expect(pasteBox.getAttribute('aria-invalid')).toBe('true');

  fireEvent.change(pasteBox, { target: { value: `${link}?from=copy\n${link}` } });
  expect(read.disabled).toBe(false);
  fireEvent.click(read);

  expect(await screen.findByRole('heading', { name: '核对分身学到的内容' })).toBeTruthy();
  expect(submissions).toHaveLength(1);
  expect(submissions[0]).toMatchObject({ files: [], feishu_urls: [link] });
});

it('starts automatic discovery once the user grants search access, without a pasted link', async () => {
  const requests: string[] = [];
  const submissions: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    requests.push(path);
    let body: object = { connected: true, can_connect: true, can_discover: false };
    if (path.includes('/feishu/connect?')) {
      body = { verification_url: 'https://accounts.feishu.cn/device/mock' };
    } else if (path.includes('/feishu/confirm?')) {
      body = { connected: true, can_connect: true, can_discover: true };
    } else if (path.includes('/personal-twin/prepare')) {
      submissions.push(JSON.parse(String(init?.body)));
      body = {
        profile: { focus: '交接工作', habits: '', review_with_owner: '' },
        sources: [{ kind: 'feishu', title: '最近的交接手册', url: 'https://example.feishu.cn/wiki/Abc12345' }],
        workflows: [], skills: [], based_on: null, discover_feishu: true, auto_sync_cloud: true,
      };
    }
    return { ok: true, status: 200, text: async () => JSON.stringify(body) } as Response;
  }));
  render(<I18nProvider><PersonalTwinLearning saving={false} onCancel={vi.fn()} onConfirm={vi.fn()} /></I18nProvider>);
  const authorize = await screen.findByRole('button', { name: '授权查找并学习' });
  expect(screen.getByText('待授权查找')).toBeTruthy();
  fireEvent.click(authorize);
  await screen.findByRole('link', { name: '在飞书授权' });
  expect(submissions).toEqual([]);
  expect(requests.some((path) => path.includes('discover_documents=true'))).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: '我已授权' }));
  expect(await screen.findByRole('heading', { name: '核对分身学到的内容' })).toBeTruthy();
  expect(submissions).toHaveLength(1);
  expect(submissions[0]).toMatchObject({ discover_feishu: true, auto_sync_cloud: true, feishu_urls: [] });
});

it('reads DingTalk automatically after authorization and enables sync without any pasted link', async () => {
  const authUrl = 'https://login.dingtalk.com/oauth2/device/verify.htm?user_code=TEST';
  const permissionUrl = 'https://login.dingtalk.com/fe/old#personalAuthorization';
  const submissions: unknown[] = [];
  let pending = false;
  let authorized = false;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    let status = 200;
    let body: object = { connected: false, can_connect: true };
    if (path.includes('/dingtalk/connect?')) {
      pending = true;
      body = { verification_url: authUrl };
    } else if (path.includes('/dingtalk?')) {
      body = {
        connected: authorized, can_connect: true, can_discover: authorized,
        verification_url: pending && !authorized ? authUrl : null,
      };
    } else if (path.includes('/personal-twin/prepare')) {
      submissions.push(JSON.parse(String(init?.body)));
      if (submissions.length === 1) {
        status = 422;
        body = { detail: {
          code: 'DINGTALK_DOCUMENT_AUTH_REQUIRED', message: '请在钉钉授权查找和读取云文档。',
          verification_url: permissionUrl,
        } };
      } else {
        body = {
          profile: { focus: '数据交接', habits: '先核对口径', review_with_owner: '' },
          sources: [{ kind: 'dingtalk', title: '验收资料', url: 'https://alidocs.dingtalk.com/i/nodes/QAFixture123' }],
          workflows: [], skills: [], based_on: null, cloud_provider: 'dingtalk', auto_sync_cloud: true,
        };
      }
    }
    return { ok: status === 200, status, text: async () => JSON.stringify(body) } as Response;
  }));
  render(<I18nProvider><PersonalTwinLearning saving={false} onCancel={vi.fn()} onConfirm={vi.fn()} /></I18nProvider>);
  fireEvent.click(screen.getByRole('radio', { name: '钉钉' }));
  expect(screen.queryByRole('button', { name: '指定链接' })).toBeNull();
  fireEvent.click(await screen.findByRole('button', { name: '连接钉钉并学习' }));
  expect((await screen.findByRole('link', { name: '在钉钉授权' })).getAttribute('href')).toBe(authUrl);
  expect(submissions).toEqual([]);

  authorized = true;
  fireEvent.click(screen.getByRole('button', { name: '我已授权' }));
  expect((await screen.findByRole('link', { name: '在钉钉允许读取文档' })).getAttribute('href'))
    .toBe(permissionUrl);
  fireEvent.click(screen.getByRole('button', { name: '继续读取' }));
  expect(await screen.findByRole('heading', { name: '核对分身学到的内容' })).toBeTruthy();
  expect(submissions).toHaveLength(2);
  expect(submissions[1]).toMatchObject({ cloud_provider: 'dingtalk', auto_sync_cloud: true, feishu_urls: [] });
  expect(screen.getByRole('switch', { name: '自动学习钉钉更新' }).getAttribute('aria-checked')).toBe('true');
});

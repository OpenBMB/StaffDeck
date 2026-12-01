// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { EnterpriseAuthUser } from '@/auth';
import { I18nProvider } from '@/i18n';

import OpenPlatformPage from './OpenPlatformPage';
import { PROMO_ENTRY_URL } from '@/components/openPlatform/PlazaPromoEntry';

/**
 * 开放广场顶部的引流入口。
 *
 * 它挂在分类胶囊栏右侧的空档里（toolbar 内、activeKind 判断之外），
 * 所以「全部」tab 与各模块 tab 都必须出现——这是最容易在后续重构里
 * 被顺手塞进条件分支的东西，用两条用例把它钉住。
 */

const admin: EnterpriseAuthUser = {
  id: 'user-admin',
  username: 'admin',
  tenant_id: 'tenant_demo',
  role: 'admin',
};

const overallAgent = {
  id: 'agent_tenant_demo_overall',
  tenant_id: 'tenant_demo',
  name: '整体智能体',
  is_overall: true,
  status: 'active',
  metadata: {},
  resources: [],
  created_at: '2026-08-01T00:00:00Z',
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

function renderAt(path: string) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/enterprise/agents')) return jsonResponse([overallAgent]);
      if (url.includes('/api/enterprise/general-skills')) return jsonResponse([]);
      if (url.includes('/api/enterprise/plaza-hot')) {
        return jsonResponse({ items: [], generated_at: '2026-12-01T00:00:00Z' });
      }
      return jsonResponse({});
    }),
  );

  render(
    <I18nProvider>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            path="/enterprise/platform/:kind"
            element={<OpenPlatformPage currentUser={admin} isAdmin />}
          />
        </Routes>
      </MemoryRouter>
    </I18nProvider>,
  );
}

beforeEach(() => {
  if (!window.matchMedia) {
    window.matchMedia = ((query: string) => ({
      matches: false, media: query, onchange: null,
      addEventListener: () => {}, removeEventListener: () => {},
      addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false,
    })) as typeof window.matchMedia;
  }
  if (!Element.prototype.hasPointerCapture) Element.prototype.hasPointerCapture = () => false;
  if (!Element.prototype.releasePointerCapture) Element.prototype.releasePointerCapture = () => {};
  if (!Element.prototype.scrollIntoView) Element.prototype.scrollIntoView = () => {};
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  vi.restoreAllMocks();
});

describe('开放广场引流入口', () => {
  it('每个 tab 都渲染，且指向内网体验页、新窗口打开', async () => {
    renderAt('/enterprise/platform/general-skills');

    const link = await screen.findByTestId('plaza-promo-entry');
    expect(link.tagName).toBe('A');
    expect(link.getAttribute('href')).toBe(PROMO_ENTRY_URL);
    expect(link.getAttribute('target')).toBe('_blank');
    // 站外链接必须带 noreferrer，避免把内网地址通过 Referer 泄漏给目标页。
    expect(link.getAttribute('rel')).toContain('noopener');
    expect(link.getAttribute('rel')).toContain('noreferrer');
    expect(link.textContent).toContain('火爆');
    expect(link.textContent).toContain('Mystique');
  });

  it('品牌图标走 Mystique 的 mark，且在该深色条里被反成白色', async () => {
    renderAt('/enterprise/platform/general-skills');

    const link = await screen.findByTestId('plaza-promo-entry');
    const mark = link.querySelector('img');
    expect(mark).not.toBeNull();
    // 图标是从 mystique 项目拷过来的副本，换图只替换这一个文件。
    expect(mark?.getAttribute('src')).toBe('/mystique-mark.png');
    // 源图是纯黑透明底，深色条上必须反白，否则等于没有图标。
    expect(mark?.className).toContain('invert');
    // 纯装饰：紧挨着已有文字，读屏不该再念一次品牌名。
    expect(mark?.getAttribute('alt')).toBe('');
    expect(mark?.getAttribute('aria-hidden')).toBe('true');
  });

  it('「全部」tab 同样渲染（不在 activeKind 的条件分支里）', async () => {
    renderAt('/enterprise/platform/all');

    const link = await screen.findByTestId('plaza-promo-entry');
    expect(link.getAttribute('href')).toBe(PROMO_ENTRY_URL);
  });

  it('每个 tab 只出现一个入口（不会随 tab 切换重复挂载）', async () => {
    renderAt('/enterprise/platform/general-skills');

    await screen.findByTestId('plaza-promo-entry');
    expect(screen.getAllByTestId('plaza-promo-entry')).toHaveLength(1);
  });
});
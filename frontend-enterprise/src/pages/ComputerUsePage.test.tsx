// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import { checkComputerUsePermissions, getComputerUseStatus } from '@/lib/computer-use';

import ComputerUsePage from './ComputerUsePage';

vi.mock('@/components/AppHeader', () => ({ default: () => null }));
vi.mock('@/lib/computer-use', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/computer-use')>(),
  checkComputerUsePermissions: vi.fn(),
  getComputerUseStatus: vi.fn(),
}));

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function renderPage() {
  render(
    <I18nProvider>
      <MemoryRouter>
        <ComputerUsePage
          currentUser={{ id: 'admin', tenant_id: 'tenant_demo', username: 'admin', role: 'admin' }}
          onLogout={vi.fn()}
        />
      </MemoryRouter>
    </I18nProvider>,
  );
  return userEvent.setup();
}

it.each(['not_installed', 'installation_incomplete'] as const)(
  'offers a setup recheck when the app reports %s',
  async (reason) => {
    vi.mocked(getComputerUseStatus)
      .mockResolvedValueOnce({ available: false, reason })
      .mockResolvedValueOnce({ available: true, platform: 'win32' });
    const user = renderPage();

    const recheck = await screen.findByRole('button', { name: '重新检测' });
    expect(screen.queryByRole('button', { name: /下载/ })).toBeNull();
    await user.click(recheck);
    await screen.findByRole('link', { name: '在对话中使用' });
  },
);

it('takes an installed Mac directly to permission setup', async () => {
  vi.mocked(getComputerUseStatus).mockResolvedValue({ available: true, platform: 'darwin' });
  vi.mocked(checkComputerUsePermissions)
    .mockResolvedValueOnce({
      state: 'permissions_required',
      permissions: { accessibility: false, screen_recording: true },
    })
    .mockResolvedValueOnce({
      state: 'ready',
      permissions: { accessibility: true, screen_recording: true },
    });
  const user = renderPage();

  await screen.findByText('电脑工具已随 StaffDeck 安装');
  expect(screen.queryByRole('button', { name: '下载 StaffDeck 安装包' })).toBeNull();
  await user.click(screen.getByRole('button', { name: '检查配置' }));
  await screen.findByText('需要配置系统权限');
  expect(screen.queryByRole('button', { name: '下载 StaffDeck 安装包' })).toBeNull();
  await user.click(screen.getByRole('button', { name: '检查配置' }));
  await screen.findByRole('link', { name: '在对话中使用' });
  expect(screen.queryByRole('button', { name: '下载 StaffDeck 安装包' })).toBeNull();
});

it('offers a configuration retry if the installed helper will not start', async () => {
  vi.mocked(getComputerUseStatus).mockResolvedValue({ available: true, platform: 'darwin' });
  vi.mocked(checkComputerUsePermissions).mockResolvedValue({ state: 'helper_unavailable' });
  const user = renderPage();

  await user.click(await screen.findByRole('button', { name: '检查配置' }));
  expect((await screen.findByRole('alert')).textContent).toContain('无法启动桌面助手');
  expect(screen.getByRole('button', { name: '检查配置' })).toBeDefined();
});

it('offers a status recheck when the StaffDeck service cannot be reached', async () => {
  vi.mocked(getComputerUseStatus).mockRejectedValue(new Error('Offline'));
  renderPage();

  await screen.findByText('无法连接 StaffDeck 服务');
  expect(screen.getByRole('button', { name: '重新检测' })).toBeDefined();
});

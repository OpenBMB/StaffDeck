// @vitest-environment jsdom

import { cleanup, render, screen, within } from '@testing-library/react';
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
  vi.unstubAllEnvs();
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

it.each(['not_installed', 'installation_incomplete', 'local_only'] as const)(
  'leads with downloading the desktop app when setup reports %s',
  async (reason) => {
    vi.mocked(getComputerUseStatus).mockResolvedValue({ available: false, reason });
    const user = renderPage();
    const download = await screen.findByRole('button', { name: '下载桌面版' });
    expect(download.classList.contains('computer-use-launch-button')).toBe(true);

    await user.click(download);
    const dialog = screen.getByRole('dialog', { name: '下载 StaffDeck 桌面版' });
    expect(within(dialog).getByRole('link', { name: '查看桌面版发布' }).getAttribute('href'))
      .toBe('https://github.com/OpenBMB/StaffDeck/releases');
  },
);

it('offers the configured preview installers while Mac permissions are pending', async () => {
  vi.stubEnv('VITE_COMPUTER_USE_MACOS_ARM64_INSTALLER', '/downloads/staffdeck.dmg');
  vi.stubEnv('VITE_COMPUTER_USE_WINDOWS_X64_PREVIEW', 'https://github.com/OpenBMB/StaffDeck/actions/runs/123/artifacts/456');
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

  expect((await screen.findByRole('button', { name: '检查配置' })).classList.contains('computer-use-launch-button')).toBe(true);
  const download = screen.getByRole('button', { name: '下载桌面版' });
  expect(download.classList.contains('computer-use-launch-button')).toBe(false);
  await user.click(download);
  const dialog = screen.getByRole('dialog', { name: '下载 StaffDeck 桌面版' });
  const localPackage = within(dialog).getByRole('link', { name: /macOS · Apple 芯片/ });
  expect(localPackage.getAttribute('href')).toBe('/downloads/staffdeck.dmg');
  expect(localPackage.getAttribute('download')).toBe('StaffDeck-macos-arm64.dmg');
  expect(within(dialog).getByRole('link', { name: /Windows · x64/ }).getAttribute('href'))
    .toBe('https://github.com/OpenBMB/StaffDeck/actions/runs/123/artifacts/456');
  await user.keyboard('{Escape}');
  expect(screen.queryByRole('dialog')).toBeNull();

  await user.click(screen.getByRole('button', { name: '检查配置' }));
  await screen.findByText('需要配置系统权限');
  expect(screen.getByRole('button', { name: '下载桌面版' })).toBeDefined();
  await user.click(screen.getByRole('button', { name: '检查配置' }));
  await screen.findByRole('link', { name: '在对话中使用' });
  expect(screen.queryByRole('button', { name: '下载桌面版' })).toBeNull();
});

it('still exposes downloads when the StaffDeck service cannot be reached', async () => {
  vi.mocked(getComputerUseStatus).mockRejectedValue(new Error('Offline'));
  renderPage();

  await screen.findByText('无法连接 StaffDeck 服务');
  expect(screen.getByRole('button', { name: '重新检测' })).toBeDefined();
  expect(screen.getByRole('button', { name: '下载桌面版' })).toBeDefined();
});

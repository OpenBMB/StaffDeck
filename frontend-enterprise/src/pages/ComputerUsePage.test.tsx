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

it.each(['not_installed', 'installation_incomplete'] as const)(
  'leads with the StaffDeck installer when setup reports %s',
  async (reason) => {
    vi.mocked(getComputerUseStatus).mockResolvedValue({ available: false, reason });
    const user = renderPage();
    const download = await screen.findByRole('button', { name: '下载 StaffDeck 安装包' });
    expect(download.classList.contains('computer-use-launch-button')).toBe(true);

    await user.click(download);
    const dialog = screen.getByRole('dialog', { name: '下载 StaffDeck 安装包' });
    expect(within(dialog).getByText('Computer Use 随支持该功能的 StaffDeck 版本一起安装。')).toBeDefined();
    expect(within(dialog).getByRole('link', { name: '查看 StaffDeck 发布说明' }).getAttribute('href'))
      .toBe('https://github.com/OpenBMB/StaffDeck/releases');
  },
);

it('offers full StaffDeck preview installers when the tool is missing', async () => {
  vi.stubEnv('VITE_COMPUTER_USE_MACOS_ARM64_INSTALLER', '/downloads/staffdeck.dmg');
  vi.stubEnv('VITE_COMPUTER_USE_WINDOWS_X64_PREVIEW', 'https://github.com/OpenBMB/StaffDeck/actions/runs/123/artifacts/456');
  vi.mocked(getComputerUseStatus).mockResolvedValue({ available: false, reason: 'not_installed' });
  const user = renderPage();

  await user.click(await screen.findByRole('button', { name: '下载 StaffDeck 安装包' }));
  const dialog = screen.getByRole('dialog', { name: '下载 StaffDeck 安装包' });
  const localPackage = within(dialog).getByRole('link', { name: /macOS · Apple 芯片/ });
  expect(localPackage.getAttribute('href')).toBe('/downloads/staffdeck.dmg');
  expect(localPackage.getAttribute('download')).toBe('StaffDeck-macos-arm64.dmg');
  expect(within(dialog).getByRole('link', { name: /Windows · x64/ }).getAttribute('href'))
    .toBe('https://github.com/OpenBMB/StaffDeck/actions/runs/123/artifacts/456');
  await user.keyboard('{Escape}');
  expect(screen.queryByRole('dialog')).toBeNull();
});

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

it('keeps the full installer available if the installed helper will not start', async () => {
  vi.mocked(getComputerUseStatus).mockResolvedValue({ available: true, platform: 'darwin' });
  vi.mocked(checkComputerUsePermissions).mockResolvedValue({ state: 'helper_unavailable' });
  const user = renderPage();

  await user.click(await screen.findByRole('button', { name: '检查配置' }));
  const download = await screen.findByRole('button', { name: '下载 StaffDeck 安装包' });
  expect(download.classList.contains('computer-use-launch-button')).toBe(false);
});

it('still exposes downloads when the StaffDeck service cannot be reached', async () => {
  vi.mocked(getComputerUseStatus).mockRejectedValue(new Error('Offline'));
  renderPage();

  await screen.findByText('无法连接 StaffDeck 服务');
  expect(screen.getByRole('button', { name: '重新检测' })).toBeDefined();
  expect(screen.getByRole('button', { name: '下载 StaffDeck 安装包' })).toBeDefined();
});

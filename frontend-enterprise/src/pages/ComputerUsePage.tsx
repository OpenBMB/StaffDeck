import { ArrowLeft, ArrowRight, Camera, Download, Keyboard, Monitor, MousePointer2, RefreshCw } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';

import type { EnterpriseAuthUser } from '@/auth';
import AppHeader from '@/components/AppHeader';
import { Button } from '@/components/ui/button';
import { EnterpriseRoute } from '@/enums/routes';
import { useI18n } from '@/i18n';
import {
  checkComputerUsePermissions,
  COMPUTER_USE_CATALOG_ENTRY,
  getComputerUseStatus,
  MAC_COMPUTER_USE_PERMISSIONS,
  type ComputerUsePermissionCheck,
  type ComputerUseSetupIssue,
  type ComputerUseStatus,
} from '@/lib/computer-use';
import { cn } from '@/lib/utils';

import ComputerUseSetupGuide, { computerUsePermissionLabel } from './ComputerUseSetupGuide';
import './computer-use.css';

const RELEASES_URL = 'https://github.com/OpenBMB/StaffDeck/releases';
const MAC_PREVIEW_INSTALLER = import.meta.env.VITE_COMPUTER_USE_MACOS_ARM64_INSTALLER;

const SETUP_ISSUES: Record<ComputerUseSetupIssue, { title: string; detail: string }> = {
  local_only: {
    title: '请从本机桌面版打开',
    detail: '当前页面连的是远程服务。在要操作的电脑上安装并打开 StaffDeck 桌面版，然后进入工具广场。',
  },
  not_installed: {
    title: '还没有安装桌面工具',
    detail: '安装带有 StaffDeck Computer Use 的桌面版。启动应用后，从应用中打开工具广场。',
  },
  installation_incomplete: {
    title: '桌面工具文件不完整',
    detail: '请重新安装带有 StaffDeck Computer Use 的桌面版，然后重启应用。',
  },
  unsupported_platform: {
    title: '当前系统不支持电脑操作',
    detail: '请在 macOS、Windows 或使用 X11 的 Linux 电脑上打开 StaffDeck 桌面版。',
  },
  macos_version: {
    title: '需要 macOS 14 或更新版本',
    detail: '更新 macOS 后，再启动 StaffDeck 桌面版并检查配置。',
  },
  x11_required: {
    title: '需要在 X11 桌面会话中启动',
    detail: '退出当前桌面会话，在登录界面选择 X11 或 Xorg，再打开 StaffDeck。',
  },
};

const INSTALL_ISSUES = new Set<ComputerUseSetupIssue>([
  'local_only', 'not_installed', 'installation_incomplete', 'unsupported_platform',
]);

const CHECK_ERRORS = {
  desktop_unavailable: '无法访问桌面会话。请解锁 Mac，回到桌面后重新检查。',
  helper_unavailable: '无法启动桌面助手。请退出并重新打开 StaffDeck，再检查一次。',
  helper_timeout: '等待桌面助手响应超时。保持 Mac 桌面解锁，再点「检查配置」。',
} as const;

export default function ComputerUsePage({
  currentUser,
  onLogout,
}: {
  currentUser: EnterpriseAuthUser;
  onLogout: () => void;
}) {
  const { t } = useI18n();
  const [setup, setSetup] = useState<ComputerUseStatus | null>(null);
  const [statusFailed, setStatusFailed] = useState(false);
  const [statusAttempt, setStatusAttempt] = useState(0);
  const [permissionCheck, setPermissionCheck] = useState<ComputerUsePermissionCheck | null>(null);
  const [checkingPermissions, setCheckingPermissions] = useState(false);

  useEffect(() => {
    let active = true;
    void getComputerUseStatus({ includeHelperDirectory: true }).then((status) => {
      if (active) setSetup(status);
    }).catch(() => {
      if (active) setStatusFailed(true);
    });
    return () => { active = false; };
  }, [statusAttempt]);

  function refreshStatus() {
    setSetup(null);
    setStatusFailed(false);
    setPermissionCheck(null);
    setStatusAttempt((attempt) => attempt + 1);
  }

  async function checkPermissions() {
    setCheckingPermissions(true);
    try {
      const result = await checkComputerUsePermissions();
      setPermissionCheck(result);
      if ('permissions' in result) {
        setSetup((current) => current && { ...current, helper_directory: result.helper_directory });
      }
    } catch {
      setPermissionCheck({ state: 'helper_unavailable' });
    } finally {
      setCheckingPermissions(false);
    }
  }

  const available = setup?.available === true;
  const issue = setup && !available ? setup.reason ?? 'not_installed' : undefined;
  const mac = available && setup.platform === 'darwin';
  const ready = available && (!mac || permissionCheck?.state === 'ready');
  const permissions = permissionCheck && 'permissions' in permissionCheck
    ? permissionCheck.permissions
    : undefined;
  const diagnostic = permissionCheck && !('permissions' in permissionCheck)
    ? t(CHECK_ERRORS[permissionCheck.state])
    : null;
  const showInstall = issue && INSTALL_ISSUES.has(issue);

  const statusLabel = statusFailed
    ? t('无法连接 StaffDeck 服务')
    : issue
      ? t(SETUP_ISSUES[issue].title)
      : ready
        ? t(mac ? '桌面工具已就绪' : '已检测到桌面组件')
        : checkingPermissions
          ? t('正在检查配置')
          : permissionCheck
            ? t(diagnostic ? '配置检查失败' : '需要配置系统权限')
            : t(mac ? '已检测到桌面组件' : '正在检测桌面工具');

  return (
    <div className="min-h-full px-8 py-8 max-[900px]:px-4">
      <AppHeader title={t('工具广场')} userName={currentUser.username} onLogout={onLogout} />
      <main className="computer-use-layout mx-auto mt-6 w-full max-w-[1100px]">
        <Link to="/enterprise/platform/tools" className="mb-4 inline-flex min-h-8 items-center gap-2 rounded text-sm font-medium text-[#52627a] hover:text-[#16243a] focus-visible:outline-2 focus-visible:outline-offset-4">
          <ArrowLeft size={16} aria-hidden="true" />
          {t('返回工具广场')}
        </Link>

        <div className="computer-use-surface">
          <section className="computer-use-hero" aria-labelledby="computer-use-title">
            <div className="computer-use-hero-copy">
              <p className="computer-use-eyebrow">
                <Monitor size={15} aria-hidden="true" />
                {t(COMPUTER_USE_CATALOG_ENTRY.meta)}
              </p>
              <h1 id="computer-use-title">StaffDeck<br />Computer Use</h1>
              <p className="computer-use-intro">{t('让数字员工在本机查看应用窗口、点击控件和输入文字。')}</p>
              <div className="computer-use-launch">
                {ready && (
                  <Button asChild className="computer-use-launch-button">
                    <Link to={EnterpriseRoute.Chat} state={{ composerTool: COMPUTER_USE_CATALOG_ENTRY.id }}>
                      {t('在对话中使用')}<ArrowRight size={16} aria-hidden="true" />
                    </Link>
                  </Button>
                )}
                {mac && !ready && (
                  <Button type="button" className="computer-use-launch-button" disabled={checkingPermissions} onClick={() => void checkPermissions()}>
                    {t(checkingPermissions ? '正在检查配置' : '检查配置')}
                    <RefreshCw size={15} className={checkingPermissions ? 'animate-spin' : undefined} aria-hidden="true" />
                  </Button>
                )}
                {showInstall && (
                  <Button asChild className="computer-use-launch-button">
                    {MAC_PREVIEW_INSTALLER ? (
                      <a href={MAC_PREVIEW_INSTALLER} download>
                        {t('下载 Mac 预览安装包（Apple 芯片）')}<Download size={15} aria-hidden="true" />
                      </a>
                    ) : (
                      <a href={RELEASES_URL} target="_blank" rel="noreferrer">
                        {t('查看桌面版发布')}<ArrowRight size={16} aria-hidden="true" />
                      </a>
                    )}
                  </Button>
                )}
                {(statusFailed || (issue && !showInstall)) && (
                  <Button type="button" className="computer-use-launch-button" onClick={refreshStatus}>
                    {t('重新检测')}<RefreshCw size={15} aria-hidden="true" />
                  </Button>
                )}
                <ComputerUseSetupGuide
                  setup={setup}
                  permissions={permissions}
                  statusLabel={statusLabel}
                  diagnostic={diagnostic}
                  busy={checkingPermissions || (!setup && !statusFailed)}
                  onCheck={mac ? () => void checkPermissions() : refreshStatus}
                />
                <span className="computer-use-status" role="status">
                  <span className={cn(
                    'computer-use-status-dot',
                    ready && 'is-ready',
                    (issue || statusFailed || (mac && !ready)) && 'needs-setup',
                  )} aria-hidden="true" />
                  {statusLabel}
                </span>
              </div>
            </div>

            <div className="computer-use-stage" aria-hidden="true">
              <div className="computer-use-window-back" />
              <div className="computer-use-window">
                <div className="computer-use-window-bar"><i /><i /><i /></div>
                <div className="computer-use-window-body">
                  <div className="computer-use-window-nav"><i /><i /><i /></div>
                  <div className="computer-use-window-content">
                    <div className="computer-use-window-rule" />
                    <div className="computer-use-window-rule is-short" />
                    <div className="computer-use-window-target"><MousePointer2 size={22} /></div>
                  </div>
                </div>
              </div>
              <div className="computer-use-stage-key"><Keyboard size={19} /></div>
              <div className="computer-use-stage-camera"><Camera size={20} /></div>
            </div>
          </section>

          {(statusFailed || issue || (mac && !ready)) && (
            <div className="computer-use-setup">
              {statusFailed && <p role="alert">{t('确认 StaffDeck 正在运行，然后重新检测。')}</p>}
              {issue && (
                <>
                  <p className="max-w-[72ch] leading-relaxed">{t(SETUP_ISSUES[issue].detail)}</p>
                  {showInstall && MAC_PREVIEW_INSTALLER && (
                    <p>{t('使用 Mac 预览包时，打开 DMG 并将 StaffDeck 拖入「应用程序」。')}</p>
                  )}
                  {showInstall && (
                    <div className="computer-use-setup-actions">
                      <Button type="button" variant="outline" onClick={refreshStatus}>{t('重新检测')}</Button>
                      {MAC_PREVIEW_INSTALLER && (
                        <Button asChild variant="ghost">
                          <a href={RELEASES_URL} target="_blank" rel="noreferrer">{t('查看桌面版发布')}</a>
                        </Button>
                      )}
                    </div>
                  )}
                </>
              )}
              {mac && !ready && (
                <>
                  <div className="computer-use-permissions">
                    <h2>{t('配置 Mac 系统权限')}</h2>
                    <dl>
                      {MAC_COMPUTER_USE_PERMISSIONS.map(([key, label]) => {
                        const granted = permissions?.[key];
                        return (
                          <div key={key}>
                            <dt>{t(label)}</dt>
                            <dd className={cn(granted === true && 'is-granted', granted === false && 'needs-setup')}>
                              {t(computerUsePermissionLabel(granted))}
                            </dd>
                          </div>
                        );
                      })}
                    </dl>
                  </div>
                  {diagnostic && <p role="alert" className="computer-use-setup-note">{diagnostic}</p>}
                  {permissionCheck?.state === 'permissions_required' && (
                    <p className="computer-use-setup-note">
                      {t('按设置教程补齐权限。如果系统开关已打开，请按教程重新添加当前助手，再检查配置。')}
                    </p>
                  )}
                </>
              )}
            </div>
          )}
        </div>
      </main>
    </div>
  );
}

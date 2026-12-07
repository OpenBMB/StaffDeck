import { BookOpen, Check, Copy, RefreshCw, X } from 'lucide-react';
import { useState, type ReactNode } from 'react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';
import { useI18n } from '@/i18n';
import {
  MAC_COMPUTER_USE_PERMISSIONS,
  type ComputerUseStatus,
  type MacComputerUsePermissions,
} from '@/lib/computer-use';
import { cn } from '@/lib/utils';

function tutorialPlatform(platform: ComputerUseStatus['platform']) {
  if (platform === 'darwin' || platform === 'win32' || platform === 'linux') return platform;
  const userAgent = globalThis.navigator?.userAgent ?? '';
  if (userAgent.includes('Macintosh') && !userAgent.includes('Mobile/')) return 'darwin';
  if (userAgent.includes('Windows')) return 'win32';
  if (userAgent.includes('Linux') && !userAgent.includes('Android')) return 'linux';
}

function GuideStep({
  number,
  title,
  status,
  children,
}: {
  number: number;
  title: string;
  status?: ReactNode;
  children: ReactNode;
}) {
  return (
    <li className="grid grid-cols-[28px_minmax(0,1fr)] gap-3 py-3.5 first:pt-0">
      <span className="grid size-7 place-items-center rounded-full bg-[#fae8d4] text-xs font-semibold text-[#654121]" aria-hidden="true">
        {number}
      </span>
      <div className="min-w-0 space-y-2">
        <div className="flex min-h-7 flex-wrap items-center gap-x-2.5 gap-y-1">
          <h3 className="text-sm font-semibold text-[#192c46]">{title}</h3>
          {status}
        </div>
        {children}
      </div>
    </li>
  );
}

const MAC_PERMISSION_STEPS = {
  accessibility: {
    title: '开启辅助功能',
    instruction: '找到当前的 StaffDeck Computer Use，打开开关。如果列表里没有它，点底部的＋，按上一步添加。系统要求时，用 Touch ID 或 Mac 登录密码验证。',
  },
  screen_recording: {
    title: '开启录屏与系统录音',
    instruction: '在「录屏与系统录音」列表中打开当前助手的开关。如果没有这份助手，用该列表底部的＋添加。系统提示退出并重新打开时，按提示操作。',
  },
} as const;

const SETUP_PLATFORMS = [
  { id: 'darwin', label: 'macOS', title: 'Mac 设置教程' },
  { id: 'win32', label: 'Windows', title: 'Windows 设置教程' },
  { id: 'linux', label: 'Linux', title: 'Linux 设置教程' },
] as const;

export function computerUsePermissionLabel(granted: boolean | undefined) {
  if (granted === undefined) return '待检查';
  return granted ? '已开启' : '未开启';
}

export default function ComputerUseSetupGuide({
  setup,
  permissions,
  statusLabel,
  diagnostic,
  busy,
  onCheck,
}: {
  setup: ComputerUseStatus | null;
  permissions: MacComputerUsePermissions | undefined;
  statusLabel: string;
  diagnostic: string | null;
  busy: boolean;
  onCheck: () => void;
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const [selectedPlatform, setSelectedPlatform] = useState<ComputerUseStatus['platform']>();
  const localPlatform = tutorialPlatform(setup?.platform);
  const platform = SETUP_PLATFORMS.find(({ id }) => id === (selectedPlatform ?? localPlatform))
    ?? SETUP_PLATFORMS[0];
  const mac = platform.id === 'darwin';
  const viewingLocalPlatform = platform.id === localPlatform;
  const canCheckPermissions = viewingLocalPlatform && mac && setup?.available;
  const directory = viewingLocalPlatform && mac ? setup?.helper_directory : undefined;
  const localPermissions = viewingLocalPlatform && mac ? permissions : undefined;

  async function copyDirectory() {
    if (!directory) return;
    try {
      await navigator.clipboard.writeText(directory);
      setCopyState('copied');
    } catch {
      setCopyState('failed');
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        setOpen(nextOpen);
        if (nextOpen) {
          setCopyState('idle');
          setSelectedPlatform(undefined);
        }
      }}
    >
      <DialogTrigger asChild>
        <Button type="button" variant="outline" className="computer-use-secondary-action">
          <BookOpen size={16} aria-hidden="true" />
          {t('设置教程')}
        </Button>
      </DialogTrigger>
      <DialogContent
        showCloseButton={false}
        onEscapeKeyDown={() => setOpen(false)}
        className="flex max-h-[calc(100dvh-24px)] max-w-[calc(100%-24px)] flex-col gap-0 overflow-hidden rounded-2xl bg-white p-0 text-[#40536d] sm:max-w-[690px]"
      >
        <header className="relative shrink-0 bg-[#142136] px-5 pt-5 pb-4 text-white sm:px-6">
          <div className="flex items-center gap-3 pr-9">
            <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-[#ffca91] text-[#243048]" aria-hidden="true">
              <BookOpen size={20} />
            </span>
            <div>
              <DialogTitle className="text-lg font-semibold text-white">
                {t(platform.title)}
              </DialogTitle>
              <DialogDescription className="mt-1 text-xs leading-relaxed text-[#b8c9df]">
                {t(mac ? '为当前的 StaffDeck Computer Use 助手配置权限。' : '在要操作的电脑上安装并打开 StaffDeck。')}
              </DialogDescription>
            </div>
          </div>
          <DialogClose asChild>
            <Button type="button" variant="ghost" size="icon" aria-label={t('关闭')} className="absolute top-3.5 right-3.5 text-[#d5e0ef] hover:bg-white/10 hover:text-white focus-visible:outline-2 focus-visible:outline-[#ffca91]">
              <X size={18} aria-hidden="true" />
            </Button>
          </DialogClose>
        </header>

        <div className="flex shrink-0 flex-wrap gap-1.5 border-b border-[#e1eaf5] bg-[#f5f8fc] px-5 py-2.5 sm:px-6" role="group" aria-label={t('查看不同操作系统的设置步骤')}>
          {SETUP_PLATFORMS.map((item) => (
            <button
              type="button"
              key={item.id}
              aria-pressed={platform.id === item.id}
              onClick={() => setSelectedPlatform(item.id)}
              className={cn(
                'rounded-[8px] px-3 py-1.5 text-xs font-medium focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#385d88]',
                platform.id === item.id ? 'bg-[#20344f] text-white' : 'text-[#496483] hover:bg-[#e7edf6]',
              )}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div key={platform.id} className="min-h-0 overflow-y-auto px-5 py-4 sm:px-6">
          {mac ? (
            <>
              <ol className="m-0 list-none divide-y divide-[#e5edf6] p-0 leading-relaxed">
                <GuideStep number={1} title={t('找到当前助手')}>
                  {directory ? (
                    <div className="space-y-2 rounded-[10px] border border-[#e1eaf5] bg-[#f3f7fc] p-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="text-xs font-medium text-[#344863]">{t('当前助手授权目录')}</span>
                        <Button type="button" variant="outline" size="sm" className="gap-1.5 text-[#233955]" onClick={() => void copyDirectory()}>
                          {copyState === 'copied' ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
                          {t(copyState === 'copied' ? '已复制助手目录' : '复制助手目录')}
                        </Button>
                      </div>
                      <code className="block select-all break-all text-xs text-[#334d70]">{directory}</code>
                      <p className="text-xs text-[#526887]">{t('这个目录对应当前安装的 StaffDeck 助手。')}</p>
                      {copyState !== 'idle' && (
                        <p role="status" className="text-xs text-[#526887]">
                          {t(copyState === 'failed' ? '请选中上方目录并手动复制。' : '目录已复制，可以粘贴到文件选择窗口。')}
                        </p>
                      )}
                    </div>
                  ) : (
                    <p>{t(canCheckPermissions
                      ? '先点下方的「检查配置」。当前助手启动后，这里会显示需要授权的目录。'
                      : '在要操作的 Mac 上打开 StaffDeck，进入本页检查配置，即可找到这台 Mac 的助手目录。')}</p>
                  )}
                  <p>{t('添加权限时，在文件选择窗口按 ⇧⌘G，粘贴助手目录并按回车。选中 StaffDeck Computer Use.app，再点「打开」。')}</p>
                </GuideStep>
                {MAC_COMPUTER_USE_PERMISSIONS.map(([key, label], index) => {
                  const step = MAC_PERMISSION_STEPS[key];
                  const granted = localPermissions?.[key];
                  return (
                    <GuideStep
                      key={key}
                      number={index + 2}
                      title={t(step.title)}
                      status={viewingLocalPlatform ? (
                        <span className={cn(
                          'rounded-full px-2 py-0.5 text-[11px] font-medium',
                          granted === true && 'bg-[#e6f2ee] text-[#265f50]',
                          granted === false && 'bg-[#fbedde] text-[#825022]',
                          granted === undefined && 'bg-[#edf2f9] text-[#465c7b]',
                        )}>
                          {t(computerUsePermissionLabel(granted))}
                        </span>
                      ) : undefined}
                    >
                      <p className="text-xs font-medium text-[#2f496c]">
                        {t('系统设置')} <span aria-hidden="true">›</span> {t('隐私与安全性')} <span aria-hidden="true">›</span> {t(label)}
                      </p>
                      <p>{t(step.instruction)}</p>
                    </GuideStep>
                  );
                })}
                <GuideStep number={4} title={t('回到 StaffDeck 复检')}>
                  <p>{t(canCheckPermissions
                    ? '点下面的「检查配置」。两项权限都开启后，回到工具页，点「在对话中使用」。'
                    : '在要操作的 Mac 上打开 StaffDeck。回到工具广场的 Computer Use 页面，点「检查配置」。')}</p>
                </GuideStep>
              </ol>
              <details className="rounded-[10px] border border-[#e1eaf5] bg-[#f7f9fd] px-3 py-2 text-sm">
                <summary className="cursor-pointer font-medium text-[#233955]">{t('系统里已开启，为什么检查不到？')}</summary>
                <p className="mt-2 leading-relaxed">{t('同名开关可能对应旧版助手的签名。确认这是已不再使用的旧条目后，选中它并点「－」。再从上面的当前运行目录用「＋」添加 StaffDeck Computer Use，打开开关后重新检查。只处理提示未开启的那项权限。')}</p>
              </details>
            </>
          ) : platform.id === 'win32' ? (
            <ol className="m-0 list-none divide-y divide-[#e5edf6] p-0 leading-relaxed">
              <GuideStep number={1} title={t('安装并启动 StaffDeck')}>
                <p>{t('在要操作的电脑上运行 StaffDeck Windows 安装程序。安装后登录 Windows 桌面，再从开始菜单打开 StaffDeck。')}</p>
              </GuideStep>
              <GuideStep number={2} title={t('打开目标窗口')}>
                <p>{t('打开要操作的应用，保持 Windows 桌面已解锁。到工具广场打开 Computer Use，再点「在对话中使用」。首次访问应用时，在对话里确认授权。')}</p>
              </GuideStep>
            </ol>
          ) : (
            <ol className="m-0 list-none divide-y divide-[#e5edf6] p-0 leading-relaxed">
              <GuideStep number={1} title={t('登录 X11 桌面')}>
                <p>{t('在 Linux 登录界面选择 X11 或 Xorg。可在桌面终端运行下面的命令确认，输出应是 x11。')}</p>
                <code className="block select-all rounded-lg bg-[#f1f5fb] px-3 py-2 text-xs text-[#334d70]">echo "$XDG_SESSION_TYPE"</code>
              </GuideStep>
              <GuideStep number={2} title={t('从这个桌面启动 StaffDeck')}>
                <p>{t('安装 StaffDeck 的 Linux 安装包，然后从同一个 X11 桌面打开 StaffDeck。在工具广场选择 Computer Use，进入个人对话后按提示授权窗口。')}</p>
              </GuideStep>
            </ol>
          )}
        </div>

        {viewingLocalPlatform && diagnostic && (
          <p role="alert" className="shrink-0 border-t border-[#f0dac1] bg-[#fff6eb] px-5 py-2 text-xs leading-relaxed text-[#814821] sm:px-6">
            {diagnostic}
          </p>
        )}
        <footer className="flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-t border-[#e1eaf5] bg-[#f5f8fc] px-5 py-3 sm:px-6">
          {viewingLocalPlatform && <span role="status" className="text-xs font-medium text-[#526887]">{statusLabel}</span>}
          <div className="ml-auto flex max-w-full flex-wrap items-center gap-2">
            <DialogClose asChild>
              <Button type="button" variant="outline">{t('关闭')}</Button>
            </DialogClose>
            {viewingLocalPlatform && (!setup?.available || canCheckPermissions) && (
              <Button type="button" className="bg-[#ffca91] text-[#26364e] hover:bg-[#ffdbb6]" onClick={onCheck} disabled={busy}>
                <RefreshCw size={14} className={busy ? 'animate-spin' : undefined} aria-hidden="true" />
                {t(canCheckPermissions ? '检查配置' : '重新检测')}
              </Button>
            )}
          </div>
        </footer>
      </DialogContent>
    </Dialog>
  );
}

import { Download, ExternalLink, X } from 'lucide-react';
import { useState } from 'react';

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

const RELEASES_URL = 'https://github.com/OpenBMB/StaffDeck/releases';

export default function ComputerUseDownloadDialog({ primary }: { primary: boolean }) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const previewInstallers = [
    { label: 'macOS · Apple 芯片', format: 'DMG', url: import.meta.env.VITE_COMPUTER_USE_MACOS_ARM64_INSTALLER, filename: 'StaffDeck-macos-arm64.dmg' },
    { label: 'macOS · Intel 芯片', format: 'ZIP', url: import.meta.env.VITE_COMPUTER_USE_MACOS_INTEL_PREVIEW },
    { label: 'Windows · x64', format: 'ZIP', url: import.meta.env.VITE_COMPUTER_USE_WINDOWS_X64_PREVIEW },
    { label: 'Linux · x86_64', format: 'ZIP', url: import.meta.env.VITE_COMPUTER_USE_LINUX_X64_PREVIEW },
  ].filter(({ url }) => url?.trim());

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button
          type="button"
          variant={primary ? 'default' : 'outline'}
          className={primary ? 'computer-use-launch-button' : 'computer-use-secondary-action'}
        >
          <Download size={16} aria-hidden="true" />{t('下载 StaffDeck 安装包')}
        </Button>
      </DialogTrigger>
      <DialogContent
        showCloseButton={false}
        onEscapeKeyDown={() => setOpen(false)}
        className="flex max-h-[calc(100dvh-24px)] flex-col gap-0 overflow-hidden rounded-2xl bg-white p-0 sm:max-w-[480px]"
      >
        <header className="relative shrink-0 bg-[#142136] px-5 pt-5 pb-4 pr-12 text-white sm:px-6 sm:pr-12">
          <DialogTitle className="text-lg font-semibold text-white">{t('下载 StaffDeck 安装包')}</DialogTitle>
          <DialogDescription className="mt-2 text-sm leading-relaxed text-[#b8c9df]">
            {t('Computer Use 随支持该功能的 StaffDeck 版本一起安装。')}
          </DialogDescription>
          <DialogClose asChild>
            <Button type="button" variant="ghost" size="icon" aria-label={t('关闭')} className="absolute top-3 right-3 text-[#d5e0ef] hover:bg-white/10 hover:text-white focus-visible:outline-2 focus-visible:outline-[#ffca91]">
              <X size={18} aria-hidden="true" />
            </Button>
          </DialogClose>
        </header>
        {previewInstallers.length > 0 && (
          <ul className="m-0 min-h-0 list-none divide-y divide-[#e5edf6] overflow-y-auto px-3 py-1 sm:px-4" aria-label={t('预览安装包')}>
            {previewInstallers.map(({ label, format, url, filename }) => (
              <li key={label}>
                <a
                  href={url.trim()}
                  download={filename}
                  target={filename ? undefined : '_blank'}
                  rel={filename ? undefined : 'noreferrer'}
                  className="group flex min-h-12 flex-wrap items-center justify-between gap-x-4 gap-y-1 rounded-lg px-2 py-2.5 text-[#20344f] transition-colors hover:bg-[#f3f7fc] focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[#385d88]"
                >
                  <span className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                    <span className="font-medium">{t(label)}</span>
                    <span className="text-xs text-[#825022]">{t('预览安装包')}</span>
                  </span>
                  <span className="inline-flex shrink-0 items-center gap-2 text-xs text-[#526887] group-hover:text-[#20344f]">
                    {format}
                    {filename ? <Download size={15} aria-hidden="true" /> : <ExternalLink size={15} aria-hidden="true" />}
                  </span>
                </a>
              </li>
            ))}
          </ul>
        )}
        <footer className="shrink-0 border-t border-[#e1eaf5] bg-[#f5f8fc] px-5 py-3 sm:px-6">
          {previewInstallers.some(({ filename }) => !filename) && (
            <p className="mb-2 text-xs text-[#526887]">{t('GitHub 预览包需要登录后才能下载。')}</p>
          )}
          <a href={RELEASES_URL} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1.5 rounded text-sm font-medium text-[#365277] hover:underline focus-visible:outline-2 focus-visible:outline-offset-4">
            {t('查看 StaffDeck 发布说明')}<ExternalLink size={14} aria-hidden="true" />
          </a>
        </footer>
      </DialogContent>
    </Dialog>
  );
}

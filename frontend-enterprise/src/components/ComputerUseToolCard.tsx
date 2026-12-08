import { ArrowRight, ArrowUpRight, Monitor } from 'lucide-react';
import { Link } from 'react-router-dom';

import { useI18n } from '@/i18n';
import { COMPUTER_USE_CATALOG_ENTRY, COMPUTER_USE_TOOL_ROUTE } from '@/lib/computer-use';

export default function ComputerUseToolCard({ layout = 'card' }: { layout?: 'card' | 'row' }) {
  const { t } = useI18n();
  const tool = COMPUTER_USE_CATALOG_ENTRY;

  if (layout === 'row') {
    return (
      <Link to={COMPUTER_USE_TOOL_ROUTE} aria-label={tool.title} className="group flex min-w-0 items-center gap-3.5 px-4 py-4 text-left transition-colors hover:bg-[#f1f8f5] focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-[#286055] sm:px-5">
        <span className="grid size-11 shrink-0 place-items-center rounded-[11px] bg-[#164a43] text-[#e5f8f0]" aria-hidden="true">
          <Monitor size={21} />
        </span>
        <span className="min-w-0 flex-1">
          <span className="block text-sm font-semibold leading-snug text-[#172e2b]">{tool.title}</span>
          <span className="mt-1 block text-xs leading-relaxed text-[#51645e]">{t(tool.description)}</span>
        </span>
        <span className="flex shrink-0 items-center gap-2 rounded-[8px] bg-[#edf5f1] px-2.5 py-2 text-[13px] font-medium text-[#236258] group-hover:bg-[#e1f0e8] sm:px-3">
          <span className="hidden sm:inline">{t('查看与配置')}</span>
          <ArrowRight className="size-4 transition-transform group-hover:translate-x-0.5" aria-hidden="true" />
        </span>
      </Link>
    );
  }

  return (
    <Link
      to={COMPUTER_USE_TOOL_ROUTE}
      aria-label={tool.title}
      className="group flex min-h-[112px] flex-col justify-center gap-2.5 rounded-[14px] border border-[#dce7e3] bg-[#f1f7f5] p-3.5 text-left text-[#172e2b] no-underline transition-colors hover:border-[#8fb2a8] hover:bg-[#e9f4ef] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#286055]"
    >
      <span className="flex items-center justify-between gap-2">
        <span className="grid size-8 shrink-0 place-items-center rounded-[9px] bg-[#164a43] text-[#e5f8f0]" aria-hidden="true">
          <Monitor size={16} />
        </span>
        <ArrowUpRight size={14} className="shrink-0 text-[#45675e] transition-colors group-hover:text-[#164a43]" aria-hidden="true" />
      </span>
      <span className="min-w-0">
        <span className="block text-[13px] font-semibold leading-[1.25] tracking-[-0.02em]">{tool.title}</span>
        <span className="mt-1 block text-[11px] leading-tight text-[#45675e]">{t(tool.meta)}</span>
      </span>
      <span className="text-xs leading-[1.45] text-[#51645e]">{t(tool.description)}</span>
    </Link>
  );
}

import { ShieldCheck } from 'lucide-react';
import { useId, useState } from 'react';

import { Button } from '@/components/ui/button';
import { useI18n } from '@/i18n';

export default function ComputerUseApprovalCard({
  message,
  onAnswer,
}: {
  message: string;
  onAnswer: (allow: boolean) => Promise<void>;
}) {
  const { t } = useI18n();
  const titleId = useId();
  const [answering, setAnswering] = useState(false);

  async function answer(allow: boolean) {
    setAnswering(true);
    try {
      await onAnswer(allow);
    } finally {
      setAnswering(false);
    }
  }

  return (
    <section
      aria-labelledby={titleId}
      aria-busy={answering}
      className="mb-3 flex flex-wrap items-start gap-x-3 gap-y-3 rounded-[16px] border border-[#eed8ba] bg-[#fff7eb] p-3.5 sm:flex-nowrap"
    >
      <span className="grid size-9 shrink-0 place-items-center rounded-[10px] bg-[#f6e3c9] text-[#704521]" aria-hidden="true">
        <ShieldCheck size={18} />
      </span>
      <div className="min-w-0 flex-1" role="status">
        <h2 id={titleId} className="text-sm font-semibold text-[#30261c]">{t('允许访问这个应用？')}</h2>
        <p className="mt-1 break-words whitespace-pre-wrap text-xs leading-relaxed text-[#5f5344]">{message}</p>
      </div>
      <div className="ml-auto flex shrink-0 gap-2 sm:self-center">
        <Button
          type="button"
          variant="outline"
          disabled={answering}
          onClick={() => void answer(false)}
          className="min-h-8 border-[#dfc9ac] bg-white px-3 text-xs text-[#493521] hover:bg-[#fbefd9] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#80532d]"
        >
          {t('拒绝')}
        </Button>
        <Button
          type="button"
          disabled={answering}
          onClick={() => void answer(true)}
          className="min-h-8 bg-[#172538] px-3 text-xs text-white hover:bg-[#2a405d] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#385d88]"
        >
          {t('允许访问')}
        </Button>
      </div>
    </section>
  );
}

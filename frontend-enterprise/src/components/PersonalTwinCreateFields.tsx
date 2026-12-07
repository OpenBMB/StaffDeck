import { BookOpen, LockKeyhole, Plus, UserRoundPen } from 'lucide-react';

import { Input, Textarea } from '@/components/ui';
import { useI18n } from '@/i18n';

export type PersonalTwinDraft = { name: string; instructions: string };

const RULE_EXAMPLES = [
  {
    label: '周报写法',
    rule: '写周报时，先列已完成的工作，再列下周计划和需要协助的事项。',
  },
  {
    label: '任务交接',
    rule: '交接工作时，按事项列出当前进度、接手人和下一步。缺少的信息请先问我。',
  },
  {
    label: '资料问答',
    rule: '回答资料里的问题时，附上所依据的资料。资料里找不到时，请告诉我需要补充什么。',
  },
];

export default function PersonalTwinCreateFields({
  draft,
  onChange,
}: {
  draft: PersonalTwinDraft;
  onChange: (draft: PersonalTwinDraft) => void;
}) {
  const { t } = useI18n();

  return (
    <div className="grid min-w-0 gap-4">
      <div className="flex flex-wrap items-start gap-3 rounded-xl border border-[#d7e8e3] bg-[#edf7f3] p-4">
        <span className="grid size-10 shrink-0 place-items-center rounded-[10px] bg-[#164a43] text-[#e5f8f0]" aria-hidden="true">
          <UserRoundPen size={20} />
        </span>
        <div className="min-w-[140px] flex-1">
          <h3 className="text-[15px] font-semibold leading-snug text-[#173b34]">{t('让分身按你的方式做事')}</h3>
          <p className="mt-1 text-xs leading-relaxed text-[#46665e]">{t('写下你的做事习惯，再添加常用资料。分身会按这些规则做事，并用资料回答问题。')}</p>
        </div>
        <span className="inline-flex max-w-full items-center gap-1.5 rounded-full bg-white px-2.5 py-1 text-xs font-medium text-[#285a50]">
          <LockKeyhole size={13} aria-hidden="true" />
          {t('仅本人可用')}
        </span>
      </div>

      <div className="grid gap-1.5">
        <label htmlFor="personal-twin-name" className="text-sm font-semibold text-foreground">{t('分身名称')}</label>
        <Input
          id="personal-twin-name"
          value={draft.name}
          placeholder={t('例如「我的项目分身」')}
          onChange={(event) => onChange({ ...draft, name: event.target.value })}
          required
        />
      </div>

      <div className="grid gap-2">
        <label htmlFor="personal-twin-rules" className="text-sm font-semibold text-foreground">{t('我的做事规则')}</label>
        <Textarea
          id="personal-twin-rules"
          rows={3}
          value={draft.instructions}
          placeholder={t('例如整理周报时，先列完成的工作，再写下周计划')}
          onChange={(event) => onChange({ ...draft, instructions: event.target.value })}
        />
        <div className="flex flex-wrap items-center gap-2" role="group" aria-label={t('加入规则示例')}>
          {RULE_EXAMPLES.map((example) => {
            const rule = t(example.rule);
            return (
              <button
                key={example.label}
                type="button"
                disabled={draft.instructions.split('\n').includes(rule)}
                className="inline-flex items-center gap-1.5 rounded-full border border-[#d7e8e3] bg-white px-2.5 py-1.5 text-xs font-medium text-[#285a50] hover:border-[#8ebcb1] hover:bg-[#edf7f3] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#286055] disabled:cursor-default disabled:opacity-50"
                onClick={() => onChange({ ...draft, instructions: [draft.instructions.trim(), rule].filter(Boolean).join('\n') })}
              >
                <Plus size={13} aria-hidden="true" />
                {t(example.label)}
              </button>
            );
          })}
        </div>
      </div>

      <div className="flex items-start gap-2.5 rounded-lg border border-[#e1eae7] px-3 py-2.5 text-xs leading-relaxed text-[#46665e]">
        <BookOpen size={16} className="mt-px shrink-0 text-[#285a50]" aria-hidden="true" />
        <p className="m-0">{t('资料可以先不加。创建后可在分身知识库上传本地文档或导入飞书文档。')}</p>
      </div>
    </div>
  );
}

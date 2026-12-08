import { RefreshCw, UserRoundPen } from 'lucide-react';
import { useState } from 'react';

import { api } from '@/api/client';
import PersonalTwinLearning, {
  twinLearningError, twinLearningState, type TwinLearningDraft,
} from '@/components/PersonalTwinLearning';
import { Button, Dialog, DialogContent, DialogDescription, DialogTitle, DialogTrigger, notify } from '@/components/ui';
import { useI18n } from '@/i18n';
import type { AgentProfileRead } from '@/types';
import PersonalTwinSharing from './PersonalTwinSharing';

export default function PersonalTwinSync({
  agent, onSaved,
}: {
  agent: AgentProfileRead;
  onSaved: (agent: AgentProfileRead) => void;
}) {
  const { t, locale } = useI18n();
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const { syncedAt, autoSyncCloud, discoversFeishu } = twinLearningState(agent);

  async function synchronize(draft: TwinLearningDraft) {
    if (saving) return;
    setSaving(true);
    try {
      const updated = await api.put<AgentProfileRead>(
        `/api/enterprise/agents/${encodeURIComponent(agent.id)}/personal-twin/sync`,
        { tenant_id: agent.tenant_id, draft },
      );
      onSaved(updated);
      setOpen(false);
      notify.success(t('分身已同步'));
    } catch (error) {
      notify.error(t(twinLearningError(error, '同步分身失败，请重试。')));
    } finally {
      setSaving(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!saving) setOpen(next); }}>
      <section className="personal-twin-dashboard my-5" aria-label={t('个人分身')}>
        <div className="flex min-w-0 items-center gap-3">
          <span className="personal-twin-dashboard-mark">
            <UserRoundPen size={20} aria-hidden="true" />
          </span>
          <div className="min-w-0">
            <h3 className="m-0 text-base font-semibold text-[#173b34]">{t('个人分身')}</h3>
            <p className="m-0 mt-1 text-sm text-[#46665e]">
              {syncedAt ? (
                <>{t('上次同步')} <time dateTime={syncedAt}>{new Date(syncedAt).toLocaleString(locale)}</time></>
              ) : t('同步你的工作资料，更新分身的工作方式。')}
            </p>
            {autoSyncCloud && (
              <p className="m-0 mt-1 text-xs text-[#285e48]">
                {t(discoversFeishu ? '飞书自动学习已开启' : '云文档自动同步已开启')}
              </p>
            )}
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <PersonalTwinSharing agent={agent} onSaved={onSaved} />
          <DialogTrigger asChild>
            <Button className="personal-twin-primary">
              <RefreshCw size={15} aria-hidden="true" />
              {t('同步自己')}
            </Button>
          </DialogTrigger>
        </div>
      </section>
      {open && (
        <DialogContent
          className="personal-twin-creation max-h-[calc(100dvh-2rem)] gap-4 overflow-y-auto p-5 sm:max-w-[712px] sm:p-6"
          showCloseButton={!saving}
          onInteractOutside={(event) => event.preventDefault()}
          onEscapeKeyDown={() => { if (!saving) setOpen(false); }}
        >
          <DialogTitle className="text-lg font-semibold">{t('同步自己')}</DialogTitle>
          <DialogDescription>{t(discoversFeishu
            ? '核对自动整理的更新，也可以现在重新学习。'
            : '再次读取已选的飞书文档，或选择更新后的本地文件。')}</DialogDescription>
          <PersonalTwinLearning
            agent={agent}
            saving={saving}
            onCancel={() => setOpen(false)}
            onConfirm={(_, draft) => void synchronize(draft)}
          />
        </DialogContent>
      )}
    </Dialog>
  );
}

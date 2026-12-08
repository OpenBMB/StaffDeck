import { UsersRound } from 'lucide-react';
import { useEffect, useState } from 'react';

import { api, ApiError } from '@/api/client';
import { Button, Dialog, DialogContent, DialogDescription, DialogTitle, DialogTrigger, Input, notify } from '@/components/ui';
import { useI18n } from '@/i18n';
import type { AgentProfileRead } from '@/types';

type Member = { id: string; username: string; display_name?: string; source?: string };

export default function PersonalTwinSharing({
  agent, onSaved,
}: {
  agent: AgentProfileRead;
  onSaved: (agent: AgentProfileRead) => void;
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [members, setMembers] = useState<Member[] | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [search, setSearch] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const tenantId = agent.tenant_id;
  const ownerId = agent.metadata?.owner_user_id;

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setMembers(null);
    setError('');
    api.get<Member[]>(`/api/auth/users?tenant_id=${encodeURIComponent(tenantId)}`, { signal: controller.signal })
      .then((rows) => {
        if (!controller.signal.aborted) setMembers(rows.filter((member) => (
          member.id !== ownerId && (!member.source || member.source === 'web')
        )));
      })
      .catch(() => { if (!controller.signal.aborted) setError('暂时无法读取成员名单。'); });
    return () => controller.abort();
  }, [open, tenantId, ownerId]);

  function openSharing(next: boolean) {
    if (saving) return;
    if (next) {
      const existing = agent.metadata?.shared_user_ids;
      setSelected(Array.isArray(existing) ? existing.filter((id): id is string => typeof id === 'string') : []);
      setSearch('');
    }
    setOpen(next);
  }

  async function save() {
    if (saving || !members) return;
    setSaving(true);
    setError('');
    try {
      const memberIds = new Set(members.map((member) => member.id));
      const saved = await api.put<AgentProfileRead>(
        `/api/enterprise/agents/${encodeURIComponent(agent.id)}/personal-twin/sharing`,
        { tenant_id: tenantId, user_ids: selected.filter((id) => memberIds.has(id)) },
      );
      onSaved(saved);
      setOpen(false);
      notify.success(t('使用权限已更新'));
    } catch (cause) {
      setError(cause instanceof ApiError && cause.code === 'TWIN_SHARE_USER_UNAVAILABLE'
        ? '有成员已不在当前空间，请重新打开后选择。'
        : '保存使用权限失败，请重试。');
    } finally {
      setSaving(false);
    }
  }

  const matching = members?.filter((member) => (
    `${member.display_name ?? ''} ${member.username}`.toLowerCase().includes(search.trim().toLowerCase())
  ));
  return (
    <Dialog open={open} onOpenChange={openSharing}>
      <DialogTrigger asChild>
        <Button variant="outline">
          <UsersRound size={16} aria-hidden="true" />
          {t('共享站内对话')}
        </Button>
      </DialogTrigger>
      <DialogContent className="personal-twin-sharing gap-4 p-5 sm:max-w-[512px] sm:p-6" showCloseButton={!saving}>
        <div className="personal-twin-intro">
          <span className="personal-twin-intro-mark"><UsersRound size={19} aria-hidden="true" /></span>
          <div className="min-w-0">
            <DialogTitle>{t('共享站内对话')}</DialogTitle>
            <DialogDescription>
              {t('被选中的同事可在 StaffDeck 对话端找到这个分身，各自发起对话。资料和个人飞书由创建者管理。')}
            </DialogDescription>
          </div>
        </div>
        <Input
          value={search} onChange={(event) => setSearch(event.target.value)}
          aria-label={t('搜索成员')} placeholder={t('搜索成员')} disabled={!members || saving}
        />
        {matching && (
          <div className="personal-twin-member-list max-h-60 overflow-auto" role="group" aria-label={t('可对话成员')}>
            {matching.map((member) => (
              <label key={member.id} className="personal-twin-member flex cursor-pointer items-center gap-3 px-3 py-2">
                <span className="personal-twin-member-initial" aria-hidden="true">
                  {(member.display_name || member.username).slice(0, 1).toUpperCase()}
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{member.display_name || member.username}</span>
                  {member.display_name && <span className="block truncate text-xs text-muted-foreground">@{member.username}</span>}
                </span>
                <input
                  type="checkbox"
                  className="size-4 shrink-0 accent-[#205b4b]"
                  checked={selected.includes(member.id)} disabled={saving}
                  onChange={(event) => setSelected((current) => event.target.checked
                    ? [...current, member.id] : current.filter((id) => id !== member.id))}
                />
              </label>
            ))}
            {matching.length === 0 && <p className="m-0 p-3 text-sm text-muted-foreground">{t('没有匹配的成员')}</p>}
          </div>
        )}
        {!members && !error && <p className="m-0 text-sm text-muted-foreground">{t('正在读取成员名单…')}</p>}
        {error && <p className="m-0 text-sm text-destructive" role="alert">{t(error)}</p>}
        <div className="personal-twin-actions">
          <Button variant="outline" disabled={saving} onClick={() => openSharing(false)}>{t('取消')}</Button>
          <Button className="personal-twin-primary" disabled={saving || !members} onClick={() => void save()}>{t('保存')}</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

import { Link2 } from 'lucide-react';
import { useEffect, useState } from 'react';

import { api, ApiError } from '@/api/client';
import { Button } from '@/components/ui';
import { useI18n } from '@/i18n';

export type TwinFeishuStatus = {
  connected: boolean;
  can_connect: boolean;
  name?: string;
  code?: string;
  message?: string;
  cloud?: {
    enabled: boolean;
    checked_at: string | null;
    needs_connection: boolean;
    documents: Record<string, { revision: string | null; available: boolean }>;
  } | null;
};

type TwinFeishuSetup = { status: 'configured' | 'pending_user'; verification_url?: string | null };

export default function TwinFeishuConnection({
  tenantId, agentId, status, onStatus, disabled,
}: {
  tenantId: string;
  agentId?: string;
  status: TwinFeishuStatus | null;
  onStatus: (status: TwinFeishuStatus) => void;
  disabled: boolean;
}) {
  const { t } = useI18n();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [setup, setSetup] = useState<TwinFeishuSetup | null>(null);
  const [verificationUrl, setVerificationUrl] = useState('');
  const [retry, setRetry] = useState(0);
  const path = '/api/enterprise/agents/personal-twin/feishu';
  const tenant = `tenant_id=${encodeURIComponent(tenantId)}`;
  const params = agentId ? `${tenant}&agent_id=${encodeURIComponent(agentId)}` : tenant;
  const needsSetup = status?.code === 'FEISHU_AUTH_REQUIRED';

  useEffect(() => {
    const controller = new AbortController();
    setError('');
    api.get<TwinFeishuStatus>(`${path}?${params}`, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) onStatus(result); })
      .catch(() => { if (!controller.signal.aborted) setError('暂时无法检查飞书连接。'); });
    return () => controller.abort();
  }, [params, onStatus, retry]);

  async function authorize(action: 'setup' | 'connect' | 'confirm') {
    setBusy(true);
    setError('');
    try {
      if (action === 'setup') {
        const result = await api.post<TwinFeishuSetup>(`${path}/setup?${tenant}`);
        if (result.status === 'configured') {
          setSetup(null);
          setRetry((value) => value + 1);
        } else {
          setSetup(result);
        }
      } else if (action === 'connect') {
        const result = await api.post<{ verification_url: string }>(`${path}/connect?${tenant}`);
        setVerificationUrl(result.verification_url);
      } else {
        const result = await api.post<TwinFeishuStatus>(`${path}/confirm?${tenant}`);
        onStatus({ ...result, cloud: status?.cloud });
        setVerificationUrl('');
      }
    } catch (cause) {
      if (cause instanceof ApiError && cause.code === 'FEISHU_LOGIN_EXPIRED') setVerificationUrl('');
      setError(cause instanceof Error ? cause.message : '飞书授权失败，请重试。');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="personal-twin-account grid gap-2 p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <Link2 size={16} className="shrink-0 text-[#246055]" aria-hidden="true" />
          <span className="font-medium">{t('个人飞书资料')}</span>
          <span className="min-w-0 truncate text-xs text-muted-foreground">
            {status?.connected
              ? [t('已授权'), status.name].filter(Boolean).join(' · ')
              : t(status ? '等待连接' : '检查连接中…')}
          </span>
        </div>
        {setup ? (
          <div className="flex flex-wrap gap-2">
            {setup.verification_url && (
              <Button size="sm" variant="outline" asChild>
                <a href={setup.verification_url} target="_blank" rel="noreferrer">{t('在飞书完成开通')}</a>
              </Button>
            )}
            <Button size="sm" disabled={disabled || busy} onClick={() => void authorize('setup')}>
              {t(busy ? '正在确认…' : setup.verification_url ? '我已开通' : '查看开通状态')}
            </Button>
          </div>
        ) : verificationUrl ? (
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" asChild>
              <a href={verificationUrl} target="_blank" rel="noreferrer">{t('在飞书授权')}</a>
            </Button>
            <Button size="sm" disabled={disabled || busy} onClick={() => void authorize('confirm')}>
              {t(busy ? '正在确认…' : '我已授权')}
            </Button>
          </div>
        ) : needsSetup ? (
          <Button size="sm" variant="outline" disabled={disabled || busy} onClick={() => void authorize('setup')}>
            {t(busy ? '正在连接…' : '开通个人连接')}
          </Button>
        ) : status?.can_connect && !status.connected ? (
          <Button size="sm" variant="outline" disabled={disabled || busy} onClick={() => void authorize('connect')}>
            {t(busy ? '正在连接…' : '授权读取资料')}
          </Button>
        ) : status?.connected && status.cloud?.needs_connection && (
          <Button size="sm" variant="outline" disabled={disabled || busy} onClick={() => void authorize('connect')}>
            {t('重新连接飞书')}
          </Button>
        )}
      </div>
      {setup ? (
        <p className="m-0 text-xs leading-5 text-muted-foreground">
          {t('在飞书完成个人应用开通，回来继续授权读取资料。')}
        </p>
      ) : status?.message && (
        <div className="flex flex-wrap items-center gap-x-2 text-xs leading-5 text-muted-foreground">
          <span>{t(status.message)}</span>
          {!needsSetup && (
            <button type="button" className="cursor-pointer underline" onClick={() => setRetry((value) => value + 1)}>
              {t('重新检查')}
            </button>
          )}
        </div>
      )}
      {!setup && !status?.message && (
        <p className="m-0 text-xs leading-5 text-muted-foreground">{t('用你的飞书账号读取选中的云文档。')}</p>
      )}
      {error && <p className="m-0 text-xs text-destructive" role="alert">{t(error)}</p>}
    </div>
  );
}

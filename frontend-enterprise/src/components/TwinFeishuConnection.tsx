import { Link2 } from 'lucide-react';
import { useEffect, useState } from 'react';

import { api, ApiError } from '@/api/client';
import { Button } from '@/components/ui';
import { useI18n } from '@/i18n';
import { APP_BASE } from '@/lib/app-path';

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
  const [verificationUrl, setVerificationUrl] = useState('');
  const [retry, setRetry] = useState(0);
  const path = '/api/enterprise/agents/personal-twin/feishu';
  const tenant = `tenant_id=${encodeURIComponent(tenantId)}`;
  const params = agentId ? `${tenant}&agent_id=${encodeURIComponent(agentId)}` : tenant;

  useEffect(() => {
    const controller = new AbortController();
    setError('');
    api.get<TwinFeishuStatus>(`${path}?${params}`, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) onStatus(result); })
      .catch(() => { if (!controller.signal.aborted) setError('暂时无法检查飞书连接。'); });
    return () => controller.abort();
  }, [params, onStatus, retry]);

  async function authorize(action: 'connect' | 'confirm') {
    setBusy(true);
    setError('');
    try {
      if (action === 'connect') {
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
    <div className="grid gap-2 rounded-lg bg-[#f2f7f5] p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <Link2 size={16} className="shrink-0 text-[#246055]" aria-hidden="true" />
          <span className="font-medium">{t('个人飞书')}</span>
          <span className="min-w-0 truncate text-xs text-muted-foreground">
            {status?.connected
              ? [t('已连接'), status.name].filter(Boolean).join(' · ')
              : t(status ? '等待连接' : '检查连接中…')}
          </span>
        </div>
        {verificationUrl ? (
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" asChild>
              <a href={verificationUrl} target="_blank" rel="noreferrer">{t('在飞书授权')}</a>
            </Button>
            <Button size="sm" disabled={disabled || busy} onClick={() => void authorize('confirm')}>
              {t(busy ? '正在确认…' : '我已授权')}
            </Button>
          </div>
        ) : status?.can_connect && !status.connected ? (
          <Button size="sm" variant="outline" disabled={disabled || busy} onClick={() => void authorize('connect')}>
            {t(busy ? '正在连接…' : '连接飞书')}
          </Button>
        ) : status?.connected && status.cloud?.needs_connection && (
          <Button size="sm" variant="outline" disabled={disabled || busy} onClick={() => void authorize('connect')}>
            {t('重新连接飞书')}
          </Button>
        )}
      </div>
      {status?.message && (
        <div className="flex flex-wrap items-center gap-x-2 text-xs leading-5 text-muted-foreground">
          <span>{t(status.message)}</span>
          {status.code === 'FEISHU_AUTH_REQUIRED' && (
            <a className="underline" href={`${APP_BASE}/enterprise/channels`} target="_blank" rel="noreferrer">
              {t('配置飞书应用')}
            </a>
          )}
          <button type="button" className="cursor-pointer underline" onClick={() => setRetry((value) => value + 1)}>
            {t('重新检查')}
          </button>
        </div>
      )}
      {error && <p className="m-0 text-xs text-destructive" role="alert">{t(error)}</p>}
    </div>
  );
}

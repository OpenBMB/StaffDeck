import { Link2, LoaderCircle, Sparkles } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';

import { api, ApiError } from '@/api/client';
import { Button } from '@/components/ui';
import { useI18n } from '@/i18n';
import type { TwinFeishuStatus } from './TwinFeishuConnection';

export type TwinDingTalkStatus = TwinFeishuStatus & { verification_url?: string | null };

const API_PATH = '/api/enterprise/agents/personal-twin/dingtalk';

export function dingTalkAuthorizationUrl(value: unknown): string {
  if (typeof value !== 'string') return '';
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' && !url.port && !url.username && !url.password
        && (url.hostname === 'dingtalk.com' || url.hostname.endsWith('.dingtalk.com'))) {
      return value;
    }
  } catch {
    // Invalid or absent provider URL.
  }
  return '';
}

export function dingTalkDocumentAuthorization(error: unknown): string {
  if (!(error instanceof ApiError) || error.code !== 'DINGTALK_DOCUMENT_AUTH_REQUIRED') return '';
  try {
    return dingTalkAuthorizationUrl(JSON.parse(error.body)?.detail?.verification_url);
  } catch {
    return '';
  }
}

export default function TwinDingTalkConnection({
  tenantId, agentId, status, onStatus, disabled, onAutoLearn, reading, documentAuthorization,
}: {
  tenantId: string;
  agentId?: string;
  status: TwinDingTalkStatus | null;
  onStatus: (status: TwinDingTalkStatus) => void;
  disabled: boolean;
  onAutoLearn: () => void;
  reading: boolean;
  documentAuthorization: string;
}) {
  const { t } = useI18n();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [verificationUrl, setVerificationUrl] = useState('');
  const [retry, setRetry] = useState(0);
  const learn = useRef(onAutoLearn);
  const tenant = 'tenant_id=' + encodeURIComponent(tenantId);
  const params = agentId ? tenant + '&agent_id=' + encodeURIComponent(agentId) : tenant;

  useEffect(() => { learn.current = onAutoLearn; }, [onAutoLearn]);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function check() {
      try {
        const result = await api.get<TwinDingTalkStatus>(
          API_PATH + '?' + params, { signal: controller.signal },
        );
        if (controller.signal.aborted) return;
        onStatus(result);
        const pending = dingTalkAuthorizationUrl(result.verification_url);
        if (pending) {
          if (pending !== verificationUrl) setVerificationUrl(pending);
          else timer = setTimeout(() => { void check(); }, 2500);
        } else if (verificationUrl) {
          setVerificationUrl('');
          if (result.connected) learn.current();
          else setError('钉钉授权已结束，请重新连接。');
        }
      } catch {
        if (!controller.signal.aborted) {
          setError('暂时无法检查钉钉连接。');
          if (verificationUrl) timer = setTimeout(() => { void check(); }, 4000);
        }
      }
    }
    void check();
    return () => {
      controller.abort();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [params, onStatus, retry, verificationUrl]);

  async function connect() {
    setBusy(true);
    setError('');
    try {
      const result = await api.post<{ verification_url: string }>(API_PATH + '/connect?' + tenant);
      const url = dingTalkAuthorizationUrl(result.verification_url);
      if (!url) throw new Error('暂时无法开启钉钉授权，请检查网络后重试。');
      setVerificationUrl(url);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '钉钉授权失败，请重试。');
    } finally {
      setBusy(false);
    }
  }

  function checkNow() {
    setError('');
    setRetry((value) => value + 1);
  }

  return (
    <div className="personal-twin-account grid gap-2 p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <Link2 size={16} className="shrink-0 text-[#246055]" aria-hidden="true" />
          <span className="font-medium">{t('个人钉钉资料')}</span>
          <span className="min-w-0 truncate text-xs text-muted-foreground" role="status">
            {verificationUrl || documentAuthorization
              ? t('等待授权')
              : status?.connected
                ? [t('已授权'), status.name].filter(Boolean).join(' · ')
                : t(status ? '等待连接' : '检查连接中…')}
          </span>
        </div>
        {verificationUrl || documentAuthorization ? (
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" asChild>
              <a href={verificationUrl || documentAuthorization} target="_blank" rel="noreferrer">
                {t(verificationUrl ? '在钉钉授权' : '在钉钉允许读取文档')}
              </a>
            </Button>
            <Button size="sm" disabled={disabled || busy} onClick={verificationUrl ? checkNow : onAutoLearn}>
              {t(verificationUrl ? '我已授权' : '继续读取')}
            </Button>
          </div>
        ) : status?.can_connect ? (
          <Button size="sm" className="personal-twin-primary" disabled={disabled || busy}
            onClick={() => status.connected ? onAutoLearn() : void connect()}>
            {busy || reading ? <LoaderCircle size={15} className="animate-spin" aria-hidden="true" />
              : <Sparkles size={15} aria-hidden="true" />}
            {t(reading ? '正在学习钉钉资料…'
              : busy ? '正在连接…'
                : !status.connected ? '连接钉钉并学习'
                  : status.cloud?.needs_connection ? '重新读取钉钉资料' : '自动学习')}
          </Button>
        ) : status && (
          <Button size="sm" variant="outline" onClick={checkNow} disabled={disabled}>{t('重新检查')}</Button>
        )}
      </div>
      <p className="m-0 text-xs leading-5 text-muted-foreground">
        {t(status?.message ?? '用当前默认模型整理你近 30 天编辑过的自建钉钉文字文档。')}
      </p>
      {status?.cloud?.needs_connection && !verificationUrl && !documentAuthorization && (
        <p className="m-0 text-xs text-muted-foreground">{t('自动同步需要重新确认钉钉连接。')}</p>
      )}
      {error && <p className="m-0 text-xs text-destructive" role="alert">{t(error)}</p>}
    </div>
  );
}
